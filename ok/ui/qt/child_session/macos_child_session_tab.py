"""Connection checks for a manually started, separate macOS session."""
import threading

from PySide6.QtCore import Signal, Qt
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from ok.ui.qt.kit.buttons import Button


class MacOSChildSessionTab(QWidget):
    checked = Signal(str)

    def __init__(self, config, manager, parent=None):
        super().__init__(parent)
        self.setObjectName("child_session_page")
        self.manager = manager
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(14)
        guide = QLabel(self.tr("Start OKChildAgent in the other signed-in macOS session. "
                               "Select ChildSession in the connection menu to use it."))
        guide.setWordWrap(True)
        layout.addWidget(guide)
        self.status = QLabel(self.tr("Connection not checked"))
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.check_button = Button(self.tr("Check agent and window"))
        layout.addWidget(self.check_button, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addStretch()
        self.checked.connect(self.show_status)
        self.check_button.clicked.connect(self.refresh)

    def refresh(self):
        self.check_button.setEnabled(False)
        self.status.setText(self.tr("Checking connection…"))
        threading.Thread(target=self._check, name="MacChildStatus", daemon=True).start()

    def _check(self):
        try:
            client = self.manager.child_session_client()
            client.call("ping")
            info = client.call("window_info")
            status = (self.tr("Ready") if info.get("foreground")
                      else self.tr("Bring the target window to the front in the other session"))
        except Exception as error:
            status = str(error)
        self.checked.emit(status)

    def show_status(self, status):
        self.status.setText(status)
        self.check_button.setEnabled(True)
