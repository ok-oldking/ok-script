# __init__.py
import hashlib
import importlib
import logging
import os
import platform as stdlib_platform
import sys
import threading
import time
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from ok.util.handler import Handler, ExitEvent
from ok.util.logger import CommunicateHandler, Logger  # noqa: F401 (CommunicateHandler: old import path)
from ok.util.file import get_path_relative_to_exe
from ok.core.ui_config import resolve_gui_icon, resolve_ui_config, resolve_window_size
os.environ["PYTHONIOENCODING"] = "utf-8"

if TYPE_CHECKING:
    from ok.device.DeviceManager import DeviceManager
    from ok.device.capture import (
        ADBCaptureMethod,
        BaseCaptureMethod,
        BitBltCaptureMethod,
        BrowserCaptureMethod,
        DesktopDuplicationCaptureMethod,
        ForegroundBitBltCaptureMethod,
        ImageCaptureMethod,
        NemuIpcCaptureMethod,
        WindowsGraphicsCaptureMethod,
        WindowsGraphicsCaptureHDRMethod,
    )
    from ok.device.interaction import (
        BaseInteraction,
        BrowserInteraction,
        DoNothingInteraction,
        ForegroundPostMessageInteraction,
        GenshinInteraction,
        PostMessageInteraction,
        PyDirectInteraction,
    )
    from ok.feature.Box import (
        Box,
        average_width,
        crop_image,
        find_box_by_name,
        find_boxes_by_name,
        find_boxes_within_boundary,
        find_highest_confidence_box,
        get_bounding_box,
        relative_box,
        sort_boxes,
    )
    from ok.feature.Feature import Feature
    from ok.feature.FeatureSet import FeatureSet
    from ok.core.icons import Icon
    from ok.core.events import communicate
    from ok.ui.qt.MainWindow import MainWindow
    from ok.task.DiagnosisTask import DiagnosisTask
    from ok.task.TaskExecutor import TaskExecutor
    from ok.task.exceptions import (
        CannotFindException,
        CaptureException,
        FinishedException,
        TaskDisabledException,
        WaitFailedException,
    )
    from ok.task.task import BaseTask, FindFeature, OCR, TriggerTask
    from ok.util.Analytics import Analytics
    from ok.util.GlobalConfig import (GlobalConfig, register_app_launcher_options,
                                      register_basic_options, register_notification_options)
    from ok.util.clazz import init_class_by_name
    from ok.util.collection import safe_get
    from ok.util.color import (
        calculate_color_percentage,
        color_range_to_bound,
        find_color_rectangles,
        get_mask_in_color_range,
        is_pure_black,
        mask_white,
    )
    from ok.util.config import Config, ConfigOption
    from ok.util.file import install_path_isascii
    from ok.util.logger import config_logger
    from ok.util.process import (
        WINDOWS_START_METHOD_START,
        check_mutex,
        get_first_gpu_free_memory_mib,
        parse_arguments_to_map,
    )
    from ok.util.window import windows_graphics_available

_LAZY_IMPORTS = {
    'communicate': ('ok.core.events', 'communicate'),
    'Icon': ('ok.core.icons', 'Icon'),
    'MainWindow': ('ok.ui.qt.MainWindow', 'MainWindow'),
    'TaskExecutor': ('ok.task.TaskExecutor', 'TaskExecutor'),
    'DeviceManager': ('ok.device.DeviceManager', 'DeviceManager'),
    'FeatureSet': ('ok.feature.FeatureSet', 'FeatureSet'),
    'Analytics': ('ok.util.Analytics', 'Analytics'),
    'GlobalConfig': ('ok.util.GlobalConfig', 'GlobalConfig'),
    'register_app_launcher_options': ('ok.util.GlobalConfig', 'register_app_launcher_options'),
    'register_basic_options': ('ok.util.GlobalConfig', 'register_basic_options'),
    'register_notification_options': ('ok.util.GlobalConfig', 'register_notification_options'),
    'Config': ('ok.util.config', 'Config'),
    'ConfigOption': ('ok.util.config', 'ConfigOption'),
    'init_class_by_name': ('ok.util.clazz', 'init_class_by_name'),
    'config_logger': ('ok.util.logger', 'config_logger'),
    'check_mutex': ('ok.util.process', 'check_mutex'),
    'get_first_gpu_free_memory_mib': ('ok.util.process', 'get_first_gpu_free_memory_mib'),
    'parse_arguments_to_map': ('ok.util.process', 'parse_arguments_to_map'),
    'WINDOWS_START_METHOD_START': ('ok.util.process', 'WINDOWS_START_METHOD_START'),
    'install_path_isascii': ('ok.util.file', 'install_path_isascii'),
    'windows_graphics_available': ('ok.util.window', 'windows_graphics_available'),
    'DoNothingInteraction': ('ok.device.interaction', 'DoNothingInteraction'),
    'BaseInteraction': ('ok.device.interaction', 'BaseInteraction'),
    'BrowserInteraction': ('ok.device.interaction', 'BrowserInteraction'),
    'PostMessageInteraction': ('ok.device.interaction', 'PostMessageInteraction'),
    'GenshinInteraction': ('ok.device.interaction', 'GenshinInteraction'),
    'ForegroundPostMessageInteraction': ('ok.device.interaction', 'ForegroundPostMessageInteraction'),
    'PyDirectInteraction': ('ok.device.interaction', 'PyDirectInteraction'),
    'ImageCaptureMethod': ('ok.device.capture', 'ImageCaptureMethod'),
    'BaseCaptureMethod': ('ok.device.capture', 'BaseCaptureMethod'),
    'BrowserCaptureMethod': ('ok.device.capture', 'BrowserCaptureMethod'),
    'ADBCaptureMethod': ('ok.device.capture', 'ADBCaptureMethod'),
    'WindowsGraphicsCaptureMethod': ('ok.device.capture', 'WindowsGraphicsCaptureMethod'),
    'WindowsGraphicsCaptureHDRMethod': ('ok.device.capture', 'WindowsGraphicsCaptureHDRMethod'),
    'BitBltCaptureMethod': ('ok.device.capture', 'BitBltCaptureMethod'),
    'NemuIpcCaptureMethod': ('ok.device.capture', 'NemuIpcCaptureMethod'),
    'DesktopDuplicationCaptureMethod': ('ok.device.capture', 'DesktopDuplicationCaptureMethod'),
    'ForegroundBitBltCaptureMethod': ('ok.device.capture', 'ForegroundBitBltCaptureMethod'),
    'DiagnosisTask': ('ok.task.DiagnosisTask', 'DiagnosisTask'),
    'BaseTask': ('ok.task.task', 'BaseTask'),
    'TriggerTask': ('ok.task.task', 'TriggerTask'),
    'FindFeature': ('ok.task.task', 'FindFeature'),
    'OCR': ('ok.task.task', 'OCR'),
    'Feature': ('ok.feature.Feature', 'Feature'),
    'Box': ('ok.feature.Box', 'Box'),
    'find_boxes_by_name': ('ok.feature.Box', 'find_boxes_by_name'),
    'relative_box': ('ok.feature.Box', 'relative_box'),
    'crop_image': ('ok.feature.Box', 'crop_image'),
    'average_width': ('ok.feature.Box', 'average_width'),
    'find_boxes_within_boundary': ('ok.feature.Box', 'find_boxes_within_boundary'),
    'get_bounding_box': ('ok.feature.Box', 'get_bounding_box'),
    'find_box_by_name': ('ok.feature.Box', 'find_box_by_name'),
    'find_highest_confidence_box': ('ok.feature.Box', 'find_highest_confidence_box'),
    'sort_boxes': ('ok.feature.Box', 'sort_boxes'),
    'CannotFindException': ('ok.task.exceptions', 'CannotFindException'),
    'TaskDisabledException': ('ok.task.exceptions', 'TaskDisabledException'),
    'FinishedException': ('ok.task.exceptions', 'FinishedException'),
    'WaitFailedException': ('ok.task.exceptions', 'WaitFailedException'),
    'CaptureException': ('ok.task.exceptions', 'CaptureException'),
    'safe_get': ('ok.util.collection', 'safe_get'),
    'find_color_rectangles': ('ok.util.color', 'find_color_rectangles'),
    'mask_white': ('ok.util.color', 'mask_white'),
    'color_range_to_bound': ('ok.util.color', 'color_range_to_bound'),
    'calculate_color_percentage': ('ok.util.color', 'calculate_color_percentage'),
    'get_mask_in_color_range': ('ok.util.color', 'get_mask_in_color_range'),
    'is_pure_black': ('ok.util.color', 'is_pure_black'),
}

__all__ = [
    'App',
    'BaseScene',
    'ExitEvent',
    'Handler',
    'HeadlessApp',
    'Logger',
    'OK',
    'OkGlobals',
    'Response',
    'og',
    'run_task',
    *_LAZY_IMPORTS,
]


def __getattr__(name):
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute_name = target
    value = getattr(importlib.import_module(module_name), attribute_name)
    globals()[name] = value
    return value


def _resolve(name):
    if name in globals():
        return globals()[name]
    return __getattr__(name)

logger = Logger.get_logger("ok")


_OK_CONFIG_DEFAULTS = {
    'window_x': -1,
    'window_y': -1,
    'window_width': -1,
    'window_height': -1,
    'window_maximized': False,
    'navigation_expanded': True,
    'use_overlay': False,
}


def _create_ok_config(config):
    """Load UI state once for both the Qt and headless facades."""
    from ok.util.config import Config

    defaults = dict(_OK_CONFIG_DEFAULTS)
    if 'use_overlay' in config:
        defaults['use_overlay'] = bool(config['use_overlay'])
    return Config('_ok', defaults)


class _OverlayController:
    """Own the overlay window and update its setting in the app's configuration."""

    def __init__(self, config, ok_config, exit_event: ExitEvent):
        from ok.core.events import communicate

        self.config = config
        self._ok_config = ok_config
        self.exit_event = exit_event = exit_event or ExitEvent()
        self.overlay_window = None
        # When an overlay closes on its own (e.g. its native window failed), wait before rebuilding.
        self._overlay_closed_at = None
        self._lock = threading.RLock()
        self._subscriptions = (
            (communicate.window, self.sync_overlay_source),
            (communicate.adb_devices, self.sync_overlay_source),
            (communicate.overlay_source_changed, self.sync_overlay_source),
            (communicate.blur_overlay, self._on_blur_patches),
            (communicate.clear_blur_overlay, self._on_clear_blur_patches),
        )
        for signal, callback in self._subscriptions:
            signal.connect(callback)
        # Binding after connecting lets an ExitEvent that is already set clean up immediately.
        exit_event.bind_stop(self)

    def stop(self):
        with self._lock:
            for signal, callback in self._subscriptions:
                signal.disconnect(callback)
            overlay = self.overlay_window
            self.overlay_window = None
        self.exit_event.unbind_stop(self)
        if overlay is not None:
            overlay.close(wait=False)

    def _on_overlay_closed(self, overlay):
        with self._lock:
            if self.overlay_window is overlay:
                self.overlay_window = None
                self._overlay_closed_at = time.monotonic()

    def _blur_enabled(self):
        executor = getattr(og, 'executor', None)
        return (callable(self.config.get('blur_area'))
                and bool(getattr(executor, 'basic_options', {}).get('Enable Blur', False)))

    def overlay_state(self):
        return {'boxes': bool(self._ok_config.get('use_overlay', False))}

    def _get_or_create_overlay_locked(self):
        if self.exit_event.is_set():
            return None, False
        from ok.util.os_support import IS_WINDOWS
        if not IS_WINDOWS:
            # The overlay is a Win32 GDI window.
            return None, False
        overlay = self.overlay_window
        if overlay is not None and not overlay.closed:
            return overlay, False
        self.overlay_window = None
        if self._overlay_closed_at is not None and time.monotonic() - self._overlay_closed_at < 5.0:
            return None, False
        from ok.ui.overlay import Win32GdiOverlay
        device_manager = og.device_manager
        source = device_manager.get_local_overlay_source() if device_manager is not None else None
        overlay = Win32GdiOverlay(
            source,
            boxes_enabled=self._ok_config.get('use_overlay', False),
            exit_event=self.exit_event,
            on_closed=self._on_overlay_closed,
            subscribe_blur=False,
        )
        if overlay.closed:
            return None, False
        self.overlay_window = overlay
        return overlay, True

    def _overlay_for_runtime_locked(self):
        overlay = self.overlay_window
        if (
            (overlay is not None and not overlay.closed)
            or self._ok_config.get('use_overlay', False)
            or self._blur_enabled()
        ):
            return self._get_or_create_overlay_locked()
        return None, False

    def get_overlay_view(self):
        with self._lock:
            overlay, _ = self._get_or_create_overlay_locked()
            return overlay

    def update_overlay(self, *geometry):
        with self._lock:
            overlay, _ = self._overlay_for_runtime_locked()
        if overlay is not None:
            overlay.update_overlay(*geometry)

    def _on_blur_patches(self, patches):
        # Forward at dispatch time to the current overlay, including one created by an earlier queued event.
        with self._lock:
            if not self._blur_enabled():
                return
            overlay, _ = self._get_or_create_overlay_locked()
            if overlay is not None:
                overlay.update_blur_patches(patches)

    def _on_clear_blur_patches(self):
        with self._lock:
            if self.overlay_window is not None:
                self.overlay_window.clear_blur_patches()

    def sync_overlay_source(self, *_args):
        """Refresh the overlay from the currently selected local capture window."""
        with self._lock:
            overlay, created = self._overlay_for_runtime_locked()
            if overlay is not None and not created:
                device_manager = og.device_manager
                source = device_manager.get_local_overlay_source() if device_manager is not None else None
                overlay.sync_source_window(source)

    def set_overlay_setting(self, name, value):
        if name != 'boxes':
            raise ValueError(f'Unknown overlay setting: {name}')

        with self._lock:
            enabled = bool(value)
            self._ok_config['use_overlay'] = enabled
            overlay, created = self._overlay_for_runtime_locked()
            if overlay is not None and not created:
                overlay.set_boxes_enabled(enabled)
            return self.overlay_state()


class _OverlayConfigMixin:
    @property
    def overlay_window(self):
        return self._overlay_controller.overlay_window

    def overlay_state(self):
        return self._overlay_controller.overlay_state()

    def get_overlay_view(self):
        """Get the shared overlay on demand for custom drawing."""
        return self._overlay_controller.get_overlay_view()

    def sync_overlay_source(self, *_args):
        """Refresh the overlay from the currently selected local capture window."""
        self._overlay_controller.sync_overlay_source(*_args)

    def set_overlay_setting(self, name, value):
        return self._overlay_controller.set_overlay_setting(name, value)


class App(_OverlayConfigMixin):
    def __init__(self, config, task_executor, exit_event=None):
        from PySide6.QtGui import QIcon
        from ok.core.events import communicate
        from ok.ui.qt.events import install_qt_event_dispatcher
        from ok.util.clazz import init_class_by_name

        super().__init__()
        og.exit_event = exit_event
        og.handler = Handler(exit_event, 'global')
        self.config = config
        self.auth_config = None
        self.task_executor = task_executor
        self.global_config = task_executor.global_config if task_executor else None
        from ok.ui.qt.util.app import init_app_config
        self.app, self.locale = init_app_config()
        from ok.ui.qt.common.config import cfg as ui_config
        ui_config.language_changed.connect(self._on_language_changed)
        install_qt_event_dispatcher()
        self.app.aboutToQuit.connect(self._close_device_manager)
        if task_executor is not None:
            task_executor.locale = self.locale
            task_executor.load_tr()
        self.ok_config = _create_ok_config(config)
        self.exit_event = exit_event
        self._overlay_controller = _OverlayController(config, self.ok_config, exit_event)
        communicate.quit.connect(self.quit)

        self.about = self.config.get('about')
        self.title = self.config.get('gui_title')
        self.app.setApplicationName(self.title)
        self.app.setApplicationDisplayName(self.title)
        self.version = self.config.get('version')
        self.app.setApplicationVersion(self.version)
        self.debug = self.config.get('debug', False)
        logger.debug(f'locale name {self.locale.name()}')

        self.loading_window = None
        self.main_window = None
        icon_path = get_path_relative_to_exe(resolve_gui_icon(config))
        self.icon = QIcon(icon_path)
        if not self.icon.isNull():
            self.app.setWindowIcon(self.icon)
        if sys.platform == 'darwin' and self.app.platformName().lower() == 'cocoa':
            try:
                import AppKit
                icns_candidates = []
                env_icon = os.environ.get('OK_MACOS_APP_ICON', '').strip()
                if env_icon:
                    icns_candidates.append(env_icon)
                if icon_path and os.path.isfile(icon_path):
                    icns_candidates.append(icon_path)
                for cand in icns_candidates:
                    if os.path.isfile(cand):
                        ns_img = AppKit.NSImage.alloc().initWithContentsOfFile_(cand)
                        if ns_img is not None:
                            AppKit.NSApplication.sharedApplication().setApplicationIconImage_(ns_img)
                            break
            except Exception as exc:
                logger.debug(f'macOS Dock icon override skipped: {exc}')

        from ok.core.start_controller import StartController
        self.start_controller = StartController(self.config, exit_event)
        if self.config.get('debug'):
            self.to_translate = set()
        else:
            self.to_translate = None
            
        self.po_translation = None
        og.app = self
        og.executor = task_executor
        if task_executor:
            og.device_manager = task_executor.device_manager

        if my_app := self.config.get('my_app'):
            og.my_app = init_class_by_name(my_app[0], my_app[1], exit_event)
            if not hasattr(og.my_app, 'get_overlay_view'):
                og.my_app.get_overlay_view = self.get_overlay_view

        if self.config.get('analytics'):
            from ok.util.Analytics import Analytics
            self.fire_base_analytics = Analytics(self.config, self.exit_event, og.handler, og.device_manager)
        logger.debug('init app end')

    def quit(self):
        self.exit_event.set()
        self._close_device_manager()
        from PySide6.QtCore import QMetaObject, Qt
        QMetaObject.invokeMethod(self.app, "quit", Qt.QueuedConnection)

    @staticmethod
    def _close_device_manager():
        device_manager = getattr(og, 'device_manager', None)
        if device_manager is not None:
            device_manager.close()

    def tr(self, key):
        from PySide6.QtCore import QCoreApplication

        if not key:
            return key
        if ok_tr := QCoreApplication.translate("app", key):
            if ok_tr != key:
                return ok_tr
        # 纯数字配置值（如 self.tr("100")）不是需要翻译的文案，收集前过滤掉，
        # 避免污染 .po 翻译目录（生成一堆无意义的纯数字 msgid）。
        if self.to_translate is not None and not (isinstance(key, str) and key.strip().isdigit()):
            self.to_translate.add(key)
        if self.po_translation is None:
            locale_name = self.locale.name()
            try:
                from ok.core.translation import get_translations
                self.po_translation = get_translations(locale_name)
                self.po_translation.install()
                logger.info(f'translation installed for {locale_name}')
            except:
                logger.error(f'install translations error for {locale_name}')
                self.po_translation = "Failed"
        if self.po_translation != 'Failed':
            translated = self.po_translation.gettext(key)
            return translated or key
        else:
            return key

    def gen_tr_po_files(self):
        folder = ""
        from ok.ui.qt.common.config import Language
        for locale in Language:
            from ok.core.translation import update_po_file
            folder = update_po_file(self.to_translate, locale.value.name())
        return folder

    def show_message_window(self, title, message):
        from ok.ui.qt.MessageWindow import MessageWindow
        message_window = MessageWindow(self.icon, title, message, exit_event=self.exit_event)
        message_window.show()

    def show_already_running_error(self):
        from PySide6.QtCore import QCoreApplication

        title = QCoreApplication.translate("app", 'Error')
        content = QCoreApplication.translate("app",
                                             "Another instance is already running")
        self.show_message_window(title, content)

    def show_path_ascii_error(self, path):
        from PySide6.QtCore import QCoreApplication

        title = QCoreApplication.translate("app", 'Error')
        content = QCoreApplication.translate("app",
                                             "Install dir {path} must be an English path, move to another path.").format(
            path=path)
        self.show_message_window(title, content)

    def update_overlay(self, visible, x, y, window_width, window_height, width, height, scaling):
        self._overlay_controller.update_overlay(visible, x, y, window_width, window_height, width, height, scaling)

    def show_main_window(self):
        self.do_show_main()

    def do_show_main(self):
        self._create_main_window()
        self.main_window.show()
        self.main_window.bring_to_front()

        logger.debug(f'show_main_window end')

    def _on_language_changed(self):
        # The signal comes from a widget in the window being replaced; rebuild once it returns.
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self._apply_language)

    def _apply_language(self):
        from ok.ui.qt.util.app import install_translator
        self.locale = install_translator(self.app)
        self.po_translation = None
        if og.executor is not None:
            og.executor.locale = self.locale
            og.executor.load_tr()
        logger.info(f'language changed to {self.locale.name()}')

        old_window = self.main_window
        if old_window is None:
            return
        # Every page translates its text on construction, so build a fresh window.
        visible = old_window.isVisible()
        old_window.update_ok_config()
        old_window.dispose()
        self._create_main_window()
        # Startup work in the first showEvent has already run for this process.
        self.main_window.shown = True
        self.main_window.switch_to(self.main_window.setting_tab)
        if visible:
            self.main_window.show()
            self.main_window.bring_to_front()
        old_window.hide()
        old_window.deleteLater()

    def _create_main_window(self):
        from ok.ui.qt.MainWindow import MainWindow

        self.main_window = MainWindow(self, self.config, self.ok_config, self.icon, self.title, self.version,
                                      self.debug,
                                      self.about,
                                      self.exit_event, self.global_config, og.executor, og.handler)
        og.set_dpi_scaling(self.main_window)
        # Set the window title here
        self.main_window.setWindowIcon(self.icon)

        window_size = resolve_window_size(self.config)
        self.main_window.set_window_size(window_size['width'], window_size['height'],
                                         window_size['min_width'],
                                         window_size['min_height'])

        og.main_window = self.main_window

        if og.my_app:
            if hasattr(og.my_app, 'on_show_main_window'):
                og.my_app.on_show_main_window(self.main_window)

    def exec(self):
        logger.info('app.exec()')
        import signal
        from PySide6.QtCore import QTimer

        def handle_sigint(signum, frame):
            logger.info("SIGINT received, quitting")
            self.quit()

        signal.signal(signal.SIGINT, handle_sigint)

        self.timer = QTimer()
        self.timer.start(1000)
        self.timer.timeout.connect(lambda: None)

        exit_code = self.app.exec()
        if not exit_code and self.task_executor is not None:
            exit_code = self.task_executor.task_exit_code
        # QApplication has stopped, but a forgotten non-daemon worker can
        # still keep the packaged process alive indefinitely. Normal cleanup
        # gets a grace period; the daemon watchdog disappears by itself when
        # Python exits normally.
        from ok.util.process import start_exit_watchdog
        start_exit_watchdog(exit_code=exit_code)
        sys.exit(exit_code)


class HeadlessApp(_OverlayConfigMixin):
    """Small app facade for running tasks without creating any UI windows."""

    def __init__(self, config, exit_event=None, task_executor=None):
        from ok.core.events import communicate
        from ok.core.translation import LocaleName
        from ok.util.clazz import init_class_by_name

        og.exit_event = exit_event
        og.handler = Handler(exit_event, 'global')
        self.config = config
        self.debug = config.get('debug', False)
        self.headless = True
        self.global_config = og.global_config
        self.icon = None
        self.ok_config = _create_ok_config(config)
        self.exit_event = exit_event
        self._overlay_controller = _OverlayController(config, self.ok_config, exit_event)
        self.po_translation = None
        self.to_translate = None
        communicate.quit.connect(self.quit)

        self.locale = LocaleName(config.get("locale", "en_US"))
        from ok.core.start_controller import StartController
        self.start_controller = StartController(self.config, exit_event)

        self.notification_manager = None
        if task_executor is not None:
            from ok.notification import NotificationManager
            self.notification_manager = NotificationManager(
                self.global_config, task_executor, exit_event,
                app_name=config.get('gui_title'), app_icon=config.get('gui_icon'))
        communicate.notification.connect(self.show_notification)

        og.app = self
        if my_app := self.config.get('my_app'):
            og.my_app = init_class_by_name(my_app[0], my_app[1], exit_event)
            if not hasattr(og.my_app, 'get_overlay_view'):
                og.my_app.get_overlay_view = self.get_overlay_view
        logger.debug('init headless app end')

    def tr(self, key):
        if not key:
            return key
        if self.po_translation is None:
            locale_name = self.locale.name()
            try:
                from ok.core.translation import get_translations
                self.po_translation = get_translations(locale_name)
                self.po_translation.install()
                logger.info(f'headless translation installed for {locale_name}')
            except:
                logger.error(f'install headless translations error for {locale_name}')
                self.po_translation = "Failed"
        if self.po_translation != 'Failed':
            translated = self.po_translation.gettext(key)
            return translated or key
        return key

    def quit(self):
        from ok.core.events import communicate
        communicate.notification.disconnect(self.show_notification)
        if self.notification_manager is not None:
            self.notification_manager.stop()
        if self.exit_event:
            self.exit_event.set()

    def show_notification(self, message, title=None, error=False, tray=False,
                          _show_tab=None, params=None, images=None):
        """Deliver configured notifications when no Qt MainWindow exists."""
        translated_message = self.tr(message)
        if params:
            translated_message = translated_message.format(**params)
        translated_title = self.tr(title) if title else ''
        if self.notification_manager is not None:
            self.notification_manager.notify_system(
                translated_title, translated_message, error, tray)
            self.notification_manager.submit(translated_title, translated_message, images)


def get_my_id():
    mac = uuid.getnode()
    value_with_salt = 'mac123:' + str(mac)
    hashed_value = hashlib.md5(value_with_salt.encode()).hexdigest()
    return hashed_value[:8]

def get_my_id_with_cwd():
    mac = uuid.getnode()
    value_with_salt = 'mac123:' + str(mac) + os.getcwd()
    hashed_value = hashlib.md5(value_with_salt.encode()).hexdigest()
    return hashed_value[:8]

k = None


class Response:
    def __init__(self):
        self.code = 0
        self.message = ""
        self.data = None


## OK.py


def _filter_windows_capture_methods(windows_config, wgc_available):
    """Remove unavailable WGC methods from ``windows_config`` and log any fallback."""
    capture_methods = windows_config.get('capture_method', [])
    if isinstance(capture_methods, str):
        capture_methods = [capture_methods]
    available_methods = []
    removed_methods = []
    wgc_ok = None
    for method in capture_methods:
        if method in ('WGC', 'WGC_HDR'):
            if wgc_ok is None:
                wgc_ok = bool(wgc_available())
            if wgc_ok:
                available_methods.append(method)
            else:
                removed_methods.append(method)
        else:
            available_methods.append(method)
    if removed_methods:
        windows_config['capture_method'] = available_methods
        fallback = available_methods[0] if available_methods else None
        if fallback:
            logger.warning(
                f"Removed unavailable capture method(s) {removed_methods} "
                f"(WGC unavailable on this system); falling back to {fallback}."
            )
        else:
            logger.warning(
                f"Removed unavailable capture method(s) {removed_methods} "
                f"(WGC unavailable on this system); no fallback capture method configured."
            )
    return available_methods


class OK:
    executor = None
    adb = None
    adb_device = None
    feature_set = None
    hwnd = None
    device_manager = None
    ocr = None
    app = None
    screenshot = None
    exit_event = ExitEvent()
    init_error = None

    def __init__(self, config):
        import pyappify
        from ok.util.config import Config

        config['gui_icon'] = resolve_gui_icon(config)
        self.config = config
        check_mutex_fn = _resolve('check_mutex')
        config_logger_fn = _resolve('config_logger')
        global_config_class = _resolve('GlobalConfig')
        register_launcher = _resolve('register_app_launcher_options')
        register_basic = _resolve('register_basic_options')
        register_notifications = _resolve('register_notification_options')
        parse_arguments = _resolve('parse_arguments_to_map')
        default_start_method = _resolve('WINDOWS_START_METHOD_START')
        wgc_available = _resolve('windows_graphics_available')

        self.args = parse_arguments()
        use_gui = resolve_ui_config(config) is not None and not self.args.get('headless', False)
        if config.get('check_mutex', True):
            acquired = check_mutex_fn(gui=True) if use_gui else check_mutex_fn()
            if not acquired:
                raise RuntimeError(
                    'Another application instance is still running and could not be stopped safely.')
        og.ok = self
        if pyappify.app_version:
            config['version'] = pyappify.app_version
        if pyappify.app_profile:
            config['profile'] = pyappify.app_profile
        og.config = config
        config["config_folder"] = config.get("config_folder") or 'configs'
        Config.config_folder = config["config_folder"]
        config['debug'] = config.get("debug", False)
        self.debug = config['debug']
        config_logger_fn(self.config)
        from ok.core.plugin_staging import apply_pending_plugin_changes
        self.plugin_change_results = apply_pending_plugin_changes()
        logger.info(f"ok-script init {config.get('version')}, {sys.argv}, pid={os.getpid()} config: {config}")
        if self.debug:
            logger.debug(f"environment contains {len(os.environ)} entries")
        # pyappify logs printf-style (log.info("%s", value)), which ok's Logger does not accept.
        from ok.util.logger import get_std_logger
        pyappify.logger = get_std_logger('pyappify')
        logger.info(
            f"pyappify  app_version:{pyappify.app_version}, app_profile:{pyappify.app_profile}, pyappify_version:{pyappify.pyappify_version} pyappify_upgradeable:{pyappify.pyappify_upgradeable}, pyappify_executable:{pyappify.pyappify_executable}")
        self._runtime_start_lock = threading.Lock()
        self._runtime_started = False
        self._mcp_server = None
        self._mcp_start_deferred = False
        self.task_executor = None
        self._app = None
        self._headless_app = None
        self.global_config = global_config_class(config.get('global_configs'))
        windows_config = config.get('windows')
        if windows_config:
            windows_config.setdefault('start_exe', True)
            windows_config.setdefault('start_method', default_start_method)
            _filter_windows_capture_methods(windows_config, wgc_available)

        register_basic(self.global_config, enable_blur=callable(config.get('blur_area')),
                       resize_to=(config.get('supported_resolution') or {}).get('resize_to'))
        register_launcher(self.global_config, pyappify)
        register_notifications(self.global_config)
        og.global_config = self.global_config
        og.set_use_dml()
        from ok.util.os_support import IS_WINDOWS
        if IS_WINDOWS:
            try:
                import ctypes
                # Set DPI Awareness (Windows 10 and 8)
                errorCode = ctypes.windll.shcore.SetProcessDpiAwareness(2)
                logger.info(f'SetProcessDpiAwareness {errorCode}')
                if self.debug:
                    import win32api
                    win32api.SetConsoleCtrlHandler(self.console_handler, True)
            except Exception as e:
                logger.error(f'SetProcessDpiAwareness error', e)
        self.config = config
        try:
            self.do_init()
        except Exception as e:
            logger.error(f'__init__ error', e)
            self.quit()
            raise e

    @property
    def app(self):
        if self._app is None:
            self._app = App(self.config, self.task_executor, self.exit_event)
        return self._app

    @property
    def headless_app(self):
        if self._headless_app is None:
            self._headless_app = HeadlessApp(self.config, self.exit_event, self.task_executor)
        return self._headless_app

    def should_init_task_manager_headless(self):
        ui_config = resolve_ui_config(self.config)
        return (ui_config is None
                or ui_config["type"] != "qt"
                or self.args.get('headless', False))

    def start(self):
        logger.info(f'OK start id:{id(self)} pid:{os.getpid()}')
        try:
            ui_config = resolve_ui_config(self.config)
            use_gui = (ui_config is not None and ui_config["type"] == "qt"
                       and not self.args.get('headless', False))
            if use_gui and not self.init_error:
                # Loading the MCP SDK takes about half a second; the main window
                # starts the server once it has been painted.
                self._mcp_start_deferred = True
            else:
                self.start_mcp_server()
            task_arg = self.args.get('task', 0)
            has_task = bool(task_arg) if isinstance(task_arg, str) else task_arg > 0
            if not use_gui:
                # The GUI creates shortcuts once its main window is shown.
                from ok.util.GlobalConfig import basic_options
                from ok.util.shortcut import create_app_shortcut
                create_app_shortcut(self.global_config.get_config(basic_options))
            if not use_gui and has_task:
                self.run_task(task_arg, exit_after=self.args.get('exit', False))
            elif use_gui:
                if not self.init_error:
                    self.app.show_main_window()
                logger.debug('start app.exec()')
                self.app.exec()
            else:
                self.headless_app.sync_overlay_source()
                if self._mcp_server is None:
                    self.task_executor.start()
                try:
                    task_thread = threading.Thread(target=self.wait_task)
                    task_thread.start()
                    task_thread.join()
                except KeyboardInterrupt:
                    self.exit_event.set()
                    logger.info("Keyboard interrupt received, exiting script.")
                finally:
                    logger.info("Script has terminated.")
            if not use_gui and self.task_executor.task_exit_code:
                raise SystemExit(self.task_executor.task_exit_code)
        except SystemExit:
            self.quit()
            raise
        except Exception as e:
            logger.error("start error", e)
            self.exit_event.set()
            if self._app or self._headless_app:
                self.quit()

    def _mcp_enabled(self):
        from ok.util.GlobalConfig import ENABLE_MCP_SERVER, basic_options
        config = self.config.get('mcp') or {}
        return bool(config.get('enabled', False)
                    or self.global_config.get_config(basic_options).get(ENABLE_MCP_SERVER, False))

    def take_deferred_mcp_start(self):
        """Whether the GUI still owes the MCP server start that ``start`` postponed."""
        deferred = getattr(self, '_mcp_start_deferred', False)
        self._mcp_start_deferred = False
        return deferred and self._mcp_server is None and self._mcp_enabled()

    def start_mcp_server(self):
        """Start the optional localhost bridge after runtime initialization."""
        config = self.config.get('mcp') or {}
        if not self._mcp_enabled() or self._mcp_server is not None:
            return
        from ok.core.mcp_server import LocalMcpServer
        server = LocalMcpServer(self, config)
        server.start()
        self._mcp_server = server

    def stop_mcp_server(self):
        """Stop only this runtime's MCP server, leaving the application running."""
        server = self._mcp_server
        if server is None:
            return
        server.stop()
        server.join()
        if server._thread is not None and server._thread.is_alive():
            raise RuntimeError('MCP server is still stopping; try again shortly')
        self._mcp_server = None

    def set_mcp_enabled(self, enabled):
        """Apply a confirmed GUI preference immediately and persist on success."""
        from ok.util.GlobalConfig import ENABLE_MCP_SERVER, basic_options
        previous = self.config.get('mcp')
        self.config['mcp'] = {**(previous or {}), 'enabled': enabled}
        try:
            if enabled:
                self.start_mcp_server()
            else:
                self.stop_mcp_server()
        except Exception:
            if previous is None:
                self.config.pop('mcp', None)
            else:
                self.config['mcp'] = previous
            raise
        self.global_config.get_config(basic_options)[ENABLE_MCP_SERVER] = enabled

    def start_runtime(self):
        """Start UI-independent runtime initialization exactly once.

        Qt calls this after its main window is visible. Device discovery and
        configured automatic startup therefore have one owner in the core
        runtime.
        """
        with self._runtime_start_lock:
            if self._runtime_started:
                return False
            self._runtime_started = True

        from ok.core.events import communicate
        from ok.util.GlobalConfig import basic_options

        task_arg = self.args.get('task', 0)
        app = self.headless_app if self.should_init_task_manager_headless() else self.app
        app.sync_overlay_source()
        communicate.start_success.emit()
        if task_arg:
            if isinstance(task_arg, str):
                # -t 传任务名/类名：解析为当前 onetime_tasks 中的任务实例再启动
                start_task = self.get_onetime_task(task_arg)
                logger.info(f'start runtime with task name {task_arg}')
                app.start_controller.start(start_task, exit_after=self.args.get('exit', False))
                return True
            task_number = task_arg
            logger.info(f'start runtime with task param {task_number - 1} {self.args.get("exit", False)}')
            app.start_controller.start(task_number - 1, exit_after=self.args.get('exit', False))
        elif self.global_config.get_config(basic_options).get('Auto Start Game When App Starts'):
            logger.info('start runtime with Auto Start Game When App Starts')
            app.start_controller.start()
        else:
            self.device_manager.refresh()
        return True

    def run_task(self, task=1, exit_after=False):
        """
        Run a task without showing the main UI.

        Args:
            task: 1-based one-time task index, task name, task class, or task instance.
            exit_after: exit the game and app after a successful one-time task.
        """
        task, is_trigger_task = self.get_task(task)
        if is_trigger_task:
            return self.run_trigger_task(task)
        return self.run_onetime_task(task, exit_after=exit_after)

    def run_onetime_task(self, task, exit_after=False):
        logger.info(f'run one-time task without ui: {task.name}')
        started = self.headless_app.start_controller.do_start(task, exit_after=exit_after)
        if not started:
            raise RuntimeError(f'Start task failed: {task.name}')
        self.wait_task(task)
        return self.task_executor.task_exit_code == 0

    def run_trigger_task(self, task):
        logger.info(f'run trigger task without ui: {task.name}')
        self.config['trigger_tasks'] = [[task.__class__.__module__, task.__class__.__name__]]
        for trigger_task in self.task_executor.trigger_tasks:
            if trigger_task is not task:
                trigger_task.disable()
        self.task_executor.trigger_tasks = [task]

        started = self.headless_app.start_controller.do_start(task, exit_after=False)
        if not started:
            raise RuntimeError(f'Start trigger task failed: {task.name}')
        self.wait_task()
        return True

    def get_task(self, task):
        from ok.task.task import BaseTask, TriggerTask

        if isinstance(task, int):
            return self.get_onetime_task(task), False
        if isinstance(task, TriggerTask):
            return self.get_trigger_task(task), True
        if isinstance(task, BaseTask):
            return self.get_onetime_task(task), False
        if isinstance(task, type):
            if not issubclass(task, BaseTask):
                raise ValueError(f'Task class must inherit BaseTask: {task}')
            if issubclass(task, TriggerTask):
                return self.get_trigger_task(task), True
            return self.get_onetime_task(task), False
        if isinstance(task, str):
            onetime_task = self.find_task_by_name(self.task_executor.onetime_tasks, task)
            if onetime_task:
                return onetime_task, False
            trigger_task = self.find_task_by_name(self.task_executor.trigger_tasks, task)
            if trigger_task:
                return trigger_task, True
            raise ValueError(f'Task not found: {task}')
        if task in self.task_executor.trigger_tasks:
            return self.get_trigger_task(task), True
        return self.get_onetime_task(task), False

    def find_task_by_name(self, tasks, task):
        normalized_task = task.lower()

        # 1) 若传入的是"模块路径.类名"形式（含点，如 src.tasks.onetime.DailyTask），
        #    优先按完整标识精确匹配（唯一、不随名称变化）。
        if "." in task:
            full_matches = [
                candidate for candidate in tasks
                if f"{candidate.__class__.__module__}.{candidate.__class__.__name__}".lower() == normalized_task
            ]
            if len(full_matches) == 1:
                return full_matches[0]
            if len(full_matches) > 1:
                names = ', '.join(candidate.__class__.__name__ for candidate in full_matches)
                raise ValueError(f'Multiple tasks matched "{task}": {names}')

            # 2) 模块路径+类名精确匹配失败（项目重构/模块移动/目录重命名等）：
            #    回退到按类名匹配当前任务；若命中，说明是同一任务类、只是模块路径变了。
            class_name = task.rsplit(".", 1)[-1]
            class_matches = [
                candidate for candidate in tasks
                if candidate.__class__.__name__.lower() == class_name.lower()
            ]
            if len(class_matches) == 1:
                return class_matches[0]
            if len(class_matches) > 1:
                names = ', '.join(candidate.__class__.__name__ for candidate in class_matches)
                raise ValueError(f'Multiple tasks matched "{task}": {names}')

        # 3) 非模块路径形式（或模块路径与类名都未命中）：按 name / 类名精确匹配
        exact_matches = [
            candidate for candidate in tasks
            if candidate.name.lower() == normalized_task
            or candidate.__class__.__name__.lower() == normalized_task
        ]
        if len(exact_matches) == 1:
            return exact_matches[0]
        if len(exact_matches) > 1:
            names = ', '.join(candidate.__class__.__name__ for candidate in exact_matches)
            raise ValueError(f'Multiple tasks matched "{task}": {names}')

        partial_matches = [
            candidate for candidate in tasks
            if normalized_task in candidate.name.lower()
            or normalized_task in candidate.__class__.__name__.lower()
        ]
        if len(partial_matches) == 1:
            return partial_matches[0]
        if len(partial_matches) > 1:
            names = ', '.join(candidate.__class__.__name__ for candidate in partial_matches)
            raise ValueError(f'Multiple tasks matched "{task}": {names}')

        for candidate in tasks:
            if candidate.name == task or candidate.__class__.__name__ == task:
                return candidate
        return None

    def get_onetime_task(self, task):
        from ok.task.task import BaseTask, TriggerTask

        if isinstance(task, int):
            task_index = task - 1
            if task_index < 0 or task_index >= len(self.task_executor.onetime_tasks):
                raise IndexError(
                    f'Task index {task} is out of range. Available range is 1-{len(self.task_executor.onetime_tasks)}')
            return self.task_executor.onetime_tasks[task_index]
        if isinstance(task, str):
            matched_task = self.find_task_by_name(self.task_executor.onetime_tasks, task)
            if matched_task:
                return matched_task
            raise ValueError(f'Task not found: {task}')
        if isinstance(task, type):
            for candidate in self.task_executor.onetime_tasks:
                if isinstance(candidate, task):
                    return candidate
            if not issubclass(task, BaseTask):
                raise ValueError(f'Task class must inherit BaseTask: {task}')
            if issubclass(task, TriggerTask):
                raise ValueError(f'run_task only supports one-time BaseTask classes, got TriggerTask: {task}')
            task_instance = task(executor=self.task_executor, app=self.headless_app)
            task_instance.after_init(executor=self.task_executor, scene=self.task_executor.scene)
            task_instance.post_init()
            self.task_executor.onetime_tasks.append(task_instance)
            logger.info(f'created headless task from class: {task_instance}')
            return task_instance
        if task in self.task_executor.onetime_tasks:
            return task
        raise ValueError(f'Unsupported one-time task selector: {task}')

    def get_trigger_task(self, task):
        from ok.task.task import TriggerTask

        if isinstance(task, str):
            matched_task = self.find_task_by_name(self.task_executor.trigger_tasks, task)
            if matched_task:
                return matched_task
            raise ValueError(f'Trigger task not found: {task}')
        if isinstance(task, type):
            for candidate in self.task_executor.trigger_tasks:
                if isinstance(candidate, task):
                    return candidate
            if not issubclass(task, TriggerTask):
                raise ValueError(f'Trigger task class must inherit TriggerTask: {task}')
            task_instance = task(executor=self.task_executor, app=self.headless_app)
            task_instance.after_init(executor=self.task_executor, scene=self.task_executor.scene)
            task_instance.post_init()
            self.task_executor.trigger_tasks.append(task_instance)
            logger.info(f'created headless trigger task from class: {task_instance}')
            return task_instance
        if isinstance(task, TriggerTask):
            if task not in self.task_executor.trigger_tasks:
                task._executor = self.task_executor
                task._app = self.headless_app
                task.after_init(executor=self.task_executor, scene=self.task_executor.scene)
                task.post_init()
                self.task_executor.trigger_tasks.append(task)
            return task
        raise ValueError(f'Unsupported trigger task selector: {task}')

    def do_init(self):
        from ok.feature.FeatureSet import FeatureSet
        from ok.task.TaskExecutor import TaskExecutor
        from ok.util.file import install_path_isascii

        logger.info(f"do_init, config: {self.config}")
        self.init_device_manager()
        from ok.core.screenshot import Screenshot
        self.screenshot = Screenshot(self.exit_event, self.debug)

        template_matching = self.config.get('template_matching')
        if template_matching is not None:
            coco_feature_json = self.config.get('template_matching').get('coco_feature_json')
            self.feature_set = FeatureSet(self.debug, coco_feature_json,
                                          default_horizontal_variance=template_matching.get(
                                              'default_horizontal_variance', 0.002),
                                          default_vertical_variance=template_matching.get('default_vertical_variance',
                                                                                          0.002),
                                          default_threshold=template_matching.get('default_threshold', 0.8),
                                          feature_processor=template_matching.get('feature_processor'),
                                          hcenter_features=template_matching.get('hcenter_features'),
                                          vcenter_features=template_matching.get('vcenter_features'),
                                          template_folder=template_matching.get('template_folder', os.path.join('assets', 'templates')))
        ocr_target_height = 0
        if ocr := self.config.get('ocr'):
            isascii, path = install_path_isascii()
            ocr_target_height = ocr.get('target_height', 0)
            # The Windows OCR loader requires an ASCII install path. Native
            # macOS OpenVINO accepts Unicode .app and user directory names.
            if not isascii and sys.platform != 'darwin':
                logger.info(f'show_path_ascii_error')
                self.init_error = True
                if self.should_init_task_manager_headless():
                    raise RuntimeError(f'Install dir {path} must be an English path, move to another path.')
                else:
                    self.app.show_path_ascii_error(path)
                    self.app.exec()
                return False

        self.task_executor = TaskExecutor(self.device_manager, exit_event=self.exit_event,
                                          wait_until_settle_time=self.config.get('wait_until_settle_time', 1),
                                          feature_set=self.feature_set,
                                          config_folder=self.config.get("config_folder"), debug=self.debug,
                                          global_config=self.global_config, ocr_target_height=ocr_target_height,
                                          config=self.config)
        onetime_tasks = list(self.config.get('onetime_tasks', []))
        if self.should_init_task_manager_headless():
            from ok.core.task_manager import TaskManager
        else:
            from ok.ui.qt.tasks.TaskManger import TaskManager
        task_app = self.headless_app if self.should_init_task_manager_headless() else self.app
        og.task_manager = TaskManager(task_executor=self.task_executor, app=task_app,
                                      onetime_tasks=onetime_tasks,
                                      trigger_tasks=self.config.get('trigger_tasks', []),
                                      scene=self.config.get('scene'))
        og.executor = self.task_executor
        logger.info(f"do_init, end")
        return True

    def wait_task(self, task=None):
        try:
            while not self.exit_event.is_set():
                if task is not None and not task.enabled and self.task_executor.current_task is not task:
                    logger.info(f'task finished without ui: {task.name}')
                    break
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("Keyboard interrupt received, exiting script.")
            self.exit_event.set()
        finally:
            if task is not None:
                self.exit_event.set()
            if (self.exit_event.is_set() and self.task_executor.thread
                    and self.task_executor.thread != threading.current_thread()):
                self.task_executor.thread.join(timeout=10)

    def console_handler(self, event):
        import win32con
        if event == win32con.CTRL_C_EVENT:
            logger.info("CTRL+C event dump threads")
            from ok.capture.windows.dump import dump_threads
            dump_threads()
            self.quit()
        elif event == win32con.CTRL_CLOSE_EVENT:
            logger.info("Close event quit")
            self.quit()
        elif event == win32con.CTRL_LOGOFF_EVENT:
            logger.info("Logoff event quit")
            self.quit()
        elif event == win32con.CTRL_SHUTDOWN_EVENT:
            logger.info("Shutdown event quit")
            self.quit()
        else:  # Perform clean-up tasks here
            logger.info("Performing clean-up...")
        return True

    def quit(self):
        logger.info('quit app')
        if getattr(self, '_mcp_server', None) is not None:
            self._mcp_server.stop()
        self.exit_event.set()
        if self._app:
            self._app.quit()
        if self._headless_app:
            self._headless_app.quit()

    def init_device_manager(self):
        if self.device_manager is None:
            from ok.device.DeviceManager import DeviceManager
            self.device_manager = DeviceManager(self.config,
                                                self.exit_event, self.global_config)
            og.device_manager = self.device_manager


def run_task(config, task=1, debug=False, exit_after=False):
    """
    Convenience entrypoint for scripts that only need to run one task.

    Example:
        from ok import run_task
        from src.config import config

        if __name__ == "__main__":
            run_task(config, task=1)
    """
    from ok.task.task import TriggerTask

    headless_config = dict(config)
    headless_config.pop("gui", None)
    headless_config["use_gui"] = False
    headless_config["debug"] = debug
    if isinstance(task, type) and issubclass(task, TriggerTask):
        headless_config["trigger_tasks"] = [[task.__module__, task.__name__]]
    elif isinstance(task, TriggerTask):
        headless_config["trigger_tasks"] = [[task.__class__.__module__, task.__class__.__name__]]
    runtime = OK(headless_config)
    try:
        return runtime.run_task(task, exit_after=exit_after)
    except Exception:
        # The task was not found or did not start, so wait_task never requested the exit that
        # stops the worker threads. They are not daemons and would keep the process alive.
        runtime.quit()
        raise


class BaseScene:
    def reset(self):
        pass


## globals.py
class OkGlobals:

    def __init__(self):
        super().__init__()
        self.app = None
        self.executor = None
        self.device_manager = None
        self.handler = None
        self.auth_uid = None
        self.auth_rd = None
        self.auth_expire = 0
        self.trial_expire = 0
        self.main_window = None
        self.my_app = None
        self.dpi_scaling = 1.0
        self.ok = None
        self.config = None
        self.task_manager = None
        self.app_path = get_path_relative_to_exe()
        self.use_dml = False
        self.global_config = None
        logger.info(f'app path {self.app_path}')

    def set_use_dml(self):
        # DirectML is no longer a setting: use it wherever Windows supports it (1903+).
        window_build_number_str = stdlib_platform.version().split(".")[-1]
        window_build_number = int(window_build_number_str) if window_build_number_str.isdigit() else 0
        use_dml = window_build_number >= 18362
        logger.info(f'use_dml result is {use_dml}')
        self.use_dml = use_dml

    def get_overlay_view(self):
        if self.app and hasattr(self.app, 'get_overlay_view'):
            return self.app.get_overlay_view()
        return None

    def get_trial_expire_util_str(self):
        # Convert the timestamp to a datetime object
        expire_date = datetime.fromtimestamp(self.trial_expire)

        # Format the datetime object to a string
        expire_date_str = expire_date.strftime('%Y-%m-%d %H:%M:%S')

        return expire_date_str

    def get_expire_util_str(self):
        # Convert the timestamp to a datetime object
        expire_date = datetime.fromtimestamp(self.auth_expire)

        # Format the datetime object to a string
        expire_date_str = expire_date.strftime('%Y-%m-%d %H:%M:%S')

        return expire_date_str

    def set_dpi_scaling(self, window):
        window_handle = window.windowHandle()
        screen = window_handle.screen()
        self.dpi_scaling = screen.devicePixelRatio()
        logger.debug('dpi_scaling: {}'.format(self.dpi_scaling))


og = OkGlobals()
