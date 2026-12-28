# process.py
import argparse
import atexit
import ctypes
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import psutil

from ok.util.logger import Logger
from ok.util.os_support import IS_WINDOWS

logger = Logger.get_logger(__name__)

WINDOWS_START_METHOD_START = 'start'
WINDOWS_START_METHOD_OS_STARTFILE = 'os.startfile'

_mutex_handle = None
_mutex_owner_file = None
_mutex_cleanup_registered = False
_exit_watchdog_lock = threading.Lock()
_exit_watchdog_started = False


def is_admin():
    try:
        if IS_WINDOWS:
            return ctypes.windll.shell32.IsUserAnAdmin()
        return os.geteuid() == 0
    except Exception:
        return False


def run_in_new_thread(func):
    # Create a new thread and run the function in it
    thread = threading.Thread(target=func)

    # Start the new thread
    thread.start()

    # Return the thread
    return thread


def _write_shutdown_thread_dump():
    """Persist all live Python stacks without depending on logging shutdown."""
    from ok.util.file import ensure_dir_for_file, get_relative_path

    output_file = get_relative_path(os.path.join('logs', 'shutdown_thread_dumps.txt'))
    ensure_dir_for_file(output_file)
    threads = {thread.ident: thread for thread in threading.enumerate()}
    dumps = []
    for thread_id, frame in sys._current_frames().items():
        thread = threads.get(thread_id)
        name = thread.name if thread else 'unknown'
        daemon = thread.daemon if thread else 'unknown'
        dumps.append(
            f'Stack for thread {thread_id} (name={name}, daemon={daemon}):\n'
            + ''.join(traceback.format_stack(frame)))
    with open(output_file, 'w', encoding='utf-8') as file:
        file.write('\n\n'.join(dumps))
    return output_file


def start_exit_watchdog(grace_period=3.0, exit_code=0, force_exit=None):
    """Force termination if Python remains alive after shutdown is requested.

    The watchdog is daemonized, so a normal interpreter exit cancels it. It is
    armed by the Qt adapter after QApplication.exec() returns, or by an explicit
    MCP process-exit request before cleanup. A remaining non-daemon worker or
    blocked cleanup must not keep a runtime that is shutting down alive.
    """
    global _exit_watchdog_started
    with _exit_watchdog_lock:
        if _exit_watchdog_started:
            return None
        _exit_watchdog_started = True

    grace_period = max(0, grace_period)
    normalized_exit_code = exit_code if isinstance(exit_code, int) else 0
    hard_exit = force_exit or os._exit

    def watch():
        time.sleep(grace_period)
        live_threads = [
            f'{thread.name}(daemon={thread.daemon}, ident={thread.ident})'
            for thread in threading.enumerate()
            if thread is not threading.current_thread() and thread.is_alive()
        ]
        logger.warning(
            'Shutdown grace period expired; forcing process exit. '
            f'Live threads: {live_threads}')
        try:
            dump_file = _write_shutdown_thread_dump()
            logger.warning(f'Shutdown thread stacks written to {dump_file}')
        except Exception as error:
            logger.error(f'Could not write shutdown thread stacks: {error}')
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        hard_exit(normalized_exit_code)

    thread = threading.Thread(target=watch, name='ExitWatchdog', daemon=True)
    thread.start()
    if force_exit is None:
        # Diagnostics are best-effort: a deadlocked logging handler or stalled
        # filesystem must not defeat the actual shutdown guarantee.
        def force_without_diagnostics():
            time.sleep(grace_period + 1.0)
            os._exit(normalized_exit_code)

        threading.Thread(
            target=force_without_diagnostics,
            name='ExitWatchdogFallback', daemon=True).start()
    return thread


def _normalized_path(path):
    if not path:
        return None
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _current_app_signature():
    entry = sys.argv[0] if sys.argv and sys.argv[0] and not sys.argv[0].startswith('-') else None
    return _normalized_path(sys.executable), _normalized_path(os.getcwd()), _normalized_path(entry)


def _interpreter_paths(executable, allow_console_pair=False):
    expected = {_normalized_path(executable)}
    if allow_console_pair and os.path.basename(executable).lower() in ('python.exe', 'pythonw.exe'):
        expected.update(_normalized_path(os.path.join(os.path.dirname(executable), name))
                        for name in ('python.exe', 'pythonw.exe'))
    return expected


def _process_matches_app(proc, executable, working_directory, entry_script, allow_console_pair=False):
    """Strictly identify another invocation without matching unrelated Python jobs."""
    try:
        if proc.pid in (os.getpid(), os.getppid()):
            return False
        command = proc.cmdline()
        # Windows virtual-environment redirectors can report the base Python
        # binary as proc.exe(), while argv[0] identifies the actual environment.
        interpreters = {_normalized_path(proc.exe())}
        if command and os.path.isabs(command[0]):
            interpreters.add(_normalized_path(command[0]))
        expected = _interpreter_paths(executable, allow_console_pair)
        if not interpreters & expected:
            return False
        process_cwd = _normalized_path(proc.cwd())
        if process_cwd != working_directory:
            return False
        if entry_script is None:
            return True
        for argument in command:
            if not argument or argument.startswith('-'):
                continue
            candidate = argument if os.path.isabs(argument) else os.path.join(process_cwd, argument)
            if _normalized_path(candidate) == entry_script:
                return True
        return False
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False


def _read_owner_info(owner_file):
    try:
        with open(owner_file, 'r', encoding='ascii') as file:
            value = json.load(file)
        if isinstance(value, int) and not isinstance(value, bool):
            return {'pid': value}  # Legacy PID-only markers.
        if isinstance(value, dict) and type(value.get('pid')) is int:
            return value
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _read_owner_pid(owner_file):
    return _read_owner_info(owner_file).get('pid')


def _find_previous_instances(owner_file, replace_console=False):
    executable, working_directory, entry_script = _current_app_signature()
    info = _read_owner_info(owner_file)
    owner_pid = info.get('pid')
    if owner_pid and owner_pid not in (os.getpid(), os.getppid()):
        try:
            owner = psutil.Process(owner_pid)
            created = info.get('create_time')
            if created is not None and owner.create_time() != created:
                return []  # The PID was reused after the old application exited.
            if replace_console:
                if info.get('mode') == 'gui':
                    return []
                recorded_executable = info.get('executable')
                if (recorded_executable is not None
                        and _normalized_path(recorded_executable) not in _interpreter_paths(executable, True)):
                    return []
                # A recorded console owner can have a different entry script:
                # start_mcp.py and start_gui.py are the same project instance.
                # Only widen matching for this PID, never for the process scan.
                base_executable = getattr(sys, '_base_executable', None) or executable
                matches = _process_matches_app(owner, executable, working_directory, None,
                                               allow_console_pair=True)
                if not matches:
                    # Some Windows venv redirectors rewrite both exe() and
                    # argv[0]. When available, the recorded environment was
                    # checked above; verify the real binary against base Python.
                    matches = _process_matches_app(owner, base_executable, working_directory, None,
                                                   allow_console_pair=True)
                if matches:
                    if info.get('mode') == 'console':
                        return [owner]
                    command = owner.cmdline()
                    if command and os.path.basename(command[0]).lower() == 'python.exe':
                        return [owner]  # Console owner written by an older version.
                return []
            if _process_matches_app(owner, executable, working_directory, entry_script):
                return [owner]
            if (_normalized_path(info.get('executable')) == executable
                    and _process_matches_app(owner, getattr(sys, '_base_executable', None) or executable,
                                             working_directory, entry_script)):
                return [owner]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    if replace_console:
        return []
    # Compatibility fallback for a hung instance from a version that did not
    # yet write the PID marker. The complete signature is still required.
    if entry_script is None:
        return []
    matches = []
    for proc in psutil.process_iter():
        if _process_matches_app(proc, executable, working_directory, entry_script):
            matches.append(proc)
    return matches


def _terminate_previous_instances(owner_file, replace_console=False):
    terminated = False
    for proc in _find_previous_instances(owner_file, replace_console=replace_console):
        try:
            kind = 'console' if replace_console else 'application'
            logger.warning(f'Terminating previous {kind} instance pid={proc.pid}')
            proc.kill()
            terminated = True
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as error:
            logger.error(f'Could not terminate previous instance pid={proc.pid}: {error}')
    return terminated


def _try_create_instance_lock(name):
    """Return a handle that owns the named instance lock, or None while another process holds it."""
    if IS_WINDOWS:
        from ctypes import wintypes
        create_mutex = ctypes.windll.kernel32.CreateMutexW
        create_mutex.argtypes = [wintypes.LPVOID, ctypes.c_int, wintypes.LPCWSTR]
        create_mutex.restype = ctypes.c_void_p
        get_last_error = ctypes.windll.kernel32.GetLastError
        get_last_error.argtypes = []
        get_last_error.restype = ctypes.c_ulong
        error_already_exists = 183
        mutex = create_mutex(0, False, name)
        if not mutex:
            raise ctypes.WinError()
        if get_last_error() == error_already_exists:
            # A contender's handle also keeps the named kernel object alive.
            # Close it, otherwise this process prevents its own recovery.
            ctypes.windll.kernel32.CloseHandle(mutex)
            return None
        return mutex
    import fcntl
    fd = os.open(os.path.join(tempfile.gettempdir(), f'ok-script-{name}.lock'), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _close_instance_lock(handle):
    try:
        if IS_WINDOWS:
            ctypes.windll.kernel32.CloseHandle(handle)
        else:
            os.close(handle)
    except (AttributeError, OSError):
        pass


def _release_mutex():
    global _mutex_handle, _mutex_owner_file
    if _mutex_handle:
        _close_instance_lock(_mutex_handle)
        _mutex_handle = None
    if _mutex_owner_file and _read_owner_pid(_mutex_owner_file) == os.getpid():
        try:
            os.unlink(_mutex_owner_file)
        except OSError:
            pass
    _mutex_owner_file = None


def _retain_mutex(handle, owner_file, gui=False):
    global _mutex_handle, _mutex_owner_file, _mutex_cleanup_registered
    _mutex_handle = handle
    _mutex_owner_file = owner_file
    try:
        temporary = f'{owner_file}.{os.getpid()}.tmp'
        with open(temporary, 'w', encoding='ascii') as file:
            json.dump({'pid': os.getpid(), 'create_time': psutil.Process().create_time(),
                       'executable': sys.executable, 'mode': 'gui' if gui else 'console'}, file)
        os.replace(temporary, owner_file)
    except OSError as error:
        logger.warning(f'Could not record mutex owner: {error}')
    if not _mutex_cleanup_registered:
        atexit.register(_release_mutex)
        _mutex_cleanup_registered = True


def check_mutex(wait_time=5, kill_wait_time=3, gui=False):
    """Acquire this project's instance lock, replacing its console owner for GUI startup."""
    if _mutex_handle:
        return True
    path = os.getcwd()
    # Try to create a named mutex
    mutex_name = hashlib.md5(path.encode()).hexdigest()
    owner_file = os.path.join(tempfile.gettempdir(), f'ok-script-{mutex_name}.pid')
    mutex = _try_create_instance_lock(mutex_name)
    logger.info(f'_CreateMutex {mutex_name}')
    # Check if the mutex already exists
    if mutex is None:
        logger.error(
            f'Another instance of this application is already running {mutex_name}. Waiting for it to disappear.')
        print(f"Another instance of this application is already running. {mutex_name}")

        def try_acquire():
            temp_mutex = _try_create_instance_lock(mutex_name)
            if temp_mutex is not None:
                _retain_mutex(temp_mutex, owner_file, gui=gui)
                logger.info(f"Mutex {mutex_name} disappeared. Proceeding.")
                return True
            return False

        if gui:
            _terminate_previous_instances(owner_file, replace_console=True)

        deadline = time.monotonic() + max(0, wait_time)
        while time.monotonic() < deadline:
            if try_acquire():
                return True
            time.sleep(0.25)

        logger.warning(
            f"Mutex {mutex_name} still exists after {wait_time} seconds; checking its recorded owner.")
        if not _terminate_previous_instances(owner_file):
            logger.error('No safely identifiable previous instance could be terminated.')
            return False

        deadline = time.monotonic() + max(0, kill_wait_time)
        while time.monotonic() < deadline:
            if try_acquire():
                return True
            time.sleep(0.25)
        logger.error(f"Mutex {mutex_name} was not released after terminating its recorded owner.")
        return False

    _retain_mutex(mutex, owner_file, gui=gui)
    return True


def restart_as_admin():
    if not IS_WINDOWS:
        return
    if ctypes.windll.shell32.IsUserAnAdmin() == 0:
        import sys
        ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, " ".join(sys.argv), None, 0)
        sys.exit()


def all_pids() -> list[int]:
    if not IS_WINDOWS:
        return psutil.pids()
    pidbuffer = 512
    bytes_written = ctypes.c_uint32()
    while True:
        pids = (ctypes.c_uint32 * pidbuffer)()
        bufsize = ctypes.sizeof(pids)
        if ctypes.windll.kernel32.K32EnumProcesses(pids, bufsize, ctypes.byref(bytes_written)) == 0:
            return []
        if bytes_written.value < bufsize:
            break
        pidbuffer *= 2
    pidcount = bytes_written.value // 4
    return list(pids[:pidcount])


def get_path(input_string):
    """
    Extracts the path part from the input string.  It assumes the path ends
    before the first space followed by a hyphen.

    Args:
      input_string: The string containing the path and potentially other information.

    Returns:
      The path part of the string, or None if a valid path cannot be extracted.
    """
    try:
        # Split the string at the first occurrence of " -"
        parts = input_string.split(" -", 1)  # Split at " -" only once

        # The first part is the path (hopefully)
        path = parts[0].strip()  # Remove any leading or trailing spaces
        if path.startswith('"') and path.endswith('"'):
            path = path[1:-1]
        # Check if it looks like a valid path (this can be improved, but it's a start)
        if os.path.exists(path):
            return path
        else:
            # If the path doesn't exist, try to see if it's relative to the current directory

            abs_path = os.path.abspath(path)
            if os.path.exists(abs_path):
                return abs_path

            return input_string  # Return None if it isn't a valid existing path
    except:
        return input_string


def _build_windows_start_command(game_cmd: str, game_path: str, arguments=None):
    game_cmd_stripped = game_cmd.strip()
    if game_cmd_stripped.startswith('"'):
        cmd = f'start "" /b {game_cmd_stripped}'
    elif game_cmd_stripped.startswith(game_path):
        args_part = game_cmd_stripped[len(game_path):]
        cmd = f'start "" /b "{game_path}"{args_part}'
    else:
        cmd = f'start "" /b "{game_cmd_stripped}"'
    if arguments:
        cmd += f" {arguments}"
    return cmd


def _split_game_command(game_cmd: str, game_path: str, arguments=None):
    game_cmd_stripped = game_cmd.strip()
    args_part = ""

    if game_cmd_stripped.startswith('"'):
        end_quote_idx = game_cmd_stripped.find('"', 1)
        if end_quote_idx != -1:
            args_part = game_cmd_stripped[end_quote_idx + 1:].strip()
    elif game_cmd_stripped.startswith(game_path):
        args_part = game_cmd_stripped[len(game_path):].strip()

    if arguments:
        args_part = f"{args_part} {arguments}".strip()

    return game_path, args_part


def execute(game_cmd: str, arguments=None, start_method=WINDOWS_START_METHOD_START):
    if game_cmd:
        if '://' in game_cmd:
            try:
                logger.info(f'try execute url {game_cmd}')
                if IS_WINDOWS:
                    os.startfile(game_cmd)
                else:
                    import webbrowser
                    webbrowser.open(game_cmd)
                return True
            except Exception as e:
                logger.error('execute error', e)
        else:
            game_path = get_path(game_cmd)
            if os.path.exists(game_path):
                try:
                    logger.info(f'try execute {game_cmd} {arguments} with {start_method}')
                    working_dir = os.path.dirname(game_path)

                    if not IS_WINDOWS:
                        import shlex
                        _, args_part = _split_game_command(game_cmd, game_path, arguments)
                        subprocess.Popen([game_path, *shlex.split(args_part)], cwd=working_dir,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
                        return True

                    if start_method == WINDOWS_START_METHOD_OS_STARTFILE:
                        _, args_part = _split_game_command(game_cmd, game_path, arguments)
                        os.startfile(game_path, "open", args_part if args_part else None, working_dir, 5)
                        return True

                    cmd = _build_windows_start_command(game_cmd, game_path, arguments)
                    subprocess.Popen(cmd, cwd=working_dir, shell=True,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
                    return True

                except Exception as e:
                    logger.error('execute error', e)
            else:
                logger.error(f'execute error path not exist {game_path}')


def kill_exe(relative_path=None, abs_path=None):
    """
    Kills processes matching either a relative or absolute path to an executable.

    Args:
        relative_path (str, optional):  A relative path to the executable (e.g., 'bin/my_app.exe'). Defaults to None.
        abs_path (str, optional):  An absolute path to the executable (e.g., 'C:/path/to/my_app.exe'). Defaults to None.

    Behavior:
        - If both relative_path and abs_path are provided, abs_path takes precedence.
        - Kills processes whose executable path (proc.info['exe']) either:
            - Starts with the resolved path of the relative_path, OR
            - Exactly matches the provided absolute path (case-insensitive).
        - Skips killing the current process and its parent process.
    """
    try:
        current_pid = os.getpid()
        parent_pid = os.getppid()

        if abs_path:
            # Absolute path takes precedence
            logger.info(f"Killing process(es) with absolute path: {abs_path}")
            abs_path = os.path.normcase(os.path.abspath(abs_path))  # Normalize and make case-insensitive
            for proc in psutil.process_iter(['pid', 'name', 'exe']):
                try:
                    if proc.info['exe'] and os.path.normcase(proc.info['exe']) == abs_path:
                        if proc.pid != current_pid and proc.pid != parent_pid:
                            logger.info(f'Trying to kill the exe {proc.info}')
                            proc.kill()
                        else:
                            logger.info(
                                f'Skipped killing the current or parent process. Current PID: {current_pid}, Parent PID: {parent_pid}, Process Info: {proc.info}')
                except psutil.NoSuchProcess:
                    logger.warning(f"Process {proc.info['pid']} disappeared during iteration.")
                except Exception as e:
                    logger.error(f"Error processing process {proc.info.get('pid', 'N/A')}: {e}")

        elif relative_path:
            logger.info(f"Killing process(es) with relative path: {relative_path}")
            # Resolve relative path to an absolute path
            abs_relative_path = os.path.abspath(relative_path)

            for proc in psutil.process_iter(['pid', 'name', 'exe']):
                try:
                    if proc.info['exe'] and os.path.normpath(proc.info['exe']).startswith(abs_relative_path):
                        if proc.pid != current_pid and proc.pid != parent_pid:
                            logger.info(f'Trying to kill the exe {proc.info}')
                            proc.kill()
                        else:
                            logger.info(
                                f'Skipped killing the current or parent process. Current PID: {current_pid}, Parent PID: {parent_pid}, Process Info: {proc.info}')
                except psutil.NoSuchProcess:
                    logger.warning(f"Process {proc.info['pid']} disappeared during iteration.")

                except Exception as e:
                    logger.error(f"Error processing process {proc.info.get('pid', 'N/A')}: {e}")

        else:
            logger.warning("Both relative_path and abs_path are None.  No processes will be killed.")


    except Exception as e:
        logger.error('An error occurred while trying to kill the process.', e)  # Print traceback


def get_first_gpu_free_memory_mib():
    """
    Gets the free memory (in MiB) of the first available NVIDIA GPU using nvidia-smi.

    Returns:
        int: The free memory in MiB for the first GPU.
             Returns -1 if nvidia-smi is not found, fails, or output cannot be parsed.
    """
    try:
        # Command to execute
        command = [
            "nvidia-smi",
            "--query-gpu=memory.free",
            "--format=csv,noheader,nounits"
        ]

        # Execute the command
        result = subprocess.run(
            command,
            capture_output=True,  # Capture stdout and stderr
            text=True,  # Decode output as text (usually UTF-8)
            check=False  # Don't raise exception on non-zero exit code (we handle it)
        )

        # Check if the command executed successfully
        if result.returncode != 0:
            # print(f"nvidia-smi error (return code {result.returncode}): {result.stderr.strip()}", file=sys.stderr)
            return -1

        # Process the output
        output = result.stdout.strip()
        if not output:
            # print("nvidia-smi returned empty output.", file=sys.stderr)
            return -1

        # nvidia-smi might list multiple GPUs, each on a new line. Get the first one.
        first_gpu_memory_str = output.splitlines()[0]

        # Convert the memory value to an integer
        free_memory_mib = int(first_gpu_memory_str)
        return free_memory_mib

    except FileNotFoundError as e:
        logger.error(
            "Error: 'nvidia-smi' command not found. Make sure NVIDIA drivers are installed and nvidia-smi is in the PATH.",
            e)
        return -1
    except (ValueError, IndexError) as e:
        # ValueError if output is not an integer
        # IndexError if output.splitlines() is empty
        logger.error(f"Error parsing nvidia-smi output:", e)
        # print(f"Raw output was: '{result.stdout}'", file=sys.stderr)
        return -1
    except Exception as e:
        # Catch any other unexpected errors
        logger.error(f"An unexpected error occurred: ", e)
        return -1


def get_current_process_memory_usage():
    """
    Gets the memory usage of the current process.

    Returns:
        A tuple containing:
            - resident_memory (int): Resident Set Size (RSS) in MB.  This is the non-swapped physical memory a process has used.
            - virtual_memory (int): Virtual Memory Size (VMS) in MB. This includes all memory the process can access, including swapped out memory.
            - shared_memory (int/None): Shared memory (SHM) in MB, or None if not available.  This is the memory shared with other processes.  This might not be available on all systems (especially Windows, where psutil may return 0.0).
    """
    process = psutil.Process(os.getpid())
    mem_info = process.memory_info()

    resident_memory_mb = mem_info.rss / (1024 * 1024)  # Convert bytes to MB
    virtual_memory_mb = mem_info.vms / (1024 * 1024)

    try:
        shared_memory_mb = mem_info.shared / (1024 * 1024)
    except AttributeError:
        shared_memory_mb = None  # Shared memory might not be a valid metric on some systems

    return resident_memory_mb, virtual_memory_mb, shared_memory_mb


def parse_resize_size(value):
    """Parse ``WIDTHxHEIGHT`` (also accepts ``*`` or ``,``) into a ``(width, height)`` tuple."""
    match = re.fullmatch(r"\s*(\d+)\s*[xX*,]\s*(\d+)\s*", str(value))
    if not match or int(match.group(1)) <= 0 or int(match.group(2)) <= 0:
        raise argparse.ArgumentTypeError(f"invalid size {value!r}, expected WIDTHxHEIGHT such as 1920x1080")
    return int(match.group(1)), int(match.group(2))


def parse_arguments_to_map(description="main script"):
    """
    Parses command-line arguments using argparse and returns them as a dictionary.

    Args:
        description (str, optional): A description for the argument parser. Defaults to "A script".

    Returns:
        dict: A dictionary where keys are argument names and values are their parsed values.
    """

    parser = argparse.ArgumentParser(description=description, add_help=False)

    # Add your arguments here.  This is just an example - adapt this to your needs!
    parser.add_argument("--help", action="help", help="show this help message and exit")
    parser.add_argument(
        "-t", "--task",
        help="which task to execute as 1-based index, task name, or class name",
        type=str, default="0",
    )
    parser.add_argument("-e", "--exit", action="store_true", help="exit after task")
    parser.add_argument("-h", "--headless", action="store_true", help="start without ui")
    parser.add_argument(
        "-r", "--resize",
        type=parse_resize_size, default=None, metavar="WIDTHxHEIGHT",
        help="resize the game window's client area to this size after the game starts, e.g. 1920x1080",
    )

    args, _ = parser.parse_known_args()

    # Convert the args object to a dictionary
    arg_map = vars(args)  # vars() returns the __dict__ attribute of an object

    # -t 支持数字索引（旧格式）或任务名/类名（新格式）：
    # 数字原样转 int；名字/类名保持字符串，由运行时 get_task 解析为对应任务。
    task = arg_map.get("task")
    if isinstance(task, str):
        stripped = task.strip()
        if stripped.isdigit():
            arg_map["task"] = int(stripped)
        else:
            arg_map["task"] = stripped

    return arg_map


def is_cuda_12_or_above():
    """Checks nvidia-smi output for CUDA version >= 12.0."""
    try:
        # Run nvidia-smi and capture output
        output = subprocess.check_output(['nvidia-smi'], text=True)
        # Search for CUDA Version in the output
        match = re.search(r"CUDA Version:\s*(\d+\.\d+)", output)
        if match:
            version = float(match.group(1))
            logger.info(f"Detected CUDA Version: {version}")
            return version >= 12.0
        else:
            logger.error("CUDA Version string not found in nvidia-smi output.")
            return False
    except FileNotFoundError:
        logger.info("nvidia-smi command not found. Ensure NVIDIA drivers are installed.")
        return False
    except Exception as e:
        logger.error(f"nvidia-smi An error occurred:", e)
        return False


def create_shortcut(exe_path=None, shortcut_name_post=None, description=None, target_path=None, arguments=None):
    """
    Creates a shortcut in the Start Menu for the given executable.

    Args:
        exe_path: The full path to the executable file.
        shortcut_name: The name of the shortcut (without the .lnk extension).
        target_path:  Optional. The full path to the Start Menu location.
                          If None, uses the current user's Start Menu.
    """
    if not IS_WINDOWS:
        logger.warning('create_shortcut is only implemented on Windows')
        return False
    if not exe_path:
        cwd = os.getcwd()
        pattern = os.path.join(cwd, "ok*.exe")  # Construct the search pattern

        # Use glob to find files matching the pattern (case-insensitive)
        matching_files = glob.glob(pattern.lower()) + glob.glob(pattern.upper())  # search both cases

        for filename in glob.glob(pattern):
            exe_path = filename
            break

    if not os.path.exists(exe_path):
        logger.error(f'create_shortcut exe_path {exe_path} not exist')
        return False

    if not os.path.isabs(exe_path):
        exe_path = os.path.abspath(exe_path)

    if target_path is None:
        target_path = os.path.join(os.path.expandvars("%AppData%"), "Microsoft", "Windows", "Start Menu",
                                   "Programs")

    shortcut_name = os.path.splitext(os.path.basename(exe_path))[0]
    if shortcut_name_post:
        shortcut_name += shortcut_name_post

    if not os.path.exists(target_path):
        logger.error(f'create_shortcut target_path {target_path} not exist')
        return False

    shortcut_path = os.path.join(target_path, f"{shortcut_name}.lnk")

    try:
        from win32com.client import Dispatch
        shell = Dispatch('WScript.Shell')
        shortcut = shell.CreateShortcut(shortcut_path)
        shortcut.TargetPath = exe_path
        if arguments is not None:
            shortcut.Arguments = arguments
        shortcut.WorkingDirectory = os.path.dirname(exe_path)
        shortcut.Description = description if description else shortcut_name
        shortcut.IconLocation = exe_path
        shortcut.save()

        logger.info(f"shortcut created at: {shortcut_path} {exe_path}")

    except Exception as e:
        logger.error(f"Error creating shortcut:", e)
        return False
    return shortcut_path


def prevent_sleeping(yes=True):
    # Prevent the system from sleeping
    if not IS_WINDOWS:
        return
    ctypes.windll.kernel32.SetThreadExecutionState(0x80000002 if yes else 0x80000000)
