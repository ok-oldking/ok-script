"""Explicit, per-login consent for optional Windows startup isolation."""
from queue import SimpleQueue
from time import monotonic

from PySide6.QtCore import QCoreApplication, QThreadPool, QTimer, Qt
from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem

from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import SettingRow
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.feedback import show_toast
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.switch import Switch


def _tr(text):
    return QCoreApplication.translate('StartupIsolation', text)


def add_settings(tab):
    from ok.child_session import lifecycle
    expand = Button(_tr('Advanced'), size='small', parent=tab)
    expand.setCheckable(True)
    header = tab.settings_group.add_row(SettingRow(_tr('Startup isolation'), '', expand))
    header.description_label.show()
    switch = Switch(tab.settings.get('isolate_startup') is True, tab)
    option = tab.settings_group.add_row(SettingRow(
        _tr('Isolate selected items before login'),
        _tr('Temporarily disable the selected entries for this Windows account until sign-out.'), switch))
    manage = Button(_tr('Manage'), size='small', parent=tab)
    plan = tab.settings_group.add_row(SettingRow(
        _tr('Startup items'), _tr('Saving a selection does not turn isolation on.'), manage))

    def status():
        pending = lifecycle.pending()
        switch.setEnabled(not pending and not tab._preparing)
        if pending:
            text = _tr('Backup pending. Check Manage after sign-out.')
        elif switch.isChecked():
            text = _tr('On · {count} selected').format(count=len(tab.settings.get('startup_items') or []))
        else:
            text = _tr('Off')
        header.description_label.setText(text)

    def toggle(on):
        tab.settings['isolate_startup'] = on
        status()

    def edit():
        if not tab._preparing and not tab._starting:
            _manage(tab)
            status()

    option.hide()
    plan.hide()
    expand.toggled.connect(option.setVisible)
    expand.toggled.connect(plan.setVisible)
    manage.clicked.connect(edit)
    switch.toggled.connect(toggle)
    tab.timer.timeout.connect(status)
    status()
    if lifecycle.pending():
        try:
            lifecycle.recover()
        except OSError:
            show_toast(tab, _tr('Could not start recovery.'), tone='danger')


def _manage(tab):
    from ok.child_session import lifecycle, startup_entries
    dialog = Dialog(tab, _tr('Startup items'), ok_text=_tr('Save selection'), width=720)
    dialog.ok_button.setEnabled(False)
    message = Label(_tr('Reading startup items…'), 'secondary', dialog, word_wrap=True)
    dialog.body.addWidget(message)
    unresolved = Label('', 'secondary', dialog, word_wrap=True)
    unresolved.setTextFormat(Qt.PlainText)
    unresolved.hide()
    dialog.body.addWidget(unresolved)
    tree = QTreeWidget(dialog)
    tree.setHeaderLabels([_tr('Source'), _tr('Entry'), _tr('Program')])
    tree.setRootIsDecorated(False)
    tree.setColumnWidth(1, 320)
    tree.setMinimumHeight(180)
    dialog.body.addWidget(tree)
    restore = Button(_tr('Retry recovery after sign-out'), parent=dialog)
    dialog.body.addWidget(restore)
    sources = {'Run': _tr('Registry'), 'Startup': _tr('Startup folder'),
               'Task': _tr('Logon task'), 'MSIX': _tr('Packaged app')}
    saved = tab.settings.get('startup_items') or []
    items = []
    results = SimpleQueue()
    timer = QTimer(dialog)
    recovery = None
    last_backup = None

    def scan():
        try:
            data, errors = startup_entries.scan(startup_entries.SOURCES)
            results.put((sorted(data), errors))
        except Exception:
            results.put(([], list(startup_entries.SOURCES)))

    def retry():
        nonlocal recovery
        try:
            recovery = lifecycle.recover()
        except OSError:
            show_toast(tab, _tr('Could not start recovery.'), tone='danger')

    def update():
        nonlocal last_backup
        if not results.empty():
            rows, errors = results.get()
            for row in rows:
                item = QTreeWidgetItem(tree, [sources[row[0]], row[1], row[2]])
                item.setToolTip(1, row[1])
                item.setCheckState(0, Qt.Checked if list(row) in saved else Qt.Unchecked)
                items.append((item, row))
            if errors:
                message.setText(_tr('Incomplete inventory. Cannot save: {sources}').format(
                    sources=', '.join(sources[key] for key in errors)))
            else:
                message.setText(_tr('Only eligible entries are shown. Saving drops missing or changed entries.'))
                tree.setProperty('complete', True)
        pending = lifecycle.pending()
        if pending:
            try:
                stamp = lifecycle.backup_stamp()
                if stamp != last_backup:
                    names = lifecycle.unconfirmed_runs()
                    unresolved.setText(_tr('Run entries to verify') + '\n' +
                                       '\n'.join(f'{name} ({exe})' for name, exe in names))
                    unresolved.setVisible(bool(names))
                    last_backup = stamp
            except Exception:
                unresolved.setText(_tr('Could not read the recovery backup.'))
                unresolved.show()
                last_backup = None
        else:
            unresolved.hide()
            last_backup = None
        restore.setVisible(pending)
        restore.setEnabled(recovery is None or recovery.poll() is not None)
        dialog.ok_button.setEnabled(not pending and bool(tree.property('complete')))

    restore.clicked.connect(retry)
    timer.timeout.connect(update)
    update()
    timer.start(300)
    QThreadPool.globalInstance().start(scan)
    try:
        if dialog.exec() and not lifecycle.pending() and tree.property('complete'):
            tab.settings['startup_items'] = [list(row) for item, row in items if item.checkState(0) == Qt.Checked]
    finally:
        timer.stop()
        dialog.deleteLater()


def prepare(tab):
    """Return False on cancellation. Do not start RDP until the worker is ready."""
    from ok.child_session import lifecycle
    rows = tab.settings.get('startup_items')
    if tab.settings.get('isolate_startup') is not True or not rows:
        return True
    consent = Dialog(tab, _tr('Temporarily disable startup items?'),
                     _tr('This also affects other logins to the same account. Restore after sign-out.')
                     + '\n\n' + '\n'.join(f'{kind}: {name} ({exe})' for kind, name, exe, _ in rows),
                     ok_text=_tr('Disable and connect'), scroll_message=True)
    consent.message_label.setTextFormat(Qt.PlainText)
    try:
        if not consent.exec():
            return False
    finally:
        consent.deleteLater()
    if tab._disposed or tab.settings.get('isolate_startup') is not True:
        return False
    worker = lifecycle.StartupIsolation(rows)
    dialog = Dialog(tab, _tr('Preparing startup isolation…'))
    dialog.ok_button.setEnabled(False)
    dialog.ok_button.hide()
    timer = QTimer(dialog)
    deadline = monotonic() + 45
    failed = False

    def poll():
        nonlocal failed
        try:
            if worker.ready():
                dialog.accept()
            elif monotonic() >= deadline:
                raise TimeoutError()
        except Exception:
            failed = True
            dialog.reject()

    timer.timeout.connect(poll)
    try:
        worker.prepare()
        timer.start(150)
        accepted = dialog.exec()
        if failed:
            raise RuntimeError('Startup isolation failed')
        if not accepted or tab._disposed or tab.settings.get('isolate_startup') is not True:
            return False
        if worker.rows != tab.settings.get('startup_items') or not worker.ready():
            raise RuntimeError('Startup selection changed')
        tab._isolation = worker
        return True
    finally:
        timer.stop()
        dialog.deleteLater()
        if tab._isolation is not worker:
            worker.release()
