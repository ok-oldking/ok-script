"""System notifications through an existing UI tray icon (any OS)."""


class TraySystemNotifier:
    """Adapt an existing UI tray icon to the shared notification manager."""

    def __init__(self, tray, information_icon, error_icon):
        self.tray = tray
        self.information_icon = information_icon
        self.error_icon = error_icon

    def show(self, title, message, error=False):
        self.tray.showMessage(
            title, message, self.error_icon if error else self.information_icon, 5000)
        return True

    def close(self):
        pass
