import os
import threading
import time
from concurrent.futures import Future

import psutil

from ok import Handler, og
from ok import Logger
from ok.device.capture import BaseWindowsCaptureMethod, BrowserCaptureMethod
from ok.core.events import communicate
from ok.core.notifications import alert_error, alert_info
from ok.util.os_support import IS_WINDOWS
from ok.util.process import is_admin, execute, parse_resize_size, WINDOWS_START_METHOD_START

logger = Logger.get_logger(__name__)


class StartController:
    STARTED_WINDOW_MIN_SIZE = (100, 100)
    STARTED_WINDOW_STABLE_SECONDS = 5
    STARTED_WINDOW_POLL_INTERVAL = 0.2
    RESTART_GRACE_SECONDS = 10

    def __init__(self, app_config, exit_event):
        self.config = app_config
        self.exit_event = exit_event
        self.handler = Handler(exit_event, __name__)
        self.start_timeout = app_config.get('start_timeout', 60)
        windows_config = app_config.get('windows') or {}
        self.window_stable_seconds = windows_config.get(
            'window_stable_seconds', self.STARTED_WINDOW_STABLE_SECONDS)
        self.start_exe = windows_config.get('start_exe', True)
        self.start_method = windows_config.get('start_method', WINDOWS_START_METHOD_START)
        self._launch_lock = threading.Lock()
        self._windows_launches = {}
        self._last_windows_launch = (None, 0)
        self.starting = False

    @property
    def _cancel_requested(self):
        event = self.__dict__.get('_cancel_event')
        if event is None:
            event = self.__dict__['_cancel_event'] = threading.Event()
        return event

    @property
    def _pending(self):
        """Tasks requested by :meth:`start` that are not enabled yet, in request order."""
        state = self.__dict__.get('_pending_state')
        if state is None:
            state = self.__dict__['_pending_state'] = (threading.Lock(), [])
        return state

    def is_task_pending(self, task):
        """Whether ``task`` waits for the game to launch before it is queued."""
        lock, tasks = self._pending
        with lock:
            return task in tasks

    def _add_pending(self, task):
        if task is None or isinstance(task, int):
            return
        lock, tasks = self._pending
        with lock:
            if task not in tasks:
                tasks.append(task)
        communicate.task.emit(task)

    def _discard_pending(self, task):
        if task is None or isinstance(task, int):
            return False
        lock, tasks = self._pending
        with lock:
            if task not in tasks:
                return False
            tasks.remove(task)
        communicate.task.emit(task)
        return True

    def cancel_task(self, task):
        """Drop a task that waits for the game to launch.

        If the launch in progress was started for that task, stop waiting for
        the game too. Returns whether the task was pending.
        """
        if not self._discard_pending(task):
            return False
        logger.info(f'cancel pending start of {task}')
        if self.__dict__.get('_active_task') is task:
            self._cancel_requested.set()
        return True

    def cancel_start(self):
        """Stop waiting for the game to launch and drop every task waiting for it.

        The game process is left running.
        """
        logger.info('cancel_start requested')
        self._cancel_requested.set()
        lock, tasks = self._pending
        with lock:
            dropped = list(tasks)
            tasks.clear()
        for task in dropped:
            communicate.task.emit(task)

    def _cancelled(self):
        if self._cancel_requested.is_set():
            logger.info('start cancelled while waiting for the game')
            communicate.starting_emulator.emit(True, None, 0)
            return True
        return False

    def tr(self, message):
        app = getattr(og, "app", None)
        return app.tr(message) if app is not None else message

    @staticmethod
    def _mark_task_enabled(task):
        if not task.enabled:
            task._enabled = True
            task.info_clear()
            task.executor.enqueue_onetime_task(task)
            logger.info(f"enabled task {task}")
        communicate.task.emit(task)

    def _resolve_task(self, task):
        """Map a 0-based one-time task index to its task object.

        CLI callers (``-t``/``-e``) pass an index. Pending entries are matched by
        task identity, so an index has to be resolved before it is tracked there,
        otherwise the launch would drop the request it was started for.
        """
        if not isinstance(task, int):
            return task
        executor = getattr(og, 'executor', None)
        tasks = getattr(executor, 'onetime_tasks', None)
        try:
            return tasks[task]
        except (IndexError, TypeError):
            # An invalid index is reported by _do_start the same way as before.
            return task

    def start(self, task=None, exit_after=False):
        """Launch the game if needed, then run ``task``.

        Until the game is ready the task is pending: :meth:`is_task_pending`
        reports it and :meth:`cancel_task` drops it.
        """
        self.starting = True
        pending_task = self._resolve_task(task)
        self._add_pending(pending_task)
        try:
            self.handler.post(lambda: self.do_start(pending_task, exit_after, from_queue=True))
        except Exception:
            self.starting = False
            self._discard_pending(pending_task)
            raise

    def do_start(self, task=None, exit_after=False, from_queue=False):
        if from_queue and task is not None and not isinstance(task, int) and not self.is_task_pending(task):
            logger.info(f'do_start skipped, {task} was cancelled or already started')
            return False
        if not from_queue:
            # Direct callers (headless run_task) skip start(), so track the task here;
            # otherwise _do_start would treat it as cancelled once the game is up.
            task = self._resolve_task(task)
            self._add_pending(task)
        self.starting = True
        self._cancel_requested.clear()
        self.__dict__['_active_task'] = task
        try:
            return self._do_start(task, exit_after)
        finally:
            self.__dict__['_active_task'] = None
            self._discard_pending(task)
            self.starting = False

    def _do_start(self, task=None, exit_after=False):
        if (owner := getattr(getattr(og, 'executor', None), 'exclusive_owner', None)) is not None:
            logger.info(f'do_start refused, executor held by {owner}')
            communicate.starting_emulator.emit(
                True, self.tr('Cannot start: the app is controlled by {owner}').format(owner=owner), 0)
            return False
        manager = getattr(og, 'device_manager', None)
        if isinstance(getattr(manager, 'macos_window_config', None), dict):
            device = manager.get_preferred_device()
            if (not device or device.get('device') == 'macos') and not (
                    getattr(manager, 'child_session_config', None) and manager.uses_child_session()):
                return self._start_macos(task, exit_after)
        communicate.starting_emulator.emit(False, None, self.start_timeout)
        tasks_to_enable = []
        try:
            if isinstance(task, int):
                task = og.executor.onetime_tasks[task]
                logger.info(f"enable param task {task}")

            if task and task.enabled and task.paused:
                if not self._child_task_ready():
                    return False
                logger.info(f"resume paused task {task}")
                if exit_after:
                    task.exit_after_task = True
                    communicate.task.emit(task)
                task.unpause()
                communicate.starting_emulator.emit(True, None, 0)
                return True

            if task and og.executor.current_task and og.executor.current_task != task:
                if not self._child_task_ready():
                    return False
                logger.info(f"queue task while another task is running {task}")
                if exit_after:
                    task.exit_after_task = True
                self._mark_task_enabled(task)
                if og.executor.paused:
                    og.executor.start()
                communicate.starting_emulator.emit(True, None, 0)
                return True
        except Exception as e:
            logger.error(f'do_start resume exception: {e}', e)
            communicate.starting_emulator.emit(True, self.tr('Start failed: {error}').format(error=e), 0)
            return False

        try:
            logger.info(f'do_start: call do_refresh {self.start_exe}')
            og.device_manager.do_refresh(True)
        except Exception as e:
            logger.error(f'do_start do_refresh exception: {e}', e)
            communicate.starting_emulator.emit(True, self.tr(str(e)), 0)
            return False

        try:
            if self.start_exe:
                if not self.start_device(initial_refresh_done=True):
                    return False
            else:
                logger.info('windows.start_exe is False, skip start_device')
                if not self._child_task_ready(wait=True):
                    return False
                self.resize_to_requested_size()
            self.check_auto_hdr()
            self._start_gpu_driver_post_processing_check()

            def add_task_to_enable(enable_task):
                if enable_task and enable_task not in tasks_to_enable:
                    tasks_to_enable.append(enable_task)

            for start_task in og.executor.get_all_tasks():
                if getattr(start_task, 'enable_after_start', False):
                    logger.info(f"enable_after_start task {start_task}")
                    add_task_to_enable(start_task)

            lock, pending = self._pending
            with lock:
                if task is not None and not isinstance(task, int) and task not in pending:
                    logger.info(f'{task} was cancelled while the game was starting')
                    task = None
                waiting = list(pending)
                pending.clear()

            if task:
                add_task_to_enable(task)
                if exit_after:
                    task.exit_after_task = True
            # Tasks requested during this launch run once the game is ready.
            for waiting_task in waiting:
                add_task_to_enable(waiting_task)

            for task in tasks_to_enable:
                self._mark_task_enabled(task)

            og.executor.start()
            communicate.starting_emulator.emit(True, None, 0)
            return True
        except Exception as e:
            logger.error(f'do_start exception: {e}', e)
            communicate.starting_emulator.emit(True, self.tr('Start failed: {error}').format(error=e), 0)
            return False

    def _start_macos(self, task, exit_after):
        """Prepare and arm only after the bound target remains frontmost."""
        manager = og.device_manager
        executor = og.executor
        previous = []
        handoff_started = False
        try:
            if executor.current_task is not None and executor.current_task is not task:
                raise RuntimeError('已有任务运行，请先停止')
            active = getattr(manager, 'interaction', None)
            if (active is not None and getattr(active, 'guard', None) is not None
                    and active.guard.is_open
                    and any(item.enabled for item in executor.get_all_tasks())):
                raise RuntimeError('已有任务运行，请先停止')
            communicate.starting_emulator.emit(False, None, self.start_timeout)
            if self._cancelled() or self.exit_event.is_set():
                communicate.starting_emulator.emit(True, None, 0)
                return False
            manager.prepare_macos_capture(timeout=8.0)
            target = manager.window_target
            deadline = time.monotonic() + min(self.start_timeout, 30)
            while not target.is_foreground():
                if self._cancelled() or self.exit_event.is_set():
                    communicate.starting_emulator.emit(True, None, 0)
                    return False
                if time.monotonic() >= deadline:
                    raise RuntimeError('等待游戏前台超时 / Timed out waiting for game foreground')
                self._cancel_requested.wait(.1)
            seconds = getattr(task, 'config', {}).get('Preparation Seconds', 8)
            if type(seconds) is not int or not 0 <= seconds <= 300:
                raise RuntimeError('准备时间须为 0–300 的整数秒')
            deadline = time.monotonic() + seconds
            while True:
                if self._cancelled() or self.exit_event.is_set():
                    communicate.starting_emulator.emit(True, None, 0)
                    return False
                if manager.window_target is not target or not target.is_foreground():
                    raise RuntimeError('准备期间游戏失去前台，启动已取消')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cancel_requested.wait(min(.1, remaining))
            if error := self.check_device_error():
                raise RuntimeError(error)
            lock, pending = self._pending
            with lock:
                has_pending = bool(pending)
            if (task is None and not has_pending
                    and not any(item.enabled or getattr(item, 'enable_after_start', False)
                                for item in executor.get_all_tasks())):
                # The main start control may prepare only. Keep input disarmed
                # until an actual task or enabled trigger needs it.
                communicate.starting_emulator.emit(True, None, 0)
                return True
            interaction = manager.interaction
            handoff_started = True
            interaction.on_run()
            if self._cancelled() or self.exit_event.is_set():
                interaction.invalidate('start cancelled')
                communicate.starting_emulator.emit(True, None, 0)
                return False
            tasks = [item for item in executor.get_all_tasks()
                     if getattr(item, 'enable_after_start', False)]
            lock, pending = self._pending
            with lock:
                if task is not None and task in pending:
                    tasks.append(task)
                tasks.extend(pending)
                pending.clear()
            # Keep the upstream task objects and their configuration; no
            # keyboard or mouse input is sent until all gates pass.
            tasks = list(dict.fromkeys(tasks))
            if not tasks and task is not None:
                interaction.invalidate('start cancelled')
                return False
            for item in tasks:
                item.ensure_device_capabilities()
                previous.append((item, item.enabled, item.exit_after_task, item.paused))
                if item is task and exit_after:
                    item.exit_after_task = True
                self._mark_task_enabled(item)
            # The watchdog and every post use this same lock. Once a watchdog
            # closes the gate, this launch must not silently reopen it.
            with interaction.guard.lock:
                interaction.guard.check()
                if self._cancelled() or self.exit_event.is_set():
                    raise RuntimeError('启动已取消')
                executor.start()
                for item in tasks:
                    if item.paused:
                        item._paused = False
                        communicate.task.emit(item)
            communicate.starting_emulator.emit(True, None, 0)
            return True
        except Exception as error:
            for item, enabled, previous_exit, paused in previous:
                if not enabled and item.enabled:
                    item._enabled = False
                    item.executor.remove_onetime_task(item)
                item.exit_after_task = previous_exit
                item._paused = paused
                communicate.task.emit(item)
            interaction = getattr(manager, 'interaction', None)
            if handoff_started and interaction is not None:
                interaction.invalidate('macOS start failed')
            logger.error(f'macOS start failed: {error}', error)
            communicate.starting_emulator.emit(True, str(error), 0)
            return False

    def _wait_until_device_ready(self, refresh_first=True):
        wait_until = time.time() + self.start_timeout
        first_check = True
        while not self.exit_event.is_set():
            if self._cancelled():
                return False
            if refresh_first or not first_check:
                og.device_manager.do_refresh(True)
            first_check = False
            error = self.check_device_error()
            if error is None:
                return True
            logger.warning(f'waiting for game to start: {error}')
            remaining_time = wait_until - time.time()
            if remaining_time <= 0:
                logger.error(f'waiting for game to start timed out: {error}')
                communicate.starting_emulator.emit(True, self.tr('Start game timeout!'), 0)
                return False
            communicate.starting_emulator.emit(False, None, int(remaining_time))
            time.sleep(2)
        return False

    def _wait_until_started_window_stable(self):
        wait_until = time.monotonic() + self.start_timeout
        stable_size = None
        stable_since = None
        min_width, min_height = self.STARTED_WINDOW_MIN_SIZE

        while not self.exit_event.is_set():
            if self._cancelled():
                return False
            hwnd_window = getattr(og.device_manager, 'hwnd_window', None)
            if hwnd_window is not None:
                hwnd_window.do_update_window_size()
                size = (hwnd_window.width, hwnd_window.height)
                # A child-session window has no host handle; it reports existence instead.
                found = hwnd_window.hwnd or (getattr(hwnd_window, 'is_child_session', False) and hwnd_window.exists)
                if found and size[0] >= min_width and size[1] >= min_height:
                    now = time.monotonic()
                    if size != stable_size:
                        logger.info(f'waiting for started window to stabilize, current size {size[0]}x{size[1]}')
                        stable_size = size
                        stable_since = now
                    elif now - stable_since >= self.window_stable_seconds:
                        logger.info(f'started window size stable for {self.window_stable_seconds}s: {size[0]}x{size[1]}')
                        return True
                else:
                    stable_size = None
                    stable_since = None

            remaining_time = wait_until - time.monotonic()
            if remaining_time <= 0:
                communicate.starting_emulator.emit(True, self.tr('Start game timeout!'), 0)
                return False
            time.sleep(self.STARTED_WINDOW_POLL_INTERVAL)
        return False

    def _launch_arguments(self, device):
        args = None
        dx11_config = og.global_config.get_config('Launch with DX11')
        if dx11_config and dx11_config.get('Launch with DX11'):
            args = "-dx11 -d3d11 -force-d3d11"
        if device['device'] == "windows":
            launch_arguments = (self.config.get('windows') or {}).get('launch_arguments')
            if callable(launch_arguments):
                launch_arguments = launch_arguments()
            if launch_arguments:
                args = f'{args or ""} {launch_arguments}'.strip()
        return args

    def _child_task_ready(self, *, wait=False):
        """Even paths that skip starting the executable need a usable Windows agent."""
        manager = og.device_manager
        if not IS_WINDOWS or not getattr(manager, 'child_session_config', None) or not manager.uses_child_session():
            return True
        return self._probe_child_agent(manager.child_session_client(), wait=wait) is not None

    def _probe_child_agent(self, client, *, wait=False, connection=None, window=False):
        """Use a live report from the same connection throughout game startup."""
        from ok.child_session import AGENT_TIMEOUT_SECONDS, host, protocol, win_api

        if self.exit_event.is_set() or self._cancelled():
            return None
        reply = client.probe(window=window)
        if self.exit_event.is_set() or self._cancelled():
            return None
        if wait and (not reply or reply.get('_connection') is None):
            communicate.child_session_connect.emit()
            if reply and reply.get('error') == protocol.ADMIN_REQUIRED:
                # The UI explains how to close the old agent and retry.
                communicate.starting_emulator.emit(True, None, 0)
                return None
            timeout = max(self.start_timeout, AGENT_TIMEOUT_SECONDS)
            communicate.starting_emulator.emit(False, None, int(timeout))
            ready = client.wait_until_reachable(timeout, self.exit_event, self._cancelled)
            if self.exit_event.is_set() or self._cancel_requested.is_set():
                return None
            if ready:
                return self._probe_child_agent(client)

        # The socket can change as soon as probe() releases the client lock.
        observed = reply.get('_connection') if reply else None
        if (observed is None or observed is not client.connection_id
                or (connection is not None and observed is not connection)
                or (window and type(reply.get('exists')) is not bool)
                or protocol.agent_issue(reply, win_api.child_session_id(), host.project_dir(),
                                        host.settings().get('elevate', True), window=window)):
            communicate.starting_emulator.emit(
                True, self.tr('Child session is not ready. Open the Child Session tab and connect.'), 0)
            return None
        return reply

    def _start_child_session(self, device, initial_refresh_done=False):
        """Make sure the agent in the child session is ready, then launch the game there."""
        from ok.child_session.protocol import AgentError
        client = og.device_manager.child_session_client()
        ready = self._probe_child_agent(client, wait=True)
        if ready is None:
            return False
        connection = ready['_connection']
        og.device_manager.do_refresh(True)
        # A cached absence may come from an earlier agent or a failed lookup.
        report = self._probe_child_agent(client, connection=connection, window=True)
        if report is None:
            return False
        if not report['exists']:
            path = og.device_manager.get_exe_path(device)
            if not path:
                communicate.starting_emulator.emit(
                    True, self.tr('Game path does not exist, Please open game manually!'), 0)
                return False
            args = self._launch_arguments(device)
            if self.exit_event.is_set() or self._cancelled():
                return False
            logger.info(f'starting game in the child session {path} {args or ""}')
            try:
                client.call('launch', expected_connection=connection, path=path, args=args or '',
                            cwd=os.path.dirname(path))
            except AgentError as e:
                logger.error(f'child session launch failed: {e}')
                communicate.starting_emulator.emit(True, self.tr("Start game failed, please start game first"), 0)
                return False
            if not self._wait_until_started_window_stable():
                return False
        if not self._wait_until_device_ready(refresh_first=not initial_refresh_done):
            return False
        # Popups in the child session (from Windows or other apps) can take the foreground;
        # tasks start with the game in front.
        window = og.device_manager.hwnd_window
        if window is not None and getattr(window, 'is_child_session', False):
            if self.exit_event.is_set() or self._cancelled():
                return False
            if not window.bring_to_front(expected_connection=connection):
                logger.warning('could not bring the game window in front in the child session')
        if self._probe_child_agent(client, connection=connection) is None:
            return False
        communicate.starting_emulator.emit(True, None, 0)
        return True

    @staticmethod
    def _game_running(full_path):
        # full_path belongs to the captured game. The launch command may instead
        # point at a persistent storefront or a URL.
        if not IS_WINDOWS or not full_path or not os.path.isabs(full_path):
            return False
        from ok.child_session.win_api import current_session_id, process_session_id

        session = current_session_id()
        target = os.path.normcase(full_path)
        return any(os.path.normcase(proc.info['exe']) == target and process_session_id(proc.pid) == session
                   for proc in psutil.process_iter(['exe']) if proc.info['exe'])

    def _windows_target_present(self, device, path):
        full_path = device.get('full_path')
        # Updates can briefly leave neither a window nor a process between
        # clients. Give the replacement a chance to appear before dispatching.
        last_path, last_time = self._last_windows_launch
        restarting = device.get('real_hwnd') or (
            last_path == path and time.monotonic() - last_time <= self.start_timeout)
        grace = min(self.RESTART_GRACE_SECONDS, self.start_timeout) if restarting else 0
        deadline = time.monotonic() + grace
        while True:
            window = getattr(og.device_manager, 'hwnd_window', None)
            if window is not None:
                window.do_update_window_size()
                if window.hwnd:
                    return True
            if self._game_running(full_path):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.exit_event.is_set() or self._cancel_requested.is_set():
                return False
            time.sleep(min(1, remaining))

    def _start_windows(self, device, path):
        # The task executor and the UI can both request a start while the
        # launcher is still updating. Share the outcome, including failures.
        key = os.path.normcase(path) if os.path.isabs(path) else path
        with self._launch_lock:
            pending = self._windows_launches.get(key)
            if pending is None:
                launch = self._windows_launches[key] = Future()
        if pending is not None:
            # The owner can wait for a restart, a stable window, then a usable frame.
            timeout = min(self.RESTART_GRACE_SECONDS, self.start_timeout) + 2 * self.start_timeout
            try:
                return pending.result(timeout=timeout)
            except TimeoutError:
                if pending.done():
                    return pending.result()
                communicate.starting_emulator.emit(True, self.tr('Start game timeout!'), 0)
                return False
        try:
            result = self._ensure_windows_ready(device, path, key)
            launch.set_result(result)
            return result
        except BaseException as error:
            launch.set_exception(error)
            raise
        finally:
            with self._launch_lock:
                del self._windows_launches[key]

    def _ensure_windows_ready(self, device, path, key):
        present = self._windows_target_present(device, key)
        if self.exit_event.is_set() or self._cancelled():
            return False
        if present:
            logger.info('game already running, waiting for the window and capture')
        elif not self._launch_device(device, path):
            return False
        ready = self._wait_until_started_window_stable() and self._wait_until_device_ready()
        self._last_windows_launch = (key, time.monotonic())
        return ready

    def _launch_device(self, device, path):
        logger.info(f"starting game {path}")
        if execute(path, arguments=self._launch_arguments(device), start_method=self.start_method):
            return True
        communicate.starting_emulator.emit(True, self.tr("Start game failed, please start game first"), 0)
        return False

    def start_device(self, initial_refresh_done=False):
        device = og.device_manager.get_preferred_device()
        logger.info(f'start_device: {device}')

        if device and device.get('device') == 'macos':
            if getattr(og.device_manager, 'child_session_config', None) and og.device_manager.uses_child_session():
                og.device_manager.do_start(notify=False)
                client = og.device_manager.child_session_client()
                client.call('ping')
                client.frame()
                if not client.call('window_info').get('foreground'):
                    raise RuntimeError('The configured child window must be in the foreground')
                communicate.starting_emulator.emit(True, None, 0)
                return True
            interaction = og.device_manager.interaction
            if (interaction is not None and interaction.guard.is_open
                    and og.device_manager.capture_method.connected()):
                return True
            if og.executor.current_task is not None:
                raise RuntimeError('游戏或画面已中断，请在主控重新启动任务')
            og.device_manager.prepare_macos_capture(timeout=8.0)
            return True

        if device and device['device'] == 'windows' and og.device_manager.uses_child_session():
            return self._start_child_session(device, initial_refresh_done)

        if device and not device['connected']:
            if device['device'] == "windows" and not is_admin():
                communicate.starting_emulator.emit(True,
                                                   self.tr("PC version requires admin privileges, Please restart this app with admin privileges!"),
                                                   0)
                communicate.restart_admin.emit()
                return False
            path = og.device_manager.get_exe_path(device)
            if not path:
                communicate.starting_emulator.emit(True,
                                                   self.tr('Game path does not exist, Please open game manually!'), 0)
                return False
            if device['device'] == 'windows':
                if not self._start_windows(device, path):
                    return False
            elif not self._launch_device(device, path) or not self._wait_until_device_ready():
                return False
        elif not self._wait_until_device_ready(refresh_first=not initial_refresh_done):
            return False
        # Here rather than in _do_start: tasks that restart the game call start_device directly.
        self.resize_to_requested_size()
        communicate.starting_emulator.emit(True, None, 0)
        return True

    def check_auto_hdr(self):
        if not IS_WINDOWS or not (self.config.get('windows') or {}).get('check_auto_hdr', False):
            return
        try:
            from ok.util.gpu_driver_settings import is_auto_hdr_enabled

            device_manager = og.device_manager
            device = device_manager.get_preferred_device()
            if not device or device.get('device') != 'windows':
                return
            from ok.device.capture_methods.windows_graphics_hdr import WindowsGraphicsCaptureHDRMethod

            if isinstance(getattr(device_manager, 'capture_method', None), WindowsGraphicsCaptureHDRMethod):
                return
            hwnd_window = getattr(device_manager, 'hwnd_window', None)
            target_exe_path = getattr(hwnd_window, 'exe_full_path', None) or device.get('full_path')
            if is_auto_hdr_enabled(target_exe_path):
                message = self.tr('Auto HDR is enabled, tasks might not work correctly!')
                logger.error(message)
                alert_error(message, tray=True)
        except Exception as e:
            logger.error(f'check_auto_hdr exception: {e}', e)

    def _start_gpu_driver_post_processing_check(self):
        if not IS_WINDOWS:
            return
        thread = self.__dict__.get('_gpu_driver_check_thread')
        if thread is not None and thread.is_alive():
            logger.debug('gpu driver post-processing check already running; skipping duplicate check')
            return
        thread = threading.Thread(
            target=self.check_gpu_driver_post_processing,
            name='gpu-driver-check',
            daemon=True,
        )
        self.__dict__['_gpu_driver_check_thread'] = thread
        thread.start()

    def check_gpu_driver_post_processing(self):
        if not IS_WINDOWS:
            # The checks read Windows display and NVIDIA driver settings.
            return
        try:
            from ok.util.gpu_driver_settings import get_enabled_gpu_driver_post_processing
            device_manager = getattr(og, 'device_manager', None)
            hwnd_window = getattr(device_manager, 'hwnd_window', None)
            target_exe_path = getattr(hwnd_window, 'exe_full_path', None) if hwnd_window else None
            target_hwnd = getattr(hwnd_window, 'hwnd', None) if hwnd_window else None
            if not target_exe_path and device_manager:
                device = device_manager.get_preferred_device()
                target_exe_path = device.get('full_path') if device else None
            enabled_features = get_enabled_gpu_driver_post_processing(target_exe_path, target_hwnd)
        except Exception as e:
            logger.error(f'check_gpu_driver_post_processing exception: {e}', e)
            return

        if enabled_features:
            warning_lines = [
                self.tr('{vendor} {feature} is enabled and may cause malfunctions!').format(
                    vendor=feature.vendor,
                    feature=feature.feature,
                )
                for feature in enabled_features
            ]
            if any(feature.vendor == 'NVIDIA' and feature.feature in (
                    'Filter Profile', 'RTX HDR', 'RTX Dynamic Vibrance') for feature in enabled_features):
                warning_lines.append(self.tr('Try using Alt+F3 to turn it off.'))
            logger.warning('\n'.join(warning_lines))
            communicate.notification.emit(
                '\n'.join(warning_lines),
                self.tr('GPU Driver Warning'),
                True,
                True,
                'start',
                None,
                None,
            )

    def configured_resize_size(self):
        """The size chosen in "Resize Game Window To", or None for "Only When Unsupported".

        The choice applies only while "Auto Resize Game Window" is on, and only when it is
        one of the app's ``supported_resolution['resize_to']`` sizes.
        """
        from ok.util.GlobalConfig import RESIZE_GAME_WINDOW_TO, resize_size_options
        supported_resolution = (getattr(self, 'config', None) or {}).get('supported_resolution') or {}
        choices = resize_size_options(supported_resolution.get('resize_to'))
        global_config = getattr(og, 'global_config', None)
        if not choices or global_config is None:
            return None
        try:
            basic_options = global_config.get_config('Basic Options') or {}
        except Exception as e:
            logger.warning(f'read Basic Options failed: {e}')
            return None
        if not basic_options.get('Auto Resize Game Window', True):
            return None
        value = basic_options.get(RESIZE_GAME_WINDOW_TO)
        if value not in choices:
            return None
        return parse_resize_size(value)

    def requested_resize_size(self):
        """``--resize WIDTHxHEIGHT`` if given; it overrides the "Resize Game Window To" setting."""
        args = getattr(getattr(og, 'ok', None), 'args', None) or {}
        return args.get('resize') or self.configured_resize_size()

    def resize_to_requested_size(self):
        """Resize to :meth:`requested_resize_size` once the game is ready."""
        size = self.requested_resize_size()
        if not size:
            return None
        capture_method = og.device_manager.capture_method
        if not isinstance(capture_method, BaseWindowsCaptureMethod) or capture_method.hwnd_window is None:
            logger.warning(f'resize to {size[0]}x{size[1]} ignored, the capture method is not a Windows window')
            return False
        hwnd_window = capture_method.hwnd_window
        # A game resets its own resolution at times (a few seconds after launch, after login),
        # so keep the requested size in force for the whole run, not only now.
        hwnd_window.enforce_size(size)
        if hwnd_window.width == size[0] and hwnd_window.height == size[1]:
            logger.info(f'resize: window is already {size[0]}x{size[1]}')
            return True
        logger.info(f'resize: resizing game window from {hwnd_window.width}x{hwnd_window.height} '
                    f'to {size[0]}x{size[1]}')
        success = bool(hwnd_window.try_resize_to([size], force=True))
        if not success:
            alert_error(self.tr('Resize game window to {size} failed!').format(size=f'{size[0]}x{size[1]}'),
                        tray=True)
        return success

    def check_resolution(self, frame=None):
        error = None
        supported_resolution = self.config.get(
            'supported_resolution', {})
        supported_ratio = supported_resolution.get('ratio')
        min_size = supported_resolution.get('min_size')
        resize_to = supported_resolution.get('resize_to')
        force_ratio = supported_resolution.get('force_ratio')
        capture_method = og.device_manager.capture_method
        is_windows_capture = isinstance(capture_method, BaseWindowsCaptureMethod)
        auto_resize_enabled = (
            not is_windows_capture
            or og.global_config.get_config('Basic Options').get('Auto Resize Game Window', True)
        )
        supported, resolution = og.executor.check_frame_and_resolution(supported_ratio, min_size, frame=frame)
        if not supported:
            resize_success = False
            if resize_to and is_windows_capture and auto_resize_enabled:
                if chosen := self.configured_resize_size():
                    # Try the size chosen in settings first.
                    resize_to = [chosen] + [size for size in resize_to if tuple(size) != chosen]
                resize_success = capture_method.hwnd_window.try_resize_to(resize_to)
            if not resize_success:
                error = self.tr(
                    'Resolution {resolution} check failed, some tasks might not work correctly!').format(
                    resolution=resolution)
                if supported_ratio:
                    error += self.tr(', the supported ratio is {supported_ratio}').format(
                        supported_ratio=supported_ratio)
                if min_size:
                    error += self.tr(', the supported min resolution is {min_size}').format(
                        min_size=f'{min_size[0]}x{min_size[1]}')
        if error and not auto_resize_enabled:
            logger.info(f'check_resolution: {error}')
            alert_info(error)
            return None
        if force_ratio:
            return error
        elif error:
            alert_error(error, tray=True)

    def check_device_error(self):
        try:
            device = og.device_manager.get_preferred_device()
            if not device:
                return self.tr('No game selected!')
            error_msg = self.tr("{} is not connected, please select the game window.").format(
                device.get('nick', ''))
            logger.info(f'test check_device_error msg: {error_msg}')
            if og.device_manager.capture_method is None:
                return self.tr("Selected capture method is not supported by the game or your system!")
            if not og.device_manager.device_connected():
                logger.warning(f'Emulator is not connected {og.device_manager.device}')
                return self.tr("Emulator is not connected, start the emulator first!")
            if isinstance(og.device_manager.capture_method,
                          BrowserCaptureMethod) and not og.device_manager.capture_method.connected():
                logger.info(f"start browser")
                og.device_manager.capture_method.start_browser()
            if not og.device_manager.capture_method.connected():
                logger.warning(f'Game window is not connected {og.device_manager.capture_method}')
                return error_msg
            if isinstance(og.device_manager.capture_method, BaseWindowsCaptureMethod):

                if not og.device_manager.capture_method.hwnd_window.pos_valid:
                    hwnd_window = og.device_manager.capture_method.hwnd_window
                    if hwnd_window.hwnd and hwnd_window.window_width > 0 and hwnd_window.window_height > 0:
                        from ok.util.window import resize_window
                        logger.info(
                            f"Window pos invalid, trying to center window with size {hwnd_window.window_width}x{hwnd_window.window_height}")
                        resize_window(hwnd_window.hwnd, hwnd_window.window_width, hwnd_window.window_height)
                        hwnd_window.do_update_window_size()
                    if not og.device_manager.capture_method.hwnd_window.pos_valid:
                        return self.tr(
                            'Window is minimized or out of screen, and don\'t use full-screen exclusive mode!')
            frame = self.try_capture_a_frame()
            if frame is None:
                logger.error(f'check_device_error: try_capture_a_frame returned None')
                return self.tr('Capture failed, please check game window')
            logger.info(f'check_device_error: capturing frame {frame.shape[1], frame.shape[0]}')
            if og.executor.feature_set is not None:
                logger.info(f'check_device_error: checking feature_set size')
                if not og.executor.feature_set.check_size(frame):
                    logger.error(f'check_device_error: feature_set check_size failed')
                    return self.tr(
                        'Image resource load failed, please try install again.(Don\'t put the app in Downloads folder)')
            else:
                logger.info(f'check_device_error: feature_set is None')

            logger.info(f'check_device_error: checking resolution')
            # A static WGC target may not produce another frame. Validate the
            # successful capture above instead of timing out and reporting 0x0.
            resolution_error = self.check_resolution(frame=frame)
            if resolution_error:
                logger.error(f'check_device_error: resolution_error: {resolution_error}')
                return resolution_error

            if device and device['device'] == "adb" and self.config.get('adb'):
                started = og.device_manager.adb_ensure_in_front()
                if not started:
                    return self.tr("Can't start game, make sure the game is installed")
        except FileNotFoundError as e:
            raise e
        except Exception as e:
            logger.error(f'check_device_error exception: {str(e)}', e)
            return self.tr(str(e))

    @staticmethod
    def try_capture_a_frame():
        start = time.time()
        while True:
            # A running executor may own the capture; wait for it rather than
            # polling a lock it releases only briefly between frames.
            frame = og.device_manager.capture_method.get_frame(busy_wait=1)
            if frame is not None:
                return frame
            logger.info(f'try_capture_a_frame: frame is None, retrying...')
            if time.time() - start > 5:
                logger.error(f'time out try_capture_a_frame')
                return None
            time.sleep(0.1)
