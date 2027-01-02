"""Direct launch of the child-session agent into a target Windows child session.

Instead of relying on Explorer's Startup folder (which waits ~40-120s and starts
non-elevated, requiring a UAC prompt inside the child session), the host launches
the agent directly into the child session using its linked elevated token via a
one-shot SYSTEM Task Scheduler task (matching ok-manager's ChildSessionProcessLauncher).
"""

import ctypes
import os
import subprocess
import tempfile
import time
import uuid
from ctypes import wintypes
from xml.sax.saxutils import escape as xml_escape

from ok.child_session import host, win_api
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_DUPLICATE = 0x0002
_TOKEN_QUERY = 0x0008
_TOKEN_ADJUST_PRIVILEGES = 0x0020
_SE_PRIVILEGE_ENABLED = 0x00000002
_MAXIMUM_ALLOWED = 0x02000000
_SECURITY_IMPERSONATION = 2
_TOKEN_PRIMARY = 1
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_TOKEN_ELEVATION_TYPE = 18
_TOKEN_LINKED_TOKEN = 19
_TOKEN_ELEVATION = 20
_TOKEN_ELEVATION_TYPE_LIMITED = 3
_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_WAIT_TIMEOUT = 0x102
_ERROR_CANCELLED = 1223

_ANCHOR_PROCESSES = ('explorer.exe', 'sihost.exe', 'ctfmon.exe', 'taskhostw.exe')
# LocalSystem, LocalService and NetworkService.
_SERVICE_SIDS = frozenset({'S-1-5-18', 'S-1-5-19', 'S-1-5-20'})


class _LUID(ctypes.Structure):
    _fields_ = [('LowPart', wintypes.DWORD), ('HighPart', wintypes.LONG)]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [('Luid', _LUID), ('Attributes', wintypes.DWORD)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [('PrivilegeCount', wintypes.DWORD), ('Privileges', _LUID_AND_ATTRIBUTES * 1)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ('cb', wintypes.DWORD),
        ('lpReserved', wintypes.LPWSTR),
        ('lpDesktop', wintypes.LPWSTR),
        ('lpTitle', wintypes.LPWSTR),
        ('dwX', wintypes.DWORD),
        ('dwY', wintypes.DWORD),
        ('dwXSize', wintypes.DWORD),
        ('dwYSize', wintypes.DWORD),
        ('dwXCountChars', wintypes.DWORD),
        ('dwYCountChars', wintypes.DWORD),
        ('dwFillAttribute', wintypes.DWORD),
        ('dwFlags', wintypes.DWORD),
        ('wShowWindow', wintypes.WORD),
        ('cbReserved2', wintypes.WORD),
        ('lpReserved2', ctypes.c_void_p),
        ('hStdInput', wintypes.HANDLE),
        ('hStdOutput', wintypes.HANDLE),
        ('hStdError', wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('hProcess', wintypes.HANDLE),
        ('hThread', wintypes.HANDLE),
        ('dwProcessId', wintypes.DWORD),
        ('dwThreadId', wintypes.DWORD),
    ]


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.DWORD),
        ('fMask', wintypes.ULONG),
        ('hwnd', wintypes.HWND),
        ('lpVerb', wintypes.LPCWSTR),
        ('lpFile', wintypes.LPCWSTR),
        ('lpParameters', wintypes.LPCWSTR),
        ('lpDirectory', wintypes.LPCWSTR),
        ('nShow', ctypes.c_int),
        ('hInstApp', wintypes.HINSTANCE),
        ('lpIDList', ctypes.c_void_p),
        ('lpClass', wintypes.LPCWSTR),
        ('hkeyClass', wintypes.HKEY),
        ('dwHotKey', wintypes.DWORD),
        ('hIconOrMonitor', wintypes.HANDLE),
        ('hProcess', wintypes.HANDLE),
    ]


def _advapi32():
    lib = ctypes.WinDLL('advapi32', use_last_error=True)
    lib.OpenProcessToken.restype = wintypes.BOOL
    lib.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    lib.LookupPrivilegeValueW.restype = wintypes.BOOL
    lib.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(_LUID)]
    lib.AdjustTokenPrivileges.restype = wintypes.BOOL
    lib.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE, wintypes.BOOL, ctypes.POINTER(_TOKEN_PRIVILEGES),
        wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
    ]
    lib.GetTokenInformation.restype = wintypes.BOOL
    lib.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    lib.DuplicateTokenEx.restype = wintypes.BOOL
    lib.DuplicateTokenEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    lib.CreateProcessAsUserW.restype = wintypes.BOOL
    lib.CreateProcessAsUserW.argtypes = [
        wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW), ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    return lib


def _kernel32():
    lib = ctypes.WinDLL('kernel32', use_last_error=True)
    lib.GetCurrentProcess.restype = wintypes.HANDLE
    lib.GetCurrentProcess.argtypes = []
    lib.OpenProcess.restype = wintypes.HANDLE
    lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    lib.CloseHandle.restype = wintypes.BOOL
    lib.CloseHandle.argtypes = [wintypes.HANDLE]
    lib.WaitForSingleObject.restype = wintypes.DWORD
    lib.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    lib.GetExitCodeProcess.restype = wintypes.BOOL
    lib.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    return lib


def _wtsapi32():
    lib = ctypes.WinDLL('wtsapi32', use_last_error=True)
    lib.WTSQueryUserToken.restype = wintypes.BOOL
    lib.WTSQueryUserToken.argtypes = [wintypes.ULONG, ctypes.POINTER(wintypes.HANDLE)]
    return lib


def _userenv():
    lib = ctypes.WinDLL('userenv', use_last_error=True)
    lib.CreateEnvironmentBlock.restype = wintypes.BOOL
    lib.CreateEnvironmentBlock.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.BOOL]
    lib.DestroyEnvironmentBlock.restype = wintypes.BOOL
    lib.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
    return lib


def _try_enable_privilege(privilege_name: str) -> None:
    advapi = _advapi32()
    kernel = _kernel32()
    token = wintypes.HANDLE()
    try:
        if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), _TOKEN_ADJUST_PRIVILEGES | _TOKEN_QUERY,
                                       ctypes.byref(token)):
            return
        luid = _LUID()
        if not advapi.LookupPrivilegeValueW(None, privilege_name, ctypes.byref(luid)):
            return
        tp = _TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = _SE_PRIVILEGE_ENABLED
        advapi.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None)
    except Exception:
        pass
    finally:
        if token.value:
            kernel.CloseHandle(token)


def _token_dword(token: wintypes.HANDLE, info_class: int) -> int:
    value = wintypes.DWORD()
    ret_len = wintypes.DWORD()
    name = 'TokenElevationType' if info_class == _TOKEN_ELEVATION_TYPE else 'TokenElevation'
    if not _advapi32().GetTokenInformation(token, info_class, ctypes.byref(value),
                                           ctypes.sizeof(value), ctypes.byref(ret_len)):
        raise OSError(f'GetTokenInformation({name}) failed (error {ctypes.get_last_error()})')
    if ret_len.value != ctypes.sizeof(value):
        raise OSError(f'invalid {name} size: {ret_len.value}')
    return value.value


def _try_get_linked_elevated_token(token: wintypes.HANDLE) -> wintypes.HANDLE | None:
    if _token_dword(token, _TOKEN_ELEVATION_TYPE) != _TOKEN_ELEVATION_TYPE_LIMITED:
        return None

    advapi = _advapi32()
    kernel = _kernel32()
    ret_len = wintypes.DWORD()
    raw_linked = wintypes.HANDLE()
    if not advapi.GetTokenInformation(token, _TOKEN_LINKED_TOKEN, ctypes.byref(raw_linked),
                                      ctypes.sizeof(raw_linked), ctypes.byref(ret_len)):
        raise OSError(f'GetTokenInformation(TokenLinkedToken) failed (error {ctypes.get_last_error()})')
    if not raw_linked.value:
        raise OSError('limited token has no linked token')

    primary = wintypes.HANDLE()
    try:
        if advapi.DuplicateTokenEx(raw_linked, _MAXIMUM_ALLOWED, None, _SECURITY_IMPERSONATION,
                                   _TOKEN_PRIMARY, ctypes.byref(primary)):
            return primary
        raise OSError(f'DuplicateTokenEx(linked) failed (error {ctypes.get_last_error()})')
    finally:
        kernel.CloseHandle(raw_linked)


def _create_process_as_user(primary_token: wintypes.HANDLE, session_id: int, command_line: str,
                            work_dir: str, elevated: bool) -> tuple[bool, int, str]:
    advapi = _advapi32()
    kernel = _kernel32()
    userenv = _userenv()
    env_block = ctypes.c_void_p()
    try:
        userenv.CreateEnvironmentBlock(ctypes.byref(env_block), primary_token, False)
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.lpDesktop = r'winsta0\default'
        pi = _PROCESS_INFORMATION()
        cmd_buf = ctypes.create_unicode_buffer(command_line)
        if advapi.CreateProcessAsUserW(
            primary_token,
            None,
            cmd_buf,
            None,
            None,
            False,
            _CREATE_UNICODE_ENVIRONMENT | _CREATE_NO_WINDOW,
            env_block,
            work_dir,
            ctypes.byref(si),
            ctypes.byref(pi),
        ):
            pid = int(pi.dwProcessId)
            kernel.CloseHandle(pi.hThread)
            kernel.CloseHandle(pi.hProcess)
            policy = 'admin required' if elevated else 'admin optional'
            return True, pid, f'created agent process ({policy}, pid={pid}) in session {session_id}'
        err = ctypes.get_last_error()
        return False, 0, f'CreateProcessAsUserW failed for session {session_id} (error {err})'
    finally:
        if env_block.value:
            userenv.DestroyEnvironmentBlock(env_block)


def _token_user_sid(token: wintypes.HANDLE) -> str:
    import win32security
    sid, _attributes = win32security.GetTokenInformation(token.value, win32security.TokenUser)
    return win32security.ConvertSidToStringSid(sid)


def _launch_from_token(token: wintypes.HANDLE, session_id: int, command_line: str,
                       work_dir: str, elevate: bool) -> tuple[bool, int, str]:
    # Early in a logon the only anchor in the session can belong to a service account, for
    # example a SYSTEM taskhostw.exe. An agent started from it would write its state file to
    # the system profile, where the host never looks, and block the user's own agent. Report
    # a failure instead, so the caller retries until a user token is available.
    try:
        sid = _token_user_sid(token)
    except Exception as e:
        return False, 0, f'could not read the token user for session {session_id}: {e}'
    if sid in _SERVICE_SIDS:
        return False, 0, f'skipped service account token {sid} in session {session_id}'

    advapi = _advapi32()
    kernel = _kernel32()
    primary = wintypes.HANDLE()
    try:
        # A full or unsplit token can already be elevated. Verify the exact
        # primary token passed to CreateProcessAsUserW in either case.
        linked = _try_get_linked_elevated_token(token) if elevate else None
        if linked is not None:
            primary = linked
        elif not advapi.DuplicateTokenEx(token, _MAXIMUM_ALLOWED, None, _SECURITY_IMPERSONATION,
                                        _TOKEN_PRIMARY, ctypes.byref(primary)):
            return False, 0, f'DuplicateTokenEx failed for session {session_id} (error {ctypes.get_last_error()})'
        if elevate and not _token_dword(primary, _TOKEN_ELEVATION):
            return False, 0, f'admin rights required but the token for session {session_id} is not elevated'
        return _create_process_as_user(primary, session_id, command_line, work_dir, elevated=elevate)
    except OSError as exc:
        return False, 0, f'could not launch agent in session {session_id}: {exc}'
    finally:
        if primary.value:
            kernel.CloseHandle(primary)


def _find_anchor_pids(session_id: int) -> list[int]:
    import psutil
    by_name = {name: [] for name in _ANCHOR_PROCESSES}
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            name = (proc.info['name'] or '').lower()
            if name in by_name and win_api.process_session_id(proc.info['pid']) == session_id:
                by_name[name].append(proc.info['pid'])
        except Exception:
            continue
    pids = []
    for name in _ANCHOR_PROCESSES:
        pids.extend(by_name[name])
    return pids


def launch_in_session(session_id: int, executable: str, arguments: str,
                      working_dir: str | None = None, elevate: bool = True) -> tuple[bool, int, str]:
    """Launch ``executable`` inside ``session_id`` using WTSQueryUserToken or an anchor token."""
    if not os.path.exists(executable):
        return False, 0, f'executable not found: {executable}'

    for priv in ('SeDebugPrivilege', 'SeAssignPrimaryTokenPrivilege', 'SeIncreaseQuotaPrivilege', 'SeTcbPrivilege'):
        _try_enable_privilege(priv)

    command_line = f'"{executable}" {arguments}'.strip()
    work_dir = working_dir or os.path.dirname(executable) or os.getcwd()
    kernel = _kernel32()
    advapi = _advapi32()

    wts_token = wintypes.HANDLE()
    if _wtsapi32().WTSQueryUserToken(int(session_id), ctypes.byref(wts_token)) and wts_token.value:
        try:
            ok, pid, msg = _launch_from_token(wts_token, session_id, command_line, work_dir, elevate=elevate)
            if ok:
                return ok, pid, msg
            wts_error = f'WTS token: {msg}'
        finally:
            kernel.CloseHandle(wts_token)
    else:
        wts_error = f'WTSQueryUserToken failed (error {ctypes.get_last_error()})'

    last_error = 'no interactive desktop process found yet'
    for pid in _find_anchor_pids(session_id):
        h_proc = kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h_proc:
            last_error = f'OpenProcess(pid={pid}) failed (error {ctypes.get_last_error()})'
            continue
        h_token = wintypes.HANDLE()
        try:
            if not advapi.OpenProcessToken(h_proc, _TOKEN_DUPLICATE | _TOKEN_QUERY, ctypes.byref(h_token)):
                last_error = f'OpenProcessToken(pid={pid}) failed (error {ctypes.get_last_error()})'
                continue
            ok, new_pid, msg = _launch_from_token(h_token, session_id, command_line, work_dir, elevate=elevate)
            if ok:
                return ok, new_pid, msg
            last_error = msg
        finally:
            if h_token.value:
                kernel.CloseHandle(h_token)
            kernel.CloseHandle(h_proc)
    return False, 0, f'session {session_id}: {wts_error}, desktop: {last_error}'


def _agent_launch_args(project_dir: str, elevate: bool = True) -> str:
    # Only Startup may prompt inside the child session. Keep the host's requirement
    # explicit even if another launch updates the configuration before this one runs.
    flag = '--elevated' if elevate else '--no-elevate'
    return f'"{host.agent_script()}" --project "{project_dir}" {flag}'


def _build_system_task_xml(executable: str, arguments: str, working_dir: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        '  <Principals>\n'
        '    <Principal id="Author">\n'
        '      <UserId>S-1-5-18</UserId>\n'
        '      <RunLevel>HighestAvailable</RunLevel>\n'
        '    </Principal>\n'
        '  </Principals>\n'
        '  <Settings>\n'
        '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n'
        '    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n'
        '    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n'
        '    <AllowHardTerminate>true</AllowHardTerminate>\n'
        '    <StartWhenAvailable>false</StartWhenAvailable>\n'
        '    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n'
        '    <AllowStartOnDemand>true</AllowStartOnDemand>\n'
        '    <Enabled>true</Enabled>\n'
        '    <Hidden>true</Hidden>\n'
        '    <ExecutionTimeLimit>PT1M</ExecutionTimeLimit>\n'
        '  </Settings>\n'
        '  <Actions Context="Author">\n'
        '    <Exec>\n'
        f'      <Command>{xml_escape(executable)}</Command>\n'
        f'      <Arguments>{xml_escape(arguments)}</Arguments>\n'
        f'      <WorkingDirectory>{xml_escape(working_dir)}</WorkingDirectory>\n'
        '    </Exec>\n'
        '  </Actions>\n'
        '</Task>\n'
    )


def _run_schtasks(args: list[str], timeout: float = 15.0) -> tuple[int, str]:
    proc = subprocess.run(
        ['schtasks.exe', *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=_CREATE_NO_WINDOW,
    )
    output = f'{proc.stdout or ""} {proc.stderr or ""}'.strip()
    return proc.returncode, output


def launch_via_system_task(session_id: int, project_dir: str, elevate: bool = True) -> tuple[bool, str]:
    """Run a one-shot SYSTEM scheduled task to launch the agent into ``session_id``."""
    task_name = f'OkScript_ChildAgent_{uuid.uuid4().hex}'
    xml_path = os.path.join(tempfile.gettempdir(), f'{task_name}.xml')
    pythonw = host._pythonw()
    no_elev = '' if elevate else ' --no-elevate'
    arguments = f'"{host.agent_script()}" --launch-in-session {int(session_id)} --project "{project_dir}"{no_elev}'
    xml = _build_system_task_xml(pythonw, arguments, project_dir)
    created = False
    try:
        with open(xml_path, 'w', encoding='utf-16') as f:
            f.write(xml)
        code, out = _run_schtasks(['/Create', '/TN', task_name, '/XML', xml_path, '/F'])
        if code != 0:
            return False, f'schtasks /Create failed (code {code}): {out}'
        created = True
        code, out = _run_schtasks(['/Run', '/TN', task_name])
        if code != 0:
            return False, f'schtasks /Run failed (code {code}): {out}'
        return True, f'scheduled one-shot SYSTEM launch for session {session_id}'
    except Exception as e:
        return False, f'one-shot SYSTEM task failed: {e}'
    finally:
        try:
            os.remove(xml_path)
        except OSError:
            pass
        if created:
            time.sleep(1.5)
            try:
                _run_schtasks(['/Delete', '/TN', task_name, '/F'])
            except Exception:
                pass


def request_elevation(executable, params, project_dir):
    """Return the process handle to the caller or the extended Windows failure."""
    shell32 = ctypes.WinDLL('shell32', use_last_error=True)
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = _SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = 'runas'
    sei.lpFile = executable
    sei.lpParameters = params
    sei.lpDirectory = project_dir
    sei.nShow = 0

    ctypes.set_last_error(0)
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error()
        reason = {_ERROR_CANCELLED: 'UAC cancelled', 5: 'access denied'}.get(err, 'elevation failed')
        return None, f'{reason} (ShellExecuteExW, error {err})'
    if not sei.hProcess:
        return None, 'elevation request did not return a process handle'
    return sei.hProcess, ''


def _launch_via_host_uac(session_id: int, project_dir: str, elevate: bool = True) -> tuple[bool, str]:
    """Elevate a short-lived helper on the host so it can create the one-shot SYSTEM task."""
    no_elev = '' if elevate else ' --no-elevate'
    params = f'"{host.agent_script()}" --launch-helper {int(session_id)} --project "{project_dir}"{no_elev}'
    kernel = _kernel32()
    process, error = request_elevation(host._pythonw(), params, project_dir)
    if not process:
        return False, f'host helper: {error}'
    try:
        wait = kernel.WaitForSingleObject(process, 30000)
        if wait == _WAIT_TIMEOUT:
            return False, 'timed out waiting for the elevated launch helper'
        if wait != 0:
            return False, f'waiting for the elevated launch helper failed (error {ctypes.get_last_error()})'
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(process, ctypes.byref(exit_code)):
            return False, f'GetExitCodeProcess failed for the elevated helper (error {ctypes.get_last_error()})'
        if exit_code.value == 0:
            return True, f'host UAC helper scheduled a SYSTEM launch for session {session_id}'
        return False, f'elevated helper exited with code {exit_code.value}'
    finally:
        kernel.CloseHandle(process)


def launch_agent_in_session(session_id: int, project_dir: str, elevate: bool = True) -> tuple[bool, str]:
    """Request an agent launch without a UAC prompt inside the child session.

    Success means a process was created or a launch was scheduled. Only the
    client's handshake can confirm the agent's session and elevation.

    1. Tries direct CreateProcessAsUserW (succeeds if already SYSTEM).
    2. If running as Administrator, creates a one-shot SYSTEM scheduled task.
    3. Otherwise triggers one host-side UAC helper that runs step 2.
    """
    ok, _pid, msg = launch_in_session(
        session_id,
        host._pythonw(),
        _agent_launch_args(project_dir, elevate=elevate),
        working_dir=project_dir,
        elevate=elevate,
    )
    if ok:
        return True, msg
    logger.info(f'direct agent launch failed (session={session_id}, elevate={elevate}): {msg}')
    if win_api.is_elevated():
        return launch_via_system_task(session_id, project_dir, elevate=elevate)
    return _launch_via_host_uac(session_id, project_dir, elevate=elevate)
