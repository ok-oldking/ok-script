from ok.notification.manager import NotificationManager
from ok.notification.tray import TraySystemNotifier
from ok.util.os_support import IS_WINDOWS

__all__ = ['NotificationManager', 'TraySystemNotifier']

if IS_WINDOWS:
    from ok.notification.system import WindowsSystemNotifier
    __all__.append('WindowsSystemNotifier')
