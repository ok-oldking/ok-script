"""Drive an installed Edge or Chrome over the Chrome DevTools Protocol.

Covers the part of Playwright's async API that browser capture uses, with the same names, so the
capture code reads the same: launch a persistent context, list and open pages, navigate, evaluate
in every frame (including cross-site iframes, which Chromium runs in their own process), init
scripts, permissions, viewport and screenshots. It needs no Node.js runtime and no browser
download, only the ``websockets`` package.

The browser is started with Playwright's default command-line switches, so it behaves the same:
no sync, sign-in prompts, first-run pages, extensions or background updates.
"""

import asyncio
import base64
import glob
import itertools
import json
import os
import re
import subprocess
import time

from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

# Playwright's default Chromium switches (chromiumSwitches.ts, Playwright 1.65), minus
# --no-sandbox: the page is a public website, so the renderer sandbox stays on.
DISABLED_FEATURES = [
    'AvoidUnnecessaryBeforeUnloadCheckSync', 'DestroyProfileOnBrowserClose', 'HttpsUpgrades',
    'HttpsFirstBalancedModeAutoEnable', 'LensOverlay', 'MediaRouter', 'PaintHolding',
    'ThirdPartyStoragePartitioning', 'AvoidCorsURLLoaderRestartOnRedirect', 'TcpPortRandomizationWin',
    'OptimizationHints', 'NetworkTimeServiceQuerying', 'AimEnabled', 'PreconnectToSearch',
    'msForceBrowserSignIn', 'msEdgeUpdateLaunchServicesPreferredVersion',
]
ENABLED_FEATURES = ['CDPScreenshotNewSurface', 'SkipListAccountsWithoutGaiaCookies']
DEFAULT_SWITCHES = [
    '--disable-field-trial-config', '--disable-background-networking',
    '--disable-background-timer-throttling', '--disable-backgrounding-occluded-windows',
    '--disable-back-forward-cache', '--disable-breakpad',
    '--disable-component-extensions-with-background-pages', '--disable-component-update',
    '--no-default-browser-check', '--disable-default-apps', '--disable-dev-shm-usage',
    '--disable-edgeupdater', '--disable-extensions', '--allow-pre-commit-input',
    '--disable-hang-monitor', '--disable-ipc-flooding-protection', '--disable-popup-blocking',
    '--disable-prompt-on-repost', '--disable-renderer-backgrounding', '--disable-updater-scheduler',
    '--force-color-profile=srgb', '--metrics-recording-only', '--no-first-run',
    '--password-store=basic', '--use-mock-keychain', '--no-service-autorun',
    '--disable-search-engine-choice-screen', '--unsafely-disable-devtools-self-xss-warnings',
    '--enable-unsafe-swiftshader',
    # Edge otherwise relaunches itself on Windows and the process started here exits.
    '--edge-skip-compat-layer-relaunch',
    '--disable-stack-profiler', '--disable-infobars', '--disable-sync', '--do-not-de-elevate',
]
HEADLESS_SWITCHES = [
    '--headless', '--hide-scrollbars', '--mute-audio',
    '--blink-settings=primaryHoverType=2,availableHoverTypes=2,primaryPointerType=4,availablePointerTypes=4',
]

# Web permission names (as Playwright takes them) to CDP permission types.
PERMISSIONS = {
    'geolocation': ['geolocation'], 'midi': ['midi'], 'notifications': ['notifications'],
    'camera': ['videoCapture'], 'microphone': ['audioCapture'], 'background-sync': ['backgroundSync'],
    'clipboard-read': ['clipboardReadWrite'], 'clipboard-write': ['clipboardSanitizedWrite'],
    'payment-handler': ['paymentHandler'], 'midi-sysex': ['midiSysex'], 'storage-access': ['storageAccess'],
    'local-fonts': ['localFonts'], 'screen-wake-lock': ['wakeLockScreen'],
    'local-network-access': ['localNetworkAccess', 'localNetwork', 'loopbackNetwork'],
}

EXECUTABLES = {'msedge': 'msedge.exe', 'chrome': 'chrome.exe'}
INSTALL_DIRS = {
    'msedge': [r'%ProgramFiles(x86)%\Microsoft\Edge\Application', r'%ProgramFiles%\Microsoft\Edge\Application',
               r'%LocalAppData%\Microsoft\Edge\Application'],
    'chrome': [r'%ProgramFiles%\Google\Chrome\Application', r'%ProgramFiles(x86)%\Google\Chrome\Application',
               r'%LocalAppData%\Google\Chrome\Application'],
}

# An arrow function or function expression is called with the argument; anything else is evaluated
# as a script (an expression or statements), like Playwright's evaluate.
FUNCTION_RE = re.compile(r'^\s*(async\s+)?(function\b|(\([^()]*(\([^()]*\)[^()]*)*\)|[A-Za-z_$][\w$]*)\s*=>)')

_NO_ARG = object()


class Error(Exception):
    """A browser call failed."""


class TargetClosedError(Error):
    """The page, frame or browser went away."""


def find_executable(channel):
    """Return the path of the installed browser for a channel ('msedge', 'chrome' or 'chromium')."""
    if channel == 'chromium':
        # Playwright's downloaded build, newest first.
        pattern = os.path.expandvars(r'%LocalAppData%\ms-playwright\chromium-*\chrome-win*\chrome.exe')
        found = sorted(glob.glob(pattern), key=lambda p: int(re.search(r'chromium-(\d+)', p).group(1)),
                       reverse=True)
        return found[0] if found else None
    exe = EXECUTABLES.get(channel)
    if exe is None:
        raise Error(f'Unknown browser channel: {channel}')
    try:
        import winreg
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                path = winreg.QueryValue(root, rf'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}')
            except OSError:
                continue
            path = path.strip('"')
            if path and os.path.isfile(path):
                return path
    except ImportError:
        pass
    for folder in INSTALL_DIRS[channel]:
        path = os.path.join(os.path.expandvars(folder), exe)
        if os.path.isfile(path):
            return path
    return None


def build_args(user_args, headless):
    """Merge repeated feature lists since Chromium keeps only the last occurrence of a switch."""
    merged = {
        '--disable-features': list(DISABLED_FEATURES),
        '--enable-features': list(ENABLED_FEATURES),
        '--disable-blink-features': [],
    }
    args = []
    for arg in [*DEFAULT_SWITCHES, *(HEADLESS_SWITCHES if headless else []), *user_args]:
        name, _, value = arg.partition('=')
        if name in merged:
            merged[name].extend(v for v in value.split(',') if v and v not in merged[name])
        else:
            args.append(arg)
    args += [f'{name}={",".join(values)}' for name, values in merged.items() if values]
    return args


async def launch_persistent_context(user_data_dir, channel='msedge', executable_path=None, headless=False,
                                    args=(), viewport=None, device_scale_factor=1, timeout=30):
    """Start the browser with a persistent profile and return its BrowserContext.

    Raises Error when the browser is not installed or exits before it can be reached, for example
    because another browser already runs with the same profile.
    """
    executable = executable_path or find_executable(channel)
    if not executable or not os.path.isfile(executable):
        raise Error(f'Browser {executable or channel} is not installed')
    user_data_dir = os.path.abspath(user_data_dir)
    os.makedirs(user_data_dir, exist_ok=True)
    port_file = os.path.join(user_data_dir, 'DevToolsActivePort')
    try:
        os.remove(port_file)
    except FileNotFoundError:
        pass
    command = [executable, *build_args(list(args), headless), f'--user-data-dir={user_data_dir}',
               '--remote-debugging-port=0', 'about:blank']
    logger.info(f'launching {executable}')
    process, job = await asyncio.get_running_loop().run_in_executor(None, _start_process, command)
    try:
        endpoint = await _read_endpoint(port_file, process, timeout)
        connection = await Connection.open(endpoint)
        context = BrowserContext(connection, process, viewport, device_scale_factor)
        context._job = job
        await context._start()
        return context
    except BaseException:
        _kill_tree(process.pid)
        raise


def _start_process(command):
    """Start the browser in a job that ends it, and every process it starts, when this process
    exits, even by a crash: the browser must not outlive the app that drives it. Started
    suspended so no helper process starts before it is in the job."""
    flags = 0
    job = None
    if os.name == 'nt':
        flags = 0x00000004  # CREATE_SUSPENDED
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=flags)
    if os.name == 'nt':
        try:
            job = _kill_on_exit_job(int(process._handle))
        except Exception as e:
            logger.warning(f'browser will not be closed if this app is killed: {e}')
        finally:
            import ctypes
            ctypes.windll.ntdll.NtResumeProcess(int(process._handle))
    return process, job


def _kill_on_exit_job(process_handle):
    import win32job
    job = win32job.CreateJobObject(None, '')
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    info['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    win32job.AssignProcessToJobObject(job, process_handle)
    return job  # keep it open: closing the last handle ends the browser


async def _read_endpoint(port_file, process, timeout):
    deadline = time.monotonic() + timeout
    while True:
        try:
            with open(port_file, encoding='utf-8') as f:
                lines = f.read().split()
            if len(lines) >= 2:
                return f'ws://127.0.0.1:{lines[0]}{lines[1]}'
        except OSError:
            pass
        if process.poll() is not None:
            raise Error(f'Browser exited with code {process.returncode} before it could be reached '
                        '(is another browser using the same profile?)')
        if time.monotonic() > deadline:
            raise TimeoutError(f'Browser did not open its DevTools port in {timeout}s')
        await asyncio.sleep(0.05)


def _process_tree(pid):
    import psutil
    try:
        parent = psutil.Process(pid)
        return parent.children(recursive=True) + [parent]
    except psutil.Error:
        return []


def _kill_tree(pid, processes=None):
    """Kill the browser and its helpers. Pass the tree read while the browser ran: once it exits,
    helpers it leaves (crashpad) no longer list it as their parent."""
    import psutil
    processes = (processes or []) + _process_tree(pid)
    for process in processes:
        try:
            process.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(processes, timeout=5)


class Connection:
    """One websocket to the browser; page and iframe sessions share it (flattened sessions)."""

    def __init__(self, ws):
        self._ws = ws
        self._ids = itertools.count(1)
        self._pending = {}
        self._handlers = {}
        self._close_handlers = []
        self.closed = False
        self._reader = asyncio.get_running_loop().create_task(self._read())

    @classmethod
    async def open(cls, url):
        from websockets.asyncio.client import connect
        ws = await connect(url, max_size=None, ping_interval=None, compression=None, open_timeout=10)
        return cls(ws)

    async def send(self, method, params=None, session_id=None, timeout=None):
        if self.closed:
            raise TargetClosedError('Browser connection is closed')
        message_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._pending[message_id] = (future, method)
        message = {'id': message_id, 'method': method, 'params': params or {}}
        if session_id:
            message['sessionId'] = session_id
        try:
            await self._ws.send(json.dumps(message))
            if timeout:
                return await asyncio.wait_for(future, timeout)
            return await future
        except asyncio.TimeoutError:
            raise TimeoutError(f'{method} timed out after {timeout}s') from None
        except Exception as e:
            if self.closed and not isinstance(e, Error):
                raise TargetClosedError('Browser connection is closed') from e
            raise
        finally:
            self._pending.pop(message_id, None)

    def on(self, method, handler, session_id=None):
        self._handlers.setdefault((session_id, method), []).append(handler)

    def remove_session(self, session_id):
        for key in [key for key in self._handlers if key[0] == session_id]:
            del self._handlers[key]

    def on_close(self, handler):
        self._close_handlers.append(handler)

    async def close(self):
        try:
            await self._ws.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(self._reader, 2)
        except Exception:
            self._reader.cancel()

    async def _read(self):
        try:
            async for raw in self._ws:
                message = json.loads(raw)
                if 'id' in message:
                    future, method = self._pending.get(message['id'], (None, None))
                    if future is None or future.done():
                        continue
                    if 'error' in message:
                        error = message['error']
                        cls = TargetClosedError if _is_closed_error(error.get('message', '')) else Error
                        future.set_exception(cls(f'{method}: {error.get("message")}'))
                    else:
                        future.set_result(message.get('result', {}))
                    continue
                handlers = self._handlers.get((message.get('sessionId'), message.get('method')))
                for handler in list(handlers or ()):
                    try:
                        handler(message.get('params', {}))
                    except Exception as e:
                        logger.error(f'CDP event handler for {message.get("method")} failed', e)
        except Exception as e:
            if not self.closed:
                logger.debug(f'CDP connection ended: {e}')
        finally:
            self.closed = True
            for future, _ in list(self._pending.values()):
                if not future.done():
                    future.set_exception(TargetClosedError('Browser connection is closed'))
            for handler in self._close_handlers:
                try:
                    handler()
                except Exception as e:
                    logger.error('CDP close handler failed', e)


def _is_closed_error(message):
    return any(text in message for text in (
        'Session with given id not found', 'Target closed', 'No target with given id',
        'Cannot find context with specified id', 'Execution context was destroyed'))


class Session:
    def __init__(self, connection, session_id, target_id):
        self.connection = connection
        self.id = session_id
        self.target_id = target_id

    async def send(self, method, params=None, timeout=None):
        return await self.connection.send(method, params, self.id, timeout)

    def on(self, method, handler):
        self.connection.on(method, handler, self.id)

    def dispose(self):
        self.connection.remove_session(self.id)


def _spawn(coro):
    task = asyncio.get_running_loop().create_task(coro)
    task.add_done_callback(_log_task_error)
    return task


def _log_task_error(task):
    if not task.cancelled() and task.exception() is not None:
        error = task.exception()
        if not isinstance(error, TargetClosedError):
            logger.debug(f'CDP background task failed: {error!r}')


class BrowserContext:
    """The browser and its default profile, as Playwright's persistent BrowserContext."""

    def __init__(self, connection, process, viewport, device_scale_factor):
        self._connection = connection
        self._process = process
        self._viewport = dict(viewport) if viewport else None
        self._device_scale_factor = device_scale_factor
        self._pages = {}
        self._init_scripts = []
        self._closed = False
        self._job = None

    async def _start(self):
        self._connection.on('Target.attachedToTarget', self._on_attached)
        self._connection.on('Target.detachedFromTarget', self._on_detached)
        self._connection.on_close(self._on_disconnected)
        # Existing pages are attached before this returns; new ones wait until set up.
        await self._connection.send('Target.setAutoAttach',
                                    {'autoAttach': True, 'waitForDebuggerOnStart': True, 'flatten': True})
        deadline = time.monotonic() + 5
        while not self._pages and time.monotonic() < deadline:
            await asyncio.sleep(0.02)  # the about:blank start page can appear just after the port opens
        await asyncio.gather(*(page._ready for page in list(self._pages.values())), return_exceptions=True)

    @property
    def pages(self):
        return [page for page in self._pages.values() if page._ready.done() and not page.is_closed()]

    async def new_page(self):
        result = await self._connection.send('Target.createTarget', {'url': 'about:blank'})
        target_id = result['targetId']
        deadline = time.monotonic() + 30
        while target_id not in self._pages:
            if self._connection.closed or time.monotonic() > deadline:
                raise TargetClosedError('New page was not attached')
            await asyncio.sleep(0.01)
        page = self._pages[target_id]
        await page._ready
        return page

    async def add_init_script(self, script=None, path=None):
        if script is None:
            with open(path, encoding='utf-8') as f:
                script = f.read()
        self._init_scripts.append(script)
        for page in list(self._pages.values()):
            await page._add_init_script(script)

    async def grant_permissions(self, permissions, origin=None):
        mapped = []
        for permission in permissions:
            if permission not in PERMISSIONS:
                raise Error(f'Unknown permission: {permission}')
            mapped.extend(PERMISSIONS[permission])
        params = {'permissions': mapped}
        if origin and origin != '*':
            params['origin'] = origin
        try:
            await self._connection.send('Browser.grantPermissions', params)
        except Error:
            if 'local-network-access' not in permissions:
                raise
            # Browsers that know only the newest name refuse the older ones.
            params['permissions'] = [p for p in mapped if p not in ('localNetwork', 'loopbackNetwork')]
            await self._connection.send('Browser.grantPermissions', params)

    async def close(self):
        if self._closed:
            return
        self._closed = True
        loop = asyncio.get_running_loop()
        tree = await loop.run_in_executor(None, _process_tree, self._process.pid)
        if not self._connection.closed:
            try:
                await self._connection.send('Browser.close', timeout=5)
            except Exception as e:
                logger.debug(f'Browser.close failed: {e}')
        try:
            await loop.run_in_executor(None, self._process.wait, 5)
        except subprocess.TimeoutExpired:
            logger.warning('browser did not exit in 5s, ending its processes')
        # Edge and Chrome can leave helper processes (crashpad) that keep the profile open.
        await loop.run_in_executor(None, _kill_tree, self._process.pid, tree)
        await self._connection.close()

    def _on_attached(self, params):
        info = params['targetInfo']
        session = Session(self._connection, params['sessionId'], info['targetId'])
        if info['type'] == 'page':
            page = Page(self, session, info)
            self._pages[info['targetId']] = page
            _spawn(page._initialize(params.get('waitingForDebugger', False)))
        else:
            _spawn(_release(session, params.get('waitingForDebugger', False)))

    def _on_detached(self, params):
        for target_id, page in list(self._pages.items()):
            if page._session.id == params.get('sessionId'):
                page._mark_closed()
                del self._pages[target_id]

    def _on_disconnected(self):
        self._closed = True
        for page in self._pages.values():
            page._mark_closed()
        self._pages.clear()


async def _release(session, waiting):
    """Let a target this client does not drive (worker, service worker) run, then stop listening."""
    try:
        if waiting:
            await session.send('Runtime.runIfWaitingForDebugger')
        await session.connection.send('Target.detachFromTarget', {'sessionId': session.id})
    except Error:
        pass


class Page:
    def __init__(self, context, session, target_info):
        self._context = context
        self._session = session
        self._sessions = {session.id: session}
        self._frames = {}
        self._main_frame = None
        self._contexts = {}  # frame id -> (session, execution context id)
        self._changed = asyncio.Event()
        self._loaded = set()  # loader ids of main-frame documents that fired load
        self._load_handlers = []
        self._closed = False
        self._ready = asyncio.get_running_loop().create_future()
        self._initial_url = target_info.get('url', '')
        self.keyboard = Keyboard(self)
        self.mouse = Mouse(self, self.keyboard)

    # Playwright API

    @property
    def url(self):
        return self._main_frame.url if self._main_frame else self._initial_url

    @property
    def main_frame(self):
        return self._main_frame

    @property
    def frames(self):
        others = [f for f in self._frames.values() if f is not self._main_frame and not f._detached]
        return ([self._main_frame] if self._main_frame else []) + others

    def is_closed(self):
        return self._closed

    def on(self, event, handler):
        """Register a synchronous callback for future main-frame loads."""
        if event != 'load':
            raise ValueError(f'Unsupported page event: {event}')
        self._load_handlers.append(handler)

    async def evaluate(self, expression, arg=_NO_ARG):
        return await self._main_frame.evaluate(expression, arg)

    async def title(self):
        return await self.evaluate('document.title')

    async def goto(self, url, timeout=30000):
        """Navigate the main frame and wait for its load event; timeout in ms, 0 waits without limit."""
        try:
            await asyncio.wait_for(self._navigate(url), timeout / 1000 if timeout else None)
        except asyncio.TimeoutError:
            raise TimeoutError(f'Loading {url} took longer than {timeout} ms') from None

    async def _navigate(self, url):
        # Page.navigate itself returns only once the server has answered.
        result = await self._session.send('Page.navigate', {'url': url})
        if result.get('errorText'):
            raise Error(f'Navigation to {url} failed: {result["errorText"]}')
        loader_id = result.get('loaderId')
        if not loader_id:
            return  # same-document navigation
        while loader_id not in self._loaded:
            if self._closed:
                raise TargetClosedError(f'Page closed while loading {url}')
            await self._wait_change(None)

    async def bring_to_front(self):
        await self._session.send('Page.bringToFront')

    async def set_viewport_size(self, viewport_size):
        self._viewport = dict(viewport_size)
        await self._apply_viewport(self._viewport)

    async def screenshot(self, type='png', timeout=30000):
        result = await self._session.send('Page.captureScreenshot', {'format': type},
                                          timeout=timeout / 1000 if timeout else None)
        return base64.b64decode(result['data'])

    async def close(self):
        if self._closed:
            return
        await self._context._connection.send('Target.closeTarget', {'targetId': self._session.target_id})
        deadline = time.monotonic() + 5
        while not self._closed and time.monotonic() < deadline:
            await self._wait_change(0.1)

    # Setup

    async def _initialize(self, waiting):
        try:
            await self._setup_session(self._session)
            if self._context._viewport:
                await self._apply_viewport(self._context._viewport)
        except Error as e:
            logger.debug(f'page setup failed: {e}')
        finally:
            await self._run(self._session, waiting)
            if not self._ready.done():
                self._ready.set_result(None)

    async def _run(self, session, waiting):
        if waiting:
            try:
                await session.send('Runtime.runIfWaitingForDebugger')
            except Error:
                pass

    async def _setup_session(self, session):
        """Track a page or iframe target's frames and scripts. A paused target (waiting for the
        debugger) is set up before its first script runs, so the init scripts run in it too."""
        session.on('Page.frameAttached', lambda p: self._on_frame_attached(session, p))
        session.on('Page.frameNavigated', lambda p: self._on_frame_navigated(session, p))
        session.on('Page.frameDetached', self._on_frame_detached)
        session.on('Page.lifecycleEvent', self._on_lifecycle)
        session.on('Runtime.executionContextCreated', lambda p: self._on_context_created(session, p))
        session.on('Runtime.executionContextDestroyed', lambda p: self._on_context_destroyed(session, p))
        session.on('Runtime.executionContextsCleared', lambda p: self._on_contexts_cleared(session))
        session.on('Target.attachedToTarget', self._on_attached)
        session.on('Target.detachedFromTarget', self._on_detached)
        _, tree, *_ = await asyncio.gather(
            session.send('Page.enable'),
            session.send('Page.getFrameTree'),
            session.send('Page.setLifecycleEventsEnabled', {'enabled': True}),
            session.send('Runtime.enable'),
            session.send('Target.setAutoAttach',
                         {'autoAttach': True, 'waitForDebuggerOnStart': True, 'flatten': True}),
            *(session.send('Page.addScriptToEvaluateOnNewDocument', {'source': script})
              for script in self._context._init_scripts))
        self._add_frame_tree(session, tree['frameTree'], None)

    def _add_frame_tree(self, session, node, parent_id):
        frame_info = node['frame']
        frame = self._frame(session, frame_info['id'], frame_info.get('parentId') or parent_id)
        frame._url = frame_info.get('url', '') + frame_info.get('urlFragment', '')
        for child in node.get('childFrames', []):
            self._add_frame_tree(session, child, frame.id)

    def _frame(self, session, frame_id, parent_id):
        frame = self._frames.get(frame_id)
        if frame is None:
            frame = self._frames[frame_id] = Frame(self, frame_id)
        frame._session = session
        frame._detached = False
        if parent_id:
            frame._parent_id = parent_id
        elif session is self._session and self._main_frame is None:
            self._main_frame = frame
        return frame

    async def _add_init_script(self, script):
        for session in list(self._sessions.values()):
            try:
                await session.send('Page.addScriptToEvaluateOnNewDocument', {'source': script})
            except Error:
                pass

    async def _apply_viewport(self, viewport):
        width, height = viewport['width'], viewport['height']
        await self._session.send('Emulation.setDeviceMetricsOverride', {
            'width': width, 'height': height, 'deviceScaleFactor': self._context._device_scale_factor,
            'mobile': False, 'screenWidth': width, 'screenHeight': height})

    # Events

    def _notify(self):
        self._changed.set()
        self._changed = asyncio.Event()

    async def _wait_change(self, timeout):
        try:
            await asyncio.wait_for(self._changed.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    def _on_attached(self, params):
        info = params['targetInfo']
        session = Session(self._context._connection, params['sessionId'], info['targetId'])
        if info['type'] != 'iframe':
            _spawn(_release(session, params.get('waitingForDebugger', False)))
            return
        # An out-of-process iframe: its target id is its frame id.
        self._sessions[session.id] = session
        frame = self._frames.get(info['targetId'])
        if frame is not None:
            frame._session = session
        _spawn(self._initialize_iframe(session, params.get('waitingForDebugger', False)))

    async def _initialize_iframe(self, session, waiting):
        try:
            await self._setup_session(session)
        except Error as e:
            logger.debug(f'iframe setup failed: {e}')
        finally:
            await self._run(session, waiting)
            self._notify()

    def _on_detached(self, params):
        session = self._sessions.pop(params.get('sessionId'), None)
        if session is None:
            return
        session.dispose()
        for frame_id, (owner, _) in list(self._contexts.items()):
            if owner is session:
                del self._contexts[frame_id]
        for frame in self._frames.values():
            if frame._session is session:
                frame._detached = True
        self._notify()

    def _on_frame_attached(self, session, params):
        self._frame(session, params['frameId'], params.get('parentFrameId'))
        self._notify()

    def _on_frame_navigated(self, session, params):
        info = params['frame']
        frame = self._frame(session, info['id'], info.get('parentId'))
        frame._url = info.get('url', '') + info.get('urlFragment', '')
        frame._name = info.get('name', '')
        # The previous document's iframes are gone; Chromium does not always report them.
        for child in self._descendants(frame):
            if child._session is session:
                child._detached = True
        self._notify()

    def _on_frame_detached(self, params):
        if params.get('reason') == 'swap':
            return  # moving to (or from) its own process; the frame stays
        frame = self._frames.get(params['frameId'])
        if frame is not None:
            frame._detached = True
            for child in self._descendants(frame):
                child._detached = True
        self._notify()

    def _on_lifecycle(self, params):
        if params.get('name') == 'load' and self._main_frame and params.get('frameId') == self._main_frame.id:
            self._loaded.add(params.get('loaderId'))
            self._notify()
            for handler in list(self._load_handlers):
                try:
                    handler(self)
                except Exception as e:
                    logger.error('Page load handler failed', e)

    def _on_context_created(self, session, params):
        context = params['context']
        aux = context.get('auxData') or {}
        if aux.get('isDefault') and aux.get('frameId'):
            self._contexts[aux['frameId']] = (session, context['id'])
            self._notify()

    def _on_context_destroyed(self, session, params):
        for frame_id, (owner, context_id) in list(self._contexts.items()):
            if owner is session and context_id == params.get('executionContextId'):
                del self._contexts[frame_id]

    def _on_contexts_cleared(self, session):
        for frame_id, (owner, _) in list(self._contexts.items()):
            if owner is session:
                del self._contexts[frame_id]

    def _mark_closed(self):
        self._closed = True
        for frame in self._frames.values():
            frame._detached = True
        for session in self._sessions.values():
            session.dispose()
        if not self._ready.done():
            self._ready.set_result(None)
        self._notify()

    def _descendants(self, frame):
        children = [f for f in self._frames.values() if f._parent_id == frame.id and f is not frame]
        result = []
        for child in children:
            result.append(child)
            result.extend(self._descendants(child))
        return result

    async def _execution_context(self, frame, timeout=30):
        deadline = time.monotonic() + timeout
        while True:
            if frame._detached or self._closed:
                raise TargetClosedError('Frame was detached')
            entry = self._contexts.get(frame.id)
            if entry is not None:
                return entry
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Frame has no execution context')
            await self._wait_change(remaining)

    async def _session_offset(self, session):
        """Top-left of a session's local root frame in main-frame viewport coordinates."""
        if session is self._session:
            return 0.0, 0.0
        root = self._frames.get(session.target_id)
        parent = self._frames.get(root._parent_id) if root else None
        if parent is None:
            raise Error('Frame is not attached to the page')
        quads = await self._owner_box(root, parent._session, 'content')
        x, y = await self._session_offset(parent._session)
        return quads[0] + x, quads[1] + y

    async def _owner_box(self, frame, parent_session, quad):
        owner = await parent_session.send('DOM.getFrameOwner', {'frameId': frame.id})
        model = await parent_session.send('DOM.getBoxModel', {'backendNodeId': owner['backendNodeId']})
        points = model['model'][quad]
        xs, ys = points[0::2], points[1::2]
        return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)


class Frame:
    def __init__(self, page, frame_id):
        self._page = page
        self.id = frame_id
        self._session = None
        self._parent_id = None
        self._url = ''
        self._name = ''
        self._detached = False

    @property
    def url(self):
        return self._url

    @property
    def name(self):
        return self._name

    @property
    def page(self):
        return self._page

    @property
    def parent_frame(self):
        return self._page._frames.get(self._parent_id) if self._parent_id else None

    def is_detached(self):
        return self._detached

    async def evaluate(self, expression, arg=_NO_ARG):
        """Call a function expression with arg, or evaluate a script; returns the JSON value."""
        session, context_id = await self._page._execution_context(self)
        common = {'returnByValue': True, 'awaitPromise': True, 'userGesture': True}
        if FUNCTION_RE.match(expression):
            params = {'functionDeclaration': expression, 'executionContextId': context_id,
                      'arguments': [] if arg is _NO_ARG else [{'value': arg}], **common}
            result = await session.send('Runtime.callFunctionOn', params)
        else:
            result = await session.send('Runtime.evaluate',
                                        {'expression': expression, 'contextId': context_id, **common})
        details = result.get('exceptionDetails')
        if details:
            exception = details.get('exception') or {}
            raise Error(exception.get('description') or details.get('text') or 'Evaluation failed')
        return result['result'].get('value')

    async def frame_element(self):
        if self.parent_frame is None:
            raise Error('Main frame has no owner element')
        return FrameElement(self)


class FrameElement:
    """The <iframe> element of a frame: only its position is needed."""

    def __init__(self, frame):
        self._frame = frame

    async def bounding_box(self):
        """Border box of the iframe element in main-frame viewport coordinates, or None."""
        frame = self._frame
        parent = frame.parent_frame
        if parent is None or frame.is_detached():
            return None
        page = frame._page
        try:
            x, y, width, height = await page._owner_box(frame, parent._session, 'border')
            offset_x, offset_y = await page._session_offset(parent._session)
        except Error:
            return None
        return {'x': x + offset_x, 'y': y + offset_y, 'width': width, 'height': height}


def _us_layout():
    """Playwright's key names on a US keyboard: name -> (key, code, keyCode, text, location)."""
    keys = {}

    def add(name, key, code, key_code, text='', location=0):
        keys[name] = (key, code, key_code, text, location)

    for i in range(26):
        lower, upper = chr(ord('a') + i), chr(ord('A') + i)
        add(lower, lower, f'Key{upper}', 65 + i, lower)
        add(upper, upper, f'Key{upper}', 65 + i, upper)
        add(f'Key{upper}', lower, f'Key{upper}', 65 + i, lower)
    for i, shifted in enumerate(')!@#$%^&*('):
        add(str(i), str(i), f'Digit{i}', 48 + i, str(i))
        add(shifted, shifted, f'Digit{i}', 48 + i, shifted)
        add(f'Digit{i}', str(i), f'Digit{i}', 48 + i, str(i))
    for plain, shifted, code, key_code in [
            ('`', '~', 'Backquote', 192), ('-', '_', 'Minus', 189), ('=', '+', 'Equal', 187),
            ('[', '{', 'BracketLeft', 219), (']', '}', 'BracketRight', 221), ('\\', '|', 'Backslash', 220),
            (';', ':', 'Semicolon', 186), ("'", '"', 'Quote', 222), (',', '<', 'Comma', 188),
            ('.', '>', 'Period', 190), ('/', '?', 'Slash', 191)]:
        add(plain, plain, code, key_code, plain)
        add(shifted, shifted, code, key_code, shifted)
        add(code, plain, code, key_code, plain)
    add(' ', ' ', 'Space', 32, ' ')
    add('Space', ' ', 'Space', 32, ' ')
    add('Enter', 'Enter', 'Enter', 13, '\r')
    add('\n', 'Enter', 'Enter', 13, '\r')
    add('\r', 'Enter', 'Enter', 13, '\r')
    for name, key_code in [('Tab', 9), ('Escape', 27), ('Backspace', 8), ('Delete', 46), ('Insert', 45),
                           ('Home', 36), ('End', 35), ('PageUp', 33), ('PageDown', 34), ('ArrowLeft', 37),
                           ('ArrowUp', 38), ('ArrowRight', 39), ('ArrowDown', 40), ('CapsLock', 20),
                           ('NumLock', 144), ('ScrollLock', 145), ('PrintScreen', 44), ('Pause', 19),
                           ('ContextMenu', 93)]:
        add(name, name, name, key_code)
    for i in range(1, 25):
        add(f'F{i}', f'F{i}', f'F{i}', 111 + i)
    for name, key_code in [('Shift', 16), ('Control', 17), ('Alt', 18), ('Meta', 91)]:
        right_code = 92 if name == 'Meta' else key_code
        add(name, name, f'{name}Left', key_code, location=1)
        add(f'{name}Left', name, f'{name}Left', key_code, location=1)
        add(f'{name}Right', name, f'{name}Right', right_code, location=2)
    return keys


KEYS = _us_layout()
MODIFIER_BITS = {'Alt': 1, 'Control': 2, 'Meta': 4, 'Shift': 8}
MOUSE_BUTTON_BITS = {'left': 1, 'right': 2, 'middle': 4, 'back': 8, 'forward': 16}


class Keyboard:
    """Playwright's page.keyboard: key names such as 'a', 'Enter', 'ArrowLeft', 'ShiftLeft', 'Control+a'."""

    def __init__(self, page):
        self._page = page
        self._pressed = set()
        self._modifiers = set()

    def _modifier_mask(self):
        return sum(MODIFIER_BITS[m] for m in self._modifiers)

    @staticmethod
    def _describe(name):
        description = KEYS.get(name)
        if description is None:
            raise Error(f'Unknown key: "{name}"')
        return description

    async def down(self, key):
        key_name, code, key_code, text, location = self._describe(key)
        if key_name in MODIFIER_BITS:
            self._modifiers.add(key_name)
        if self._modifiers - {'Shift'}:
            text = ''  # Ctrl/Alt/Meta shortcuts type nothing
        auto_repeat = code in self._pressed
        self._pressed.add(code)
        await self._page._session.send('Input.dispatchKeyEvent', {
            'type': 'keyDown' if text else 'rawKeyDown', 'modifiers': self._modifier_mask(),
            'windowsVirtualKeyCode': key_code, 'code': code, 'key': key_name, 'text': text,
            'unmodifiedText': text, 'autoRepeat': auto_repeat, 'location': location, 'isKeypad': location == 3})

    async def up(self, key):
        key_name, code, key_code, _, location = self._describe(key)
        if key_name in MODIFIER_BITS:
            self._modifiers.discard(key_name)
        self._pressed.discard(code)
        await self._page._session.send('Input.dispatchKeyEvent', {
            'type': 'keyUp', 'modifiers': self._modifier_mask(), 'key': key_name,
            'windowsVirtualKeyCode': key_code, 'code': code, 'location': location})

    async def press(self, key, delay=0):
        """Press and release a key or a combination such as 'Control+Shift+t'; delay in ms."""
        names = [key] if key == '+' or '+' not in key else key.split('+')
        for name in names:
            await self.down(name)
        if delay:
            await asyncio.sleep(delay / 1000)
        for name in reversed(names):
            await self.up(name)

    async def type(self, text, delay=0):
        for char in text:
            if char in KEYS:
                await self.press(char, delay)
            else:
                await self._page._session.send('Input.insertText', {'text': char})
            if delay:
                await asyncio.sleep(delay / 1000)

    async def insert_text(self, text):
        await self._page._session.send('Input.insertText', {'text': text})


class Mouse:
    """Playwright's page.mouse; coordinates are CSS pixels of the page viewport."""

    def __init__(self, page, keyboard):
        self._page = page
        self._keyboard = keyboard
        self._x = 0.0
        self._y = 0.0
        self._buttons = set()

    def _button_mask(self):
        return sum(MOUSE_BUTTON_BITS[b] for b in self._buttons)

    async def _dispatch(self, kind, button='none', click_count=0, **extra):
        await self._page._session.send('Input.dispatchMouseEvent', {
            'type': kind, 'x': self._x, 'y': self._y, 'button': button, 'buttons': self._button_mask(),
            'clickCount': click_count, 'modifiers': self._keyboard._modifier_mask(), **extra})

    async def move(self, x, y, steps=1):
        from_x, from_y = self._x, self._y
        steps = max(1, int(steps))
        pressed = next(iter(self._buttons), 'none')
        for i in range(1, steps + 1):
            self._x = from_x + (x - from_x) * i / steps
            self._y = from_y + (y - from_y) * i / steps
            await self._dispatch('mouseMoved', pressed)

    async def down(self, button='left', click_count=1):
        self._buttons.add(button)
        await self._dispatch('mousePressed', button, click_count)

    async def up(self, button='left', click_count=1):
        self._buttons.discard(button)
        await self._dispatch('mouseReleased', button, click_count)

    async def click(self, x, y, button='left', click_count=1, delay=0):
        await self.move(x, y)
        for count in range(1, click_count + 1):
            await self.down(button, count)
            if delay:
                await asyncio.sleep(delay / 1000)
            await self.up(button, count)

    async def dblclick(self, x, y, button='left', delay=0):
        await self.click(x, y, button, 2, delay)

    async def wheel(self, delta_x, delta_y):
        await self._dispatch('mouseWheel', deltaX=delta_x, deltaY=delta_y)
