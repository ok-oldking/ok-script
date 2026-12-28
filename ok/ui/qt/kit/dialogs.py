from PySide6.QtCore import QEvent, QEventLoop, QSize, Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.theme import theme


class DialogPanel(QFrame):
    """The card that holds a dialog's content."""


class _MessageScrollArea(QScrollArea):
    def __init__(self, label: Label, parent: QWidget):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.setWidget(label)
        label.setAutoFillBackground(False)

    def sizeHint(self) -> QSize:
        return self.widget().sizeHint()

    def minimumSizeHint(self) -> QSize:
        return QSize(0, 0)


class Dialog(QWidget):
    """A modal dialog drawn inside its window over a dimmed backdrop.

    Put custom content in :attr:`body`. :meth:`exec` blocks until the dialog
    is accepted (OK, Enter) or rejected (Cancel, Esc, backdrop click) and
    returns ``True`` when accepted.

    With ``min_width`` set, Qt chooses the width within the configured bounds.
    With ``scroll_message`` enabled, only the message scrolls when space runs out.
    """

    accepted = Signal()
    rejected = Signal()

    def __init__(self, parent: QWidget, title: str, message: str = None, ok_text: str = None,
                 cancel_text: str = None, danger: bool = False, width: int = 440, min_width: int = None,
                 *, scroll_message: bool = False):
        window = parent.window()
        super().__init__(window)
        self._result = False
        self._loop = None
        self._width = width
        self._min_width = min_width
        # Key of the button that closed the dialog: "ok", "cancel" or an add_button key.
        self.choice = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self.panel = DialogPanel(self)
        if min_width is None:
            self.panel.setFixedWidth(width)
        self.title_label = Label(title, "subtitle", self.panel, word_wrap=True)
        self.title_label.setObjectName("dialogTitle")
        self.title_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.message_label = Label(message or "", "secondary", self.panel, word_wrap=True)
        self.message_label.setObjectName("dialogMessage")
        self.message_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.message_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self._message_scroll = _MessageScrollArea(self.message_label, self.panel) if scroll_message else None
        self.message_label.setVisible(bool(message))
        if self._message_scroll is not None:
            self._message_scroll.setVisible(bool(message))
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 4, 0, 0)
        self.body.setSpacing(10)

        self.cancel_button = Button(cancel_text or self.tr("Cancel"))
        self.ok_button = Button(ok_text or self.tr("OK"), variant="danger" if danger else "primary")
        self.cancel_button.clicked.connect(self.reject)
        self.ok_button.clicked.connect(self.accept)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.ok_button)
        self._buttons = buttons

        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(self.title_label)
        layout.addWidget(self._message_scroll if scroll_message else self.message_label)
        layout.addLayout(self.body)
        layout.addSpacing(4)
        layout.addLayout(buttons)

        window.installEventFilter(self)
        theme.install(self)
        self.hide()

    def set_cancel_visible(self, visible: bool) -> None:
        self.cancel_button.setVisible(visible)

    def add_button(self, key: str, text: str, variant: str = "secondary") -> Button:
        """Add a button left of Cancel; clicking it rejects with ``choice == key``."""

        button = Button(text, variant=variant, parent=self.panel)
        button.clicked.connect(lambda: self._finish(False, key))
        self._buttons.insertWidget(1, button)
        return button

    def validate(self) -> bool:
        """Override to keep the dialog open when its input is not acceptable."""
        return True

    def result(self) -> bool:
        return self._result

    def open(self) -> None:
        self._result = False
        self.choice = None
        self._fit()
        self.show()
        self.raise_()
        self.ok_button.setFocus()

    def exec(self) -> bool:
        self.open()
        self._loop = QEventLoop(self)
        self._loop.exec()
        self._loop = None
        return self._result

    def accept(self) -> None:
        if self.validate():
            self._finish(True, "ok")

    def reject(self) -> None:
        self._finish(False, "cancel")

    def _finish(self, result: bool, choice: str = None) -> None:
        if not self.isVisible() and self._loop is None:
            return
        self._result = result
        self.choice = choice
        self.hide()
        (self.accepted if result else self.rejected).emit()
        if self._loop is not None:
            self._loop.quit()

    def _fit(self) -> None:
        self.setGeometry(self.parentWidget().rect())
        margin = 24
        max_width = min(self._width, max(320, self.width() - 2 * margin))
        if self._min_width is None:
            self.panel.setFixedWidth(max_width)
        else:
            self.panel.setMinimumWidth(min(self._min_width, max_width))
            self.panel.setMaximumWidth(max_width)
        if self._message_scroll is not None:
            has_message = not self.message_label.isHidden()
            self._message_scroll.setVisible(has_message)
            if has_message:
                # Measure the rest of the panel before assigning space to the message.
                self._message_scroll.setMaximumHeight(0)
                self.panel.adjustSize()
                self._message_scroll.setMaximumHeight(max(0, self.height() - 2 * margin - self.panel.height()))
        self.panel.adjustSize()
        self.panel.move((self.width() - self.panel.width()) // 2, max(margin, (self.height() - self.panel.height()) // 2))

    def eventFilter(self, watched, event) -> bool:
        if watched is self.parentWidget() and event.type() == QEvent.Type.Resize and self.isVisible():
            self._fit()
        return False

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            if self.cancel_button.isVisible():
                self.reject()
            else:
                self.accept()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            # A disabled OK means the dialog is not ready to be accepted.
            if self.ok_button.isEnabled():
                self.accept()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if not self.panel.geometry().contains(event.position().toPoint()) and self.cancel_button.isVisible():
            self.reject()
        super().mousePressEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), theme.color("scrim"))


def confirm(parent: QWidget, title: str, message: str = None, ok_text: str = None, danger: bool = False) -> bool:
    """Ask a yes/no question in ``parent``'s window and wait for the answer."""

    dialog = Dialog(parent, title, message, ok_text=ok_text, danger=danger)
    try:
        return dialog.exec()
    finally:
        dialog.deleteLater()
