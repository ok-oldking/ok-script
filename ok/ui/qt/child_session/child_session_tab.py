"""The Child Session page: run the game in a nested Windows session so automation
never moves the user's own mouse or keyboard.

The child session lives and dies with ok-script: Start signs it in (or reuses one),
Stop signs it out, and quitting ok-script signs it out too (``DeviceManager.close``).
Shown only when the app config has a ``child_session`` section.
"""

import ctypes
import threading
import time
from ctypes import wintypes

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QRect, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLineEdit, QVBoxLayout, QWidget

from ok.child_session import AGENT_TIMEOUT_SECONDS
from ok.util.os_support import IS_WINDOWS, WINDOWS, require_os
if IS_WINDOWS:
    from ok.child_session import credentials, host, launcher, win_api
from ok.core.events import communicate
from ok.ui.qt.child_session.rdp_view import RdpView
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import SettingGroup, SettingRow
from ok.ui.qt.kit.dialogs import Dialog, confirm
from ok.ui.qt.kit.feedback import Pill, show_toast
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.switch import Switch
from ok.ui.qt.kit.theme import theme
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

REFRESH_MS = 2000
AUDIO_CHECK_MS = 700
# After the Remote Desktop service crashes: how long to wait for it to come back, how
# often to check, and when to start it ourselves if Windows has not.
RECONNECT_TIMEOUT_S = 90
RECONNECT_POLL_MS = 2000
START_SERVICE_AFTER_S = 15
AGENT_TIMEOUT_MS = AGENT_TIMEOUT_SECONDS * 1000
STATE_NOT_STARTED = 'Not started'


def _tr(text: str) -> str:
    return QCoreApplication.translate("ChildSessionTab", text)


def _mute_in_background() -> bool:
    """The 'Mute Game while in Background' basic option."""
    try:
        from ok import og
        return bool(og.global_config.get_config('Basic Options').get('Mute Game while in Background'))
    except Exception:
        return False


def _ensure_own_audio_muted(muted: bool) -> None:
    """Make this process's audio sessions match ``muted``.

    The RDP control plays the child session's sound inside ok-script, so muting this
    process mutes it. Windows can recreate the session and restores the mute it last
    saw for this executable, so the actual state is checked each time instead of
    remembering what was set."""
    import os
    try:
        from pycaw.api.audioclient import ISimpleAudioVolume
        from pycaw.utils import AudioUtilities
        pid = os.getpid()
        for session in AudioUtilities.GetAllSessions():
            if session.Process and session.Process.pid == pid:
                volume = session._ctl.QueryInterface(ISimpleAudioVolume)
                if bool(volume.GetMute()) != bool(muted):
                    volume.SetMute(bool(muted), None)
    except Exception as e:
        logger.warning(f'child session audio mute failed: {e}')


class AspectView(QWidget):
    """Keeps the session view at the session's aspect ratio, centred in the space it gets."""

    def __init__(self, view: QWidget, width: int, height: int, parent=None):
        super().__init__(parent)
        self.view = view
        self.ratio = width / height if height else 16 / 9
        view.setParent(self)
        self.setMinimumSize(320, 180)

    def refit(self):
        """Fit the view after it was moved into (or out of) this container."""
        width, height = self.width(), self.height()
        if width <= 0 or height <= 0:
            return
        if width / max(height, 1) > self.ratio:
            fit_width, fit_height = round(height * self.ratio), height
        else:
            fit_width, fit_height = width, round(width / self.ratio)
        self.view.setGeometry(QRect((width - fit_width) // 2, (height - fit_height) // 2, fit_width, fit_height))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.refit()


class EscHook:
    """Calls ``callback`` when Esc is pressed while the window from ``hwnd_getter`` is in front.

    Inside the fullscreen view the Remote Desktop control holds the keyboard focus, so Qt
    never sees the key; a low-level keyboard hook does. It is only installed while the
    fullscreen window is open in view-only mode, where Esc cannot reach the game, and
    passes every other key through untouched. With input enabled Esc must reach the game
    (it opens the in-game menu), so the viewer is left with its button then.
    """

    WH_KEYBOARD_LL = 13
    WM_KEYDOWN, WM_SYSKEYDOWN = 0x0100, 0x0104
    VK_ESCAPE = 0x1B

    class _KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [('vkCode', wintypes.DWORD), ('scanCode', wintypes.DWORD), ('flags', wintypes.DWORD),
                    ('time', wintypes.DWORD), ('dwExtraInfo', ctypes.c_size_t)]

    def __init__(self, hwnd_getter, callback):
        self._hwnd_getter = hwnd_getter
        self._callback = callback
        self._proc = None
        self._handle = None
        self._user32 = None

    def install(self) -> bool:
        # A private WinDLL instance: argtypes/restype live on the library object, so
        # setting them on the shared ctypes.windll.user32 would change other callers.
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_void_p]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetForegroundWindow.argtypes = []
        proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_void_p)
        self._proc = proc_type(self._on_key)
        self._user32 = user32
        self._handle = user32.SetWindowsHookExW(self.WH_KEYBOARD_LL, self._proc, None, 0)
        if not self._handle:
            self._proc = None
            self._user32 = None
            return False
        return True

    def _on_key(self, code, wparam, lparam):
        user32 = self._user32
        if user32 is None:
            return 0
        try:
            if code >= 0 and wparam in (self.WM_KEYDOWN, self.WM_SYSKEYDOWN) and lparam:
                info = ctypes.cast(lparam, ctypes.POINTER(self._KBDLLHOOKSTRUCT)).contents
                hwnd = self._hwnd_getter() if self._hwnd_getter else None
                if info.vkCode == self.VK_ESCAPE and hwnd and int(hwnd) == int(user32.GetForegroundWindow()):
                    # Leave the hook first; the exit itself runs when the event loop is back.
                    QTimer.singleShot(0, self._callback)
                    return 1
        except Exception as e:
            logger.warning(f'fullscreen Esc hook failed: {e}')
        return user32.CallNextHookEx(self._handle, code, wparam, lparam)

    def uninstall(self):
        if self._handle and self._user32 is not None:
            self._user32.UnhookWindowsHookEx(ctypes.c_void_p(self._handle))
        self._handle = None
        self._proc = None
        self._user32 = None


class FullscreenView(QWidget):
    """Top-level window that shows the session view fullscreen, with a bar to leave it."""

    def __init__(self, view, width: int, height: int, on_exit, escape_enabled: bool = False, parent=None):
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setObjectName('child_session_fullscreen')
        self.setWindowTitle(_tr('Child Session'))
        self._on_exit = on_exit
        self._escape_enabled = bool(escape_enabled)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        bar = QWidget(self)
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(12, 8, 12, 8)
        bar_layout.setSpacing(8)
        self.exit_button = Button(_tr('Exit Fullscreen'), 'window-restore', 'secondary', size='small',
                                  hint='Esc' if self._escape_enabled else None, parent=bar)
        self.exit_button.clicked.connect(self._request_exit)
        bar_layout.addWidget(self.exit_button)
        bar_layout.addStretch(1)
        layout.addWidget(bar)

        self.aspect = AspectView(view, width, height, parent=self)
        self.aspect.setStyleSheet('background: #000000;')
        layout.addWidget(self.aspect, 1)
        theme.install(self)

    def set_escape_enabled(self, enabled: bool):
        """Esc leaves the viewer only in view-only mode; with input enabled it goes to the game."""
        self._escape_enabled = bool(enabled)
        self.exit_button.set_hint('Esc' if self._escape_enabled else None)

    def _request_exit(self):
        on_exit, self._on_exit = self._on_exit, None
        if on_exit is not None:
            on_exit()

    def keyPressEvent(self, event):
        if self._escape_enabled and event.key() == Qt.Key.Key_Escape:
            self._request_exit()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        # Closing the window (Alt+F4, taskbar) returns to the normal view instead.
        if self._on_exit is not None:
            event.ignore()
            QTimer.singleShot(0, self._request_exit)
            return
        super().closeEvent(event)


class ChildSessionTab(QWidget):
    status_ready = Signal(dict)
    agent_launch_failed = Signal(str)
    _launch_failure_ready = Signal(int, str)

    def __init__(self, config, device_manager, parent=None):
        require_os('Windows child session tab', WINDOWS)
        super().__init__(parent)
        self.setObjectName('child_session_page')
        self.setProperty('skip_transition', True)
        self.app_config = config
        self.device_manager = device_manager
        self.child_config = config.get('child_session') or {}
        self.windows_config = config.get('windows') or {}
        self.resolution = self.child_config.get('resolution', host.DEFAULT_RESOLUTION)
        self.project = host.project_dir()
        self.settings = host.settings()
        self._used_saved_password = False
        self._tried_passwordless = False
        self._logged_in = False
        self._starting = False
        self._asking_password = False
        self._error_toast = None
        self._agent_launch_error = None
        self._refreshing = False
        self._agent_ready = False
        self._auto_start_checked = False
        self._disposed = False
        self._status = {}
        self._startup_guard = None
        self._autostart_pending = False
        self._agent_responded = False
        self._launch_generation = 0
        self._launcher_generation = None
        self.agent_timeout = QTimer(self)
        self.agent_timeout.setSingleShot(True)
        self.agent_timeout.timeout.connect(self._on_agent_timeout)
        self._stopping = False
        self._termservice_pid = None
        self._reconnect_deadline = None
        self._reconnect_started = 0.0
        self._reconnect_started_service = False
        self._fs_window = None
        self._esc_hook = None

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 16)
        root.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(10)
        header.addWidget(Label(_tr('Child Session'), 'display', self))
        self.state_pill = Pill(_tr(STATE_NOT_STARTED), 'neutral', self)
        header.addWidget(self.state_pill)
        header.addStretch(1)
        self.start_button = Button(_tr('Start'), 'play', 'primary', parent=self)
        self.start_button.clicked.connect(self.toggle_session)
        header.addWidget(self.start_button)
        root.addLayout(header)

        root.addWidget(Label(_tr('Runs the game in a separate Windows session, so tasks never use your mouse and '
                                 'keyboard. Select the ChildSession capture to use it. The session stops when '
                                 'ok-script exits.'), 'secondary', self, word_wrap=True))
        self.info_label = Label('', 'body', self, word_wrap=True)
        root.addWidget(self.info_label)

        self.view = RdpView()
        self.view.set_view_only(False)
        self.view.connected.connect(self._on_connected)
        self.view.login_complete.connect(self._on_login_complete)
        self.view.disconnected.connect(self._on_disconnected)
        self.view.logon_error.connect(self._on_logon_error)
        self.aspect_view = AspectView(self.view, *self.resolution, parent=self)
        root.addWidget(self.aspect_view, 1)

        bar = QHBoxLayout()
        self.settings_button = Button(_tr('Settings'), 'gear', 'subtle', size='small', parent=self)
        self.settings_button.clicked.connect(self._toggle_settings)
        bar.addWidget(self.settings_button)
        self.fullscreen_button = Button(_tr('Fullscreen'), 'window-maximize', 'subtle', size='small', parent=self)
        self.fullscreen_button.clicked.connect(self.enter_fullscreen)
        self.fullscreen_button.setEnabled(False)
        bar.addWidget(self.fullscreen_button)
        bar.addStretch(1)
        bar.addWidget(Label(_tr('View only'), 'secondary', self))
        self.view_only_switch = Switch(bool(self.settings.get('view_only', True)), self)
        self.view_only_switch.toggled.connect(self._set_view_only)
        bar.addWidget(self.view_only_switch)
        root.addLayout(bar)

        self.settings_group = SettingGroup()
        self.enable_button = Button(_tr('Enable'), parent=self)
        self.enable_button.clicked.connect(self.enable_child_sessions)
        self.windows_row = self.settings_group.add_row(
            SettingRow(_tr('Child sessions in Windows'), '-', self.enable_button))
        self.forget_button = Button(_tr('Forget'), 'trash', 'subtle', parent=self)
        self.forget_button.clicked.connect(self.forget_password)
        self.password_row = self.settings_group.add_row(SettingRow(_tr('Saved password'), '-', self.forget_button))
        self.auto_start_switch = Switch(bool(self.settings.get('auto_connect', True)), self)
        self.auto_start_switch.toggled.connect(lambda on: self._set_setting('auto_connect', on))
        self.settings_group.add_row(SettingRow(
            _tr('Start with ok-script'),
            _tr('When the ChildSession capture is selected, start the child session with ok-script.'),
            self.auto_start_switch))
        self.elevate_switch = Switch(bool(self.settings.get('elevate', True)), self)
        self.elevate_switch.toggled.connect(lambda on: self._set_setting('elevate', on))
        self.settings_group.add_row(SettingRow(
            _tr('Run the agent as admin'),
            _tr('Needed when the game runs as admin; starts elevated without a UAC prompt in the child session.'),
            self.elevate_switch))
        self.close_apps_edit = QLineEdit(', '.join(self.settings.get('close_apps') or []), self)
        self.close_apps_edit.editingFinished.connect(self._save_close_apps)
        self.settings_group.add_row(SettingRow(
            _tr('Close in the child session'),
            _tr('Startup apps to close in the child session only, comma separated.'),
            self.close_apps_edit, control_width=280))
        self.settings_group.setVisible(bool(self.settings.get('settings_open', False)))
        root.addWidget(self.settings_group)

        theme.install(self)
        self.status_ready.connect(self._apply_status)
        self._launch_failure_ready.connect(self._on_agent_launch_failed)
        communicate.child_session_connect.connect(self._on_start_requested)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(REFRESH_MS)
        # Sound from the child session plays only while this page is in front and the
        # window is shown; otherwise ok-script's own audio session is muted.
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._release_audio)
        self.reconnect_timer = QTimer(self)
        self.reconnect_timer.setSingleShot(True)
        self.reconnect_timer.timeout.connect(self._poll_reconnect)
        self.audio_timer = QTimer(self)
        self.audio_timer.timeout.connect(self._update_audio)
        self.audio_timer.start(AUDIO_CHECK_MS)
        try:
            host.sync_agent_config(self.windows_config)
        except Exception as e:
            logger.error('could not write the child session agent config', e)
        self.refresh()

    # --- settings -------------------------------------------------------------

    def _set_setting(self, key, value):
        self.settings[key] = value
        host.sync_agent_config(self.windows_config)

    def _save_close_apps(self):
        names = [name.strip() for name in self.close_apps_edit.text().split(',') if name.strip()]
        self._set_setting('close_apps', names)

    def _toggle_settings(self):
        visible = not self.settings_group.isVisible()
        self.settings_group.setVisible(visible)
        self.settings['settings_open'] = visible

    def _set_view_only(self, on):
        self.settings['view_only'] = on
        self._apply_view_only()

    def _apply_view_only(self):
        """View only blocks the host mouse and keyboard, but only once the agent runs:
        until then the user may need to click the agent's UAC prompt in the session."""
        self.view.set_view_only(self.view_only_switch.isChecked() and self._agent_ready)
        self._sync_fullscreen_esc()

    # --- fullscreen viewer ----------------------------------------------------

    def _fullscreen_esc_enabled(self):
        """Esc may leave the viewer only in view-only mode; with input enabled Esc belongs to the game."""
        return self.view_only_switch.isChecked() and self._agent_ready

    def _sync_fullscreen_esc(self):
        """Install the Esc hook only while fullscreen in view-only mode; unhook as soon as input is enabled."""
        fs = self._fs_window
        if fs is None:
            return
        enabled = self._fullscreen_esc_enabled()
        fs.set_escape_enabled(enabled)
        if enabled and self._esc_hook is None:
            hook = EscHook(fs.winId, self.exit_fullscreen)
            self._esc_hook = hook if hook.install() else None
        elif not enabled and self._esc_hook is not None:
            self._esc_hook.uninstall()
            self._esc_hook = None

    def enter_fullscreen(self):
        """Show the session view in its own fullscreen window; Esc (view only) or its button returns."""
        if self._fs_window is not None or not self.view.is_connected:
            return
        window = self.window()
        if window is None or window is self:
            return
        try:
            fs = FullscreenView(self.view, *self.resolution, on_exit=self.exit_fullscreen,
                                escape_enabled=self._fullscreen_esc_enabled())
            self._fs_window = fs
            screen = window.screen() or QApplication.primaryScreen()
            if screen is not None:
                fs.setGeometry(screen.geometry())
            self._sync_fullscreen_esc()
            fs.showFullScreen()
            fs.raise_()
            fs.activateWindow()
            logger.info('child session fullscreen opened')
        except Exception as e:
            logger.error('could not open the fullscreen viewer', e)
            if self._fs_window is not None:
                self.exit_fullscreen()
            elif self.view.window() is not window:
                # Failed half-way through moving the view: put it back on the page.
                self.view.setParent(self.aspect_view)
                self.view.show()
                self.aspect_view.refit()

    def exit_fullscreen(self):
        """Return the session view to the page and close the fullscreen window."""
        fs = self._fs_window
        if fs is None:
            return
        self._fs_window = None
        hook, self._esc_hook = self._esc_hook, None
        if hook is not None:
            hook.uninstall()
        self.view.setParent(self.aspect_view)
        self.view.show()
        self.aspect_view.refit()
        fs._on_exit = None  # close for real, do not bounce back into _request_exit
        fs.close()
        fs.deleteLater()
        logger.info('child session fullscreen closed')

    def hideEvent(self, event):
        super().hideEvent(event)
        # Page switched away (or the main window was hidden): never leave the
        # fullscreen window floating on its own.
        if self._fs_window is not None:
            self.exit_fullscreen()

    # --- audio ----------------------------------------------------------------

    def _audible(self) -> bool:
        """This page is the current page and the window is shown (not minimized or hidden)."""
        # While the fullscreen viewer is open it is the window the user watches.
        window = self._fs_window if self._fs_window is not None else self.window()
        shown = (self.view.is_connected and self.isVisible() and window is not None
                 and window.isVisible() and not window.isMinimized())
        if shown and _mute_in_background() and not window.isActiveWindow():
            # The game runs in another session, so the window capture's own
            # background mute cannot reach it; apply the setting here.
            return False
        return shown

    def _update_audio(self):
        # Without a connected session nothing of the child session plays: stay unmuted.
        _ensure_own_audio_muted(self.view.is_connected and not self._audible())

    def _release_audio(self):
        """Leave ok-script unmuted; Windows would otherwise remember the mute for this
        executable at its next start, and for other apps run by the same python.exe."""
        _ensure_own_audio_muted(False)

    # --- status ---------------------------------------------------------------

    def _maybe_auto_start(self):
        """Once per run of ok-script: start when the ChildSession capture is selected."""
        if self._disposed or self._auto_start_checked or self.view.is_connected or self._starting:
            return
        window = self.window()
        if window is None or window is self:
            return  # wait until mounted in MainWindow so AtlAxWin parents to the top-level window
        if self.device_manager.get_preferred_device() is None:
            return  # devices not refreshed yet; try on the next tick
        self._auto_start_checked = True
        try:
            selected = self.device_manager.uses_child_session()
        except Exception:
            selected = False
        if selected and self.settings.get('auto_connect', True) and win_api.is_enabled():
            logger.info('child session auto start')
            self.start_session()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ParentChange and not self._auto_start_checked and not self._disposed:
            QTimer.singleShot(0, self, self._maybe_auto_start)

    def refresh(self):
        self._maybe_auto_start()
        if self._refreshing:
            return
        self._refreshing = True
        threading.Thread(target=self._collect_status, args=(self._launch_generation,),
                         daemon=True, name='ChildSessionStatus').start()

    def _collect_status(self, generation: int):
        status = {'generation': generation}
        try:
            status['enabled'] = win_api.is_enabled()
            session = win_api.child_session_id()
            status['session'] = session
            status['state'] = win_api.session_state(session) if session is not None else None
            saved = credentials.load()
            status['saved_user'] = saved[0] if saved else None
            status['agent'] = self.device_manager.child_session_client().try_call('window_info')
        except Exception as e:
            logger.error('child session status failed', e)
        finally:
            self.status_ready.emit(status)

    def _apply_status(self, status):
        self._refreshing = False
        if not self._agent_launch_is_current(status.get('generation', self._launch_generation)):
            return
        self._status = status
        info = status.get('agent')
        session = status.get('session')
        self._agent_ready = bool(info) and (info.get('elevated') or not self.settings.get('elevate', True))
        self._apply_view_only()

        running = self.view.is_connected or self._starting
        self.fullscreen_button.setEnabled(self.view.is_connected)
        self.start_button.setText(_tr('Stop') if running else _tr('Start'))
        self.start_button.set_icon('stop' if running else 'play')
        self.start_button.set_variant('danger' if running else 'primary')
        if self._starting and not self.view.is_connected:
            self.state_pill.setText(_tr('Starting'))
            self.state_pill.set_tone('accent')
        elif self.view.is_connected and info:
            self._on_agent_response()
            self.state_pill.setText(_tr('Running'))
            self.state_pill.set_tone('success')
        elif self.view.is_connected and self._agent_launch_error is None:
            self.state_pill.setText(_tr('Starting'))
            self.state_pill.set_tone('accent')
        else:
            self.state_pill.setText(_tr(STATE_NOT_STARTED))
            self.state_pill.set_tone('neutral')

        parts = []
        if session is not None:
            parts.append(_tr('Session {id}').format(id=session))
        if info:
            parts.append(_tr('agent: {admin}').format(
                admin=_tr('admin') if info.get('elevated') else _tr('not admin')))
            if info.get('exists'):
                parts.append(_tr('game: {title} {width}x{height}').format(
                    title=(info.get('title') or '').strip(), width=info.get('width'), height=info.get('height')))
            else:
                parts.append(_tr('game: not started'))
        elif session is not None and self._agent_launch_error is None:
            parts.append(_tr('agent: starting...'))
        if not status.get('enabled', True):
            parts.append(_tr('Child sessions are off in Windows. Enable them in Settings.'))
        self.info_label.setText(' · '.join(parts) or _tr('Press Start to sign in the child session.'))

        enabled = status.get('enabled')
        self.windows_row.description_label.setText(_tr('Enabled') if enabled else _tr('Off. Needs admin once.'))
        self.enable_button.setVisible(not enabled)
        saved_user = status.get('saved_user')
        self.password_row.description_label.setText(
            _tr('Saved for {user}').format(user=saved_user) if saved_user else _tr('Not saved (automatic sign-in)'))
        self.forget_button.setEnabled(bool(saved_user))

    # --- actions --------------------------------------------------------------

    def enable_child_sessions(self):
        if not win_api.is_elevated():
            show_toast(self, _tr('Enabling child sessions needs admin. Restart this app as admin and try again.'),
                       tone='warning')
            return
        if win_api.enable(True):
            show_toast(self, _tr('Child sessions enabled.'), tone='success')
        else:
            show_toast(self, _tr('Windows refused to enable child sessions.'), tone='danger')
        self.refresh()

    def _clear_error_toast(self):
        toast = self._error_toast
        self._error_toast = None
        if toast is not None and shiboken6.isValid(toast):
            try:
                toast.close()
            except RuntimeError:
                pass

    def forget_password(self):
        credentials.forget()
        self._clear_error_toast()
        self.refresh()

    def _ask_password(self):
        """Ask for the password once; the user name is detected. Returns (user, password) or None."""
        user_name = win_api.sign_in_name()
        dialog = Dialog(self, _tr('Child session sign-in'),
                        _tr('Enter your Windows account password (not the PIN). For a Microsoft account, '
                            'this is the Microsoft account password. It is saved in Windows Credential Manager.'),
                        ok_text=_tr('Sign in'))
        user = QLineEdit(user_name, dialog.panel)
        user.setReadOnly(True)
        password = QLineEdit(dialog.panel)
        password.setEchoMode(QLineEdit.EchoMode.Password)
        password.setPlaceholderText(_tr('Password'))
        dialog.body.addWidget(user)
        dialog.body.addWidget(password)
        QTimer.singleShot(0, password.setFocus)
        try:
            if not dialog.exec():
                return None
            if not password.text() and win_api.blank_password_remote_logon_blocked():
                self._show_blank_password_blocked()
                return None
            credentials.save(user_name, password.text())
            return user_name, password.text()
        finally:
            dialog.deleteLater()

    def _show_blank_password_blocked(self):
        self._clear_error_toast()
        self._error_toast = show_toast(
            self, _tr('This Windows account has no password, and Windows lets accounts without a password '
                      'sign in only at the computer itself, not to a child session. Set a password for '
                      'your Windows account, then start again.'),
            tone='danger', duration=0)

    def _on_agent_response(self):
        self.agent_timeout.stop()
        self._agent_responded = True
        self._remove_pending_autostart()
        if self._agent_launch_error is not None:
            self._clear_error_toast()
            self._agent_launch_error = None

    def _on_agent_timeout(self):
        self._release_startup_guard()
        if self._starting and not self.view.is_connected:
            self._starting = False
            self._stopping = True
            self.view.disconnect_session()
        if self._agent_launch_error is None:
            self._on_agent_launch_failed(self._launch_generation, 'timed out waiting for the agent')

    def _prepare_autostart(self):
        # The shortcut is only needed from sign-in until the agent responds.
        try:
            host.install_autostart(self.project)
            self._autostart_pending = True
        except Exception as e:
            logger.warning(f'could not install child-session agent autostart fallback: {e}')

    def _remove_pending_autostart(self):
        if not self._autostart_pending:
            return
        try:
            if host.remove_autostart(self.project):
                self._autostart_pending = False
            else:
                logger.warning('could not remove child-session autostart shortcut')
        except Exception as e:
            logger.warning(f'could not remove child-session autostart shortcut: {e}')

    def _release_startup_guard(self):
        self.agent_timeout.stop()
        self._remove_pending_autostart()
        guard = self._startup_guard
        self._startup_guard = None
        if guard is not None:
            guard.restore()

    def _start_agent_launcher(self):
        generation = self._launch_generation
        if self._disposed or self._launcher_generation == generation or self._agent_responded:
            return
        # Connected and LoginComplete can arrive on either side of worker completion.
        self._launcher_generation = generation
        self.agent_timeout.start(AGENT_TIMEOUT_MS)
        elevate = bool(self.settings.get('elevate', True))
        threading.Thread(
            target=self._launch_agent_worker,
            args=(generation, elevate),
            daemon=True,
            name='ChildSessionAgentLaunch',
        ).start()

    def _agent_launch_is_current(self, generation: int) -> bool:
        return not self._disposed and generation == self._launch_generation

    def _wait_for_child_session_id(self, generation: int):
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if not self._agent_launch_is_current(generation):
                return None
            session_id = win_api.child_session_id()
            if session_id is not None:
                return session_id
            time.sleep(0.4)
        return None

    def _report_agent_launch_failure(self, generation: int, message: str):
        if self._agent_launch_is_current(generation):
            self._launch_failure_ready.emit(generation, message)

    def _launch_agent_worker(self, generation: int, elevate: bool):
        try:
            session_id = self._wait_for_child_session_id(generation)
            if session_id is None:
                if self._agent_launch_is_current(generation):
                    logger.warning('timed out waiting for child session id before launching agent')
                    self._report_agent_launch_failure(generation, 'timed out waiting for the child session')
                return
            if self.device_manager.child_session_client().try_call('ping') is not None:
                logger.info(f'child session {session_id} agent already running')
                return
            if not self._agent_launch_is_current(generation) or self._agent_responded:
                return
            ok, msg = launcher.launch_agent_in_session(session_id, self.project, elevate=elevate)
            if ok:
                logger.info(f'child session agent launch: {msg}')
            else:
                logger.warning(f'child session agent launch failed: {msg}')
                self._report_agent_launch_failure(generation, msg)
        except Exception as e:
            logger.error('child session agent launch worker failed', e)
            self._report_agent_launch_failure(generation, str(e))

    def _on_agent_launch_failed(self, generation: int, message: str):
        if not self._agent_launch_is_current(generation) or self._agent_responded or self._agent_launch_error is not None:
            return
        self._agent_launch_error = message
        self.agent_launch_failed.emit(message)
        self.refresh()
        self._clear_error_toast()
        self._error_toast = show_toast(
            self,
            _tr('Could not start the child-session agent: {error}').format(error=message),
            tone='warning',
            duration=8000,
        )

    def start_session(self, ask_password: bool = False):
        """Sign in the child session (or reuse one), launch the agent directly, and show it."""
        if self._disposed or self.view.is_connected or self._starting or self._asking_password:
            return
        window = self.window()
        if window is None or window is self:
            # The RDP control parents to the top-level window; creating it now would
            # make this tab a native top-level window of its own.
            logger.warning('child session start ignored: the page is not in a window yet')
            return
        if not win_api.is_enabled():
            show_toast(self, _tr('Child sessions are off in Windows. Enable them in Settings.'), tone='warning')
            self.settings_group.setVisible(True)
            return
        self._clear_error_toast()
        self._agent_launch_error = None
        self._agent_responded = False
        host.sync_agent_config(self.windows_config)
        self._cancel_reconnect()
        saved = credentials.load_for_connect()
        if saved is not None and not saved[1] and win_api.blank_password_remote_logon_blocked():
            # A blank password saved while Windows allowed it no longer works: drop it.
            credentials.forget()
            self._show_blank_password_blocked()
            self.refresh()
            return
        if saved is None and ask_password:
            self._asking_password = True
            try:
                saved = self._ask_password()
            finally:
                self._asking_password = False
            if saved is None or self._disposed:
                return
        self._stopping = False
        self._used_saved_password = saved is not None
        self._tried_passwordless = saved is None
        self._logged_in = False
        self._starting = True
        self._launch_generation += 1
        self._release_startup_guard()
        self._startup_guard = host.StartupAppsLogonGuard()
        self.device_manager.mark_child_session_started()
        logger.info(f'child session start requested (saved_credentials={saved is not None})')
        try:
            user_name, password = saved if saved is not None else (None, None)
            self._prepare_autostart()
            self.agent_timeout.start(AGENT_TIMEOUT_MS)
            self.view.connect_session(*self.resolution, user_name, password)
        except Exception as e:
            self._starting = False
            self._launch_generation += 1
            self._stopping = True
            self._release_startup_guard()
            logger.error('child session start failed', e)
            show_toast(self, _tr('Could not start the session view: {error}').format(error=e), tone='danger')
        self.refresh()

    def stop_session(self):
        """Sign out the child session; this closes the game running in it."""
        info = self._status.get('agent') or {}
        if info.get('exists') and not confirm(
                self, _tr('Stop the child session?'),
                _tr('Closes the game in the child session. It also stops when ok-script exits.'),
                ok_text=_tr('Stop'), danger=True):
            return
        self._starting = False
        self._stopping = True
        self.exit_fullscreen()
        self._cancel_reconnect()
        self._launch_generation += 1
        self._release_startup_guard()
        self.view.disconnect_session()
        if not host.sign_out_child_session(self.device_manager.child_session_client()) \
                and win_api.child_session_id() is not None:
            show_toast(self, _tr('Windows refused to sign out the child session.'), tone='danger')
        logger.info('child session stopped')
        self._release_audio()
        self.refresh()

    def toggle_session(self):
        if self.view.is_connected or self._starting:
            self.stop_session()
        else:
            self.start_session()

    def _on_start_requested(self):
        """Recover a failed ping without signing out a connected desktop."""
        if self._disposed:
            return
        if not self.view.is_connected:
            self.start_session()
            return
        if self._stopping or (self.agent_timeout.isActive() and self._agent_launch_error is None):
            return
        # Ignore late status and failure signals from the previous attempt. The
        # launcher checks for a live agent again before creating a new process.
        self._launch_generation += 1
        self._agent_responded = False
        self._agent_launch_error = None
        self._clear_error_toast()
        self._start_agent_launcher()

    # --- viewer events --------------------------------------------------------

    def _on_connected(self):
        if self._disposed or self._stopping:
            self.view.disconnect_session()
            return
        self._start_agent_launcher()
        self.refresh()

    def _on_login_complete(self):
        if self._disposed or self._stopping or not self.view.is_connected:
            return
        self._starting = False
        self._logged_in = True
        # Remembered to tell a Remote Desktop service crash from other disconnects.
        self._termservice_pid = win_api.termservice_pid()
        self._start_agent_launcher()
        self.refresh()

    def _on_logon_error(self, code):
        logger.warning(f'child session logon error {code}')

    def _on_disconnected(self, reason):
        self.exit_fullscreen()
        was_logged_in = self._logged_in and not self._stopping
        self._launch_generation += 1
        self._agent_responded = False
        self._agent_launch_error = None
        self._release_startup_guard()
        if self._starting and not self._logged_in:
            if self._used_saved_password:
                # Do not retry a saved password that failed: repeated failures can lock the account.
                self._clear_error_toast()
                self._error_toast = show_toast(
                    self, _tr('Sign-in failed (code {code}). If your password changed, forget the saved '
                              'password and connect again.').format(code=reason),
                    tone='danger', duration=0,
                    action=(_tr('Forget password'), self.forget_password))
            elif self._tried_passwordless:
                self._clear_error_toast()
                self._error_toast = show_toast(
                    self, _tr('Automatic sign-in failed (code {code}). Enter your Windows account password '
                              'to sign in.').format(code=reason),
                    tone='warning', duration=0,
                    action=(_tr('Enter password'), lambda: self.start_session(ask_password=True)))
        self._starting = False
        self._logged_in = False
        self._tried_passwordless = False
        self._release_audio()
        pid_at_connect, self._termservice_pid = self._termservice_pid, None
        if was_logged_in and not self._disposed and win_api.is_termservice_restart(
                pid_at_connect, win_api.termservice_pid()):
            self._begin_reconnect()
        self.refresh()

    # --- Remote Desktop service crash -----------------------------------------

    def _begin_reconnect(self):
        """The Remote Desktop service crashed and dropped the view, but the child session,
        the agent and the game keep running: wait for the service and connect the view again."""
        logger.warning('the Remote Desktop service stopped; reconnecting to the child session once it is back')
        self._clear_error_toast()
        self._error_toast = show_toast(
            self, _tr('The Remote Desktop service restarted. Reconnecting to the child session...'),
            tone='warning', duration=0)
        self._reconnect_started = time.monotonic()
        self._reconnect_deadline = self._reconnect_started + RECONNECT_TIMEOUT_S
        self._reconnect_started_service = False
        self.reconnect_timer.start(RECONNECT_POLL_MS)

    def _cancel_reconnect(self):
        self._reconnect_deadline = None
        self.reconnect_timer.stop()

    def _poll_reconnect(self):
        if self._disposed or self._reconnect_deadline is None:
            return
        now = time.monotonic()
        pid = win_api.termservice_pid()
        if pid:
            logger.info(f'the Remote Desktop service is back (pid {pid}); reconnecting')
            self._cancel_reconnect()
            self._clear_error_toast()
            self.start_session()
            return
        if now >= self._reconnect_deadline:
            self._cancel_reconnect()
            logger.error('the Remote Desktop service did not come back; giving up reconnecting')
            self._clear_error_toast()
            self._error_toast = show_toast(
                self, _tr('The Remote Desktop service did not restart. Start the child session again later.'),
                tone='danger', duration=0)
            return
        if pid == 0 and not self._reconnect_started_service and now - self._reconnect_started >= START_SERVICE_AFTER_S:
            self._reconnect_started_service = True
            logger.info(f'starting the Remote Desktop service: {win_api.start_termservice()}')
        self.reconnect_timer.start(RECONNECT_POLL_MS)

    def dispose(self):
        self._disposed = True
        self._cancel_reconnect()
        self._launch_generation += 1
        self._release_startup_guard()
        self.timer.stop()
        self.audio_timer.stop()
        self._clear_error_toast()
        app = QApplication.instance()
        if app is not None:
            try:
                app.aboutToQuit.disconnect(self._release_audio)
            except Exception:
                pass
        self._release_audio()
        try:
            communicate.child_session_connect.disconnect(self._on_start_requested)
        except Exception:
            pass
        self.exit_fullscreen()
        self.view.dispose()
