"""MirrorChyan as an update source: the CD-KEY card on the About page and the
first-run choice of update source.

Both only appear in installs updated from update packages (no git or pip),
where pyappify downloads from GitHub, an HTTP server or MirrorChyan. The app
names its MirrorChyan resource with the optional ``mirrorchyan_rid`` config;
``mirrorchyan_source`` sets the ``source`` of the CD-KEY purchase link.
"""

import threading
import time
import urllib.parse

from PySide6.QtCore import QObject, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QLineEdit, QRadioButton, QVBoxLayout, QWidget

from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.theme import theme
from ok.ui.qt.util.pyappify_startup import is_pyappify_disabled
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

MIRRORCHYAN = "mirrorchyan"
DEFAULT_PURCHASE_SOURCE = "ok-script"
_REQUIRED_API = ("is_package_install", "get_update_sources", "set_mirrorchyan_rid", "check_mirrorchyan_cdk",
                 "set_mirrorchyan_cdk", "set_update_source")


def mirrorchyan_rid(config):
    rid = (config or {}).get("mirrorchyan_rid")
    return rid.strip() if isinstance(rid, str) else ""


def purchase_url(config, rid, language=None):
    """MirrorChyan's page to buy a CD-KEY for ``rid``, with ``source`` telling where the buyer came from."""
    source = (config or {}).get("mirrorchyan_source") or DEFAULT_PURCHASE_SOURCE
    page = "zh" if not language or str(language).lower().startswith("zh") else "en"
    return "https://mirrorchyan.com/{}/projects?{}".format(page, urllib.parse.urlencode({"rid": rid, "source": source}))


def setup_mirrorchyan(config, pyappify_module):
    """Pass the config's rid to pyappify and return its update sources when
    this install can update from MirrorChyan, else None."""
    if is_pyappify_disabled() or pyappify_module is None:
        return None
    missing = [name for name in _REQUIRED_API if not callable(getattr(pyappify_module, name, None))]
    if missing:
        if mirrorchyan_rid(config):
            logger.warning(f"mirrorchyan_rid is set but pyappify lacks {missing}; needs pyappify 1.0.25 or newer")
        return None
    try:
        if not pyappify_module.is_package_install():
            return None
        # The config is the truth: an rid removed from it is removed from the settings too.
        info = pyappify_module.set_mirrorchyan_rid(mirrorchyan_rid(config))
    except Exception as error:
        logger.error(f"reading the update sources failed: {error}", error)
        return None
    if not isinstance(info, dict) or MIRRORCHYAN not in (info.get("sources") or []):
        return None
    return info


def _ui_language():
    try:
        from ok.ui.qt.common.config import cfg

        return cfg.language.value.name()
    except Exception:
        return None


class CdkChecker(QObject):
    """Checks a CD-KEY with MirrorChyan off the GUI thread; ``finished`` gets
    ``(True, result)`` or ``(False, error message)`` on the GUI thread."""

    finished = Signal(object)

    def __init__(self, pyappify_module, parent=None):
        super().__init__(parent)
        self.pyappify_module = pyappify_module
        self.busy = False

    def start(self, cdk):
        if self.busy:
            return
        self.busy = True

        def run():
            try:
                outcome = (True, self.pyappify_module.check_mirrorchyan_cdk(cdk))
            except Exception as error:
                outcome = (False, str(error))
            # Never log the CD-KEY itself.
            logger.info(f"MirrorChyan CD-KEY check: {outcome[1] if not outcome[0] else outcome[1].get('code')}")
            self.finished.emit(outcome)

        threading.Thread(target=run, daemon=True, name="mirrorchyan-cdk").start()

    def done(self):
        self.busy = False


def _source_label(widget, source):
    return {
        MIRRORCHYAN: widget.tr("MirrorChyan"),
        "github": "GitHub",
        "http": widget.tr("Download server"),
    }.get(source, source)


def _rejection_text(widget, result):
    messages = {
        7001: widget.tr("The CD-KEY has expired."),
        7002: widget.tr("The CD-KEY is invalid."),
        7003: widget.tr("The CD-KEY has reached today's download limit."),
        7004: widget.tr("The CD-KEY is not for this app."),
        7005: widget.tr("The CD-KEY is blocked."),
    }
    code = result.get("code")
    return messages.get(code) or widget.tr("MirrorChyan did not accept the CD-KEY (code {code}).").format(code=code)


def _valid_text(widget, result):
    expires = result.get("expires_at")
    if expires:
        return widget.tr("CD-KEY saved, valid until {date}.").format(
            date=time.strftime("%Y-%m-%d", time.localtime(expires)))
    return widget.tr("CD-KEY saved.")


def _show_message(label, text, error):
    label.setText(text)
    label.setStyleSheet(f"color: {theme.color('danger').name()};" if error else "")
    label.setVisible(bool(text))


def _cdk_edit(owner, parent):
    edit = QLineEdit(parent)
    edit.setEchoMode(QLineEdit.EchoMode.Password)
    edit.setPlaceholderText(owner.tr("MirrorChyan CD-KEY"))
    edit.setMinimumWidth(220)
    return edit


def _buy_button(owner, parent, config, rid):
    button = Button(owner.tr("Buy CD-KEY"), "link", "subtle", parent=parent)
    button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(purchase_url(config, rid, _ui_language()))))
    return button


class MirrorChyanCard(QWidget):
    """Update source picker and MirrorChyan CD-KEY input for the About page."""

    source_changed = Signal(str)

    def __init__(self, config, pyappify_module, info, parent=None):
        super().__init__(parent)
        self.config = config
        self.pyappify_module = pyappify_module
        self.info = info
        self.checker = CdkChecker(pyappify_module, self)
        self.checker.finished.connect(self._apply_check)

        self.source_label = Label(self.tr("Download updates from"), "secondary", self)
        self.source_combo = ComboBox(parent=self)
        self.source_combo.currentIndexChanged.connect(self._source_selected)

        self.cdk_edit = _cdk_edit(self, self)
        self.cdk_edit.returnPressed.connect(self.save_cdk)
        self.save_button = Button(self.tr("Save"), "check", "primary", parent=self)
        self.save_button.clicked.connect(self.save_cdk)
        self.buy_button = _buy_button(self, self, config, info.get("mirrorchyan_rid"))
        self.status_label = Label("", "secondary", self, word_wrap=True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)

        source_row = QHBoxLayout()
        source_row.setSpacing(10)
        source_row.addWidget(self.source_label)
        source_row.addWidget(self.source_combo)
        source_row.addStretch(1)
        cdk_row = QHBoxLayout()
        cdk_row.setSpacing(10)
        cdk_row.addWidget(self.cdk_edit, 1)
        cdk_row.addWidget(self.save_button)
        cdk_row.addWidget(self.buy_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addLayout(source_row)
        layout.addLayout(cdk_row)
        layout.addWidget(self.status_label)
        self.refresh(info)
        theme.install(self)

    def refresh(self, info=None):
        """Show ``info`` (pyappify.get_update_sources()), read afresh when None."""
        if info is None:
            try:
                info = self.pyappify_module.get_update_sources()
            except Exception as error:
                logger.error(f"get_update_sources failed: {error}", error)
                return
        self.info = info
        sources = list(info.get("sources") or [])
        self.source_combo.blockSignals(True)
        self.source_combo.clear()
        for source in sources:
            self.source_combo.addItem(_source_label(self, source), source)
        if info.get("selected") in sources:
            self.source_combo.setCurrentIndex(sources.index(info["selected"]))
        self.source_combo.blockSignals(False)
        self.cdk_edit.setPlaceholderText(
            self.tr("A CD-KEY is saved; enter another to replace it") if info.get("has_mirrorchyan_cdk")
            else self.tr("MirrorChyan CD-KEY"))
        self._show_source_hint()

    def selected_source(self):
        return self.source_combo.currentData()

    def _show_source_hint(self):
        if self.selected_source() == MIRRORCHYAN and not self.info.get("has_mirrorchyan_cdk"):
            self._set_status(self.tr("MirrorChyan needs a CD-KEY to download updates; "
                                     "without one, updates download from the next source."))
        elif self.info.get("has_mirrorchyan_cdk"):
            self._set_status(self.tr("A MirrorChyan CD-KEY is saved."))
        else:
            self._set_status("")

    def _source_selected(self, _index):
        source = self.selected_source()
        if not source:
            return
        try:
            self.info = self.pyappify_module.set_update_source(source)
        except Exception as error:
            logger.error(f"set_update_source({source!r}) failed: {error}", error)
            self._set_status(str(error), error=True)
            return
        self._show_source_hint()
        self.source_changed.emit(source)

    def save_cdk(self):
        cdk = self.cdk_edit.text().strip()
        if not cdk or self.checker.busy:
            return
        self.save_button.setEnabled(False)
        self.cdk_edit.setEnabled(False)
        self._set_status(self.tr("Checking the CD-KEY…"))
        self.checker.start(cdk)

    def _apply_check(self, outcome):
        self.checker.done()
        self.save_button.setEnabled(True)
        self.cdk_edit.setEnabled(True)
        successful, value = outcome
        if not successful:
            self._set_status(self.tr("Could not reach MirrorChyan: {error}").format(error=value), error=True)
            return
        if not value.get("valid"):
            self._set_status(_rejection_text(self, value), error=True)
            return
        try:
            self.pyappify_module.set_mirrorchyan_cdk(self.cdk_edit.text().strip())
            info = self.pyappify_module.set_update_source(MIRRORCHYAN)
        except Exception as error:
            logger.error(f"saving the MirrorChyan CD-KEY failed: {error}", error)
            self._set_status(str(error), error=True)
            return
        self.cdk_edit.clear()
        self.refresh(info)
        self._set_status(_valid_text(self, value))
        self.source_changed.emit(MIRRORCHYAN)

    def _set_status(self, text, error=False):
        _show_message(self.status_label, text, error)


class UpdateSourceDialog(Dialog):
    """First-run choice between MirrorChyan and the app's other update source."""

    def __init__(self, parent, config, pyappify_module, info):
        super().__init__(parent, self._tr("Choose the update source"),
                         self._tr("Where should updates be downloaded from? You can change this later on the About page."),
                         ok_text=self._tr("Confirm"), width=480)
        self.set_cancel_visible(False)
        self.config = config
        self.pyappify_module = pyappify_module
        self.checker = CdkChecker(pyappify_module, self)
        self.checker.finished.connect(self._apply_check)
        self.group = QButtonGroup(self)
        self.buttons = {}
        sources = list(info.get("sources") or [])
        for source in sources:
            button = QRadioButton(_source_label(self, source), self.panel)
            self.group.addButton(button)
            self.buttons[source] = button
            self.body.addWidget(button)
            if source == MIRRORCHYAN:
                self.mirrorchyan_box = QWidget(self.panel)
                box = QVBoxLayout(self.mirrorchyan_box)
                box.setContentsMargins(26, 0, 0, 4)
                box.setSpacing(8)
                box.addWidget(Label(self.tr("Fast downloads, needs a CD-KEY."), "secondary", self.mirrorchyan_box,
                                    word_wrap=True))
                row = QHBoxLayout()
                row.setSpacing(8)
                self.cdk_edit = _cdk_edit(self, self.mirrorchyan_box)
                self.cdk_edit.returnPressed.connect(self.accept)
                row.addWidget(self.cdk_edit, 1)
                row.addWidget(_buy_button(self, self.mirrorchyan_box, config, info.get("mirrorchyan_rid")))
                box.addLayout(row)
                self.body.addWidget(self.mirrorchyan_box)
                button.toggled.connect(self._mirrorchyan_toggled)
            elif source == "github":
                hint = Label(self.tr("Free, may be slow or unreachable in some regions."), "secondary", self.panel,
                             word_wrap=True)
                hint.setContentsMargins(26, 0, 0, 4)
                self.body.addWidget(hint)
        self.error_label = Label("", "secondary", self.panel, word_wrap=True)
        self.error_label.hide()
        self.body.addWidget(self.error_label)
        selected = info.get("selected") if info.get("selected") in sources else sources[0]
        self.buttons[selected].setChecked(True)
        self._mirrorchyan_toggled(selected == MIRRORCHYAN)

    def _tr(self, text):
        from PySide6.QtCore import QCoreApplication

        return QCoreApplication.translate("UpdateSourceDialog", text)

    def selected_source(self):
        return next((source for source, button in self.buttons.items() if button.isChecked()), None)

    def _mirrorchyan_toggled(self, checked):
        self.cdk_edit.setEnabled(checked)
        if checked:
            QTimer.singleShot(0, self.cdk_edit.setFocus)

    def accept(self):
        if self.checker.busy:
            return
        source = self.selected_source()
        if source != MIRRORCHYAN:
            self._save(source)
            return
        cdk = self.cdk_edit.text().strip()
        if not cdk:
            self._show_error(self.tr("Enter a CD-KEY, or choose another source."))
            return
        self.ok_button.setEnabled(False)
        self._show_error(self.tr("Checking the CD-KEY…"), error=False)
        self.checker.start(cdk)

    def _apply_check(self, outcome):
        self.checker.done()
        self.ok_button.setEnabled(True)
        successful, value = outcome
        if not successful:
            self._show_error(self.tr("Could not reach MirrorChyan: {error}").format(error=value))
        elif not value.get("valid"):
            self._show_error(_rejection_text(self, value))
        else:
            self._save(MIRRORCHYAN, self.cdk_edit.text().strip())

    def _save(self, source, cdk=None):
        try:
            if cdk:
                self.pyappify_module.set_mirrorchyan_cdk(cdk)
            self.pyappify_module.set_update_source(source)
        except Exception as error:
            logger.error(f"saving the update source {source!r} failed: {error}", error)
            self._show_error(str(error))
            return
        logger.info(f"update source chosen: {source}")
        self._finish(True, "ok")

    def _show_error(self, text, error=True):
        _show_message(self.error_label, text, error)
        self._fit()


def should_choose_source(info):
    """Whether to ask for the update source: MirrorChyan and another source, and no choice made yet."""
    return bool(info) and not info.get("chosen", True) and len(info.get("sources") or []) >= 2
