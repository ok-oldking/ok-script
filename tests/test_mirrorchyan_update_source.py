import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtWidgets import QApplication, QWidget

from ok.ui.qt.about import MirrorChyan
from tests.qt_helpers import wait

app = QApplication.instance() or QApplication([])


class FakePyappify:
    """The pyappify 1.0.25 update source API, in memory."""

    def __init__(self, sources=("github",), package_install=True, valid_cdks=("good",)):
        self.package_sources = list(sources)
        self.package_install = package_install
        self.valid_cdks = valid_cdks
        self.rid = ""
        self.source = None
        self.cdk = None
        self.checked = []

    def is_package_install(self):
        return self.package_install

    def get_update_sources(self):
        sources = list(self.package_sources)
        if self.rid and "mirrorchyan" not in sources:
            sources.append("mirrorchyan")
        return {"sources": sources, "selected": self.source or sources[0], "chosen": self.source is not None,
                "has_mirrorchyan_cdk": bool(self.cdk), "mirrorchyan_rid": self.rid or None}

    def set_mirrorchyan_rid(self, rid):
        self.rid = rid
        return self.get_update_sources()

    def set_update_source(self, source):
        self.source = source
        return self.get_update_sources()

    def set_mirrorchyan_cdk(self, cdk):
        self.cdk = cdk
        return self.get_update_sources()

    def check_mirrorchyan_cdk(self, cdk):
        self.checked.append(cdk)
        if cdk == "offline":
            raise RuntimeError("Cannot reach MirrorChyan")
        if cdk in self.valid_cdks:
            return {"valid": True, "code": 0, "message": "", "expires_at": 1900000000}
        return {"valid": False, "code": 7002, "message": "", "expires_at": None}


def wait_for(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        wait(10)


CONFIG = {"mirrorchyan_rid": "my-app", "mirrorchyan_source": "my-source"}


class TestSetup(unittest.TestCase):
    def test_config_rid_adds_mirrorchyan(self):
        pyappify = FakePyappify()
        info = MirrorChyan.setup_mirrorchyan(CONFIG, pyappify)
        self.assertEqual(pyappify.rid, "my-app")
        self.assertEqual(info["sources"], ["github", "mirrorchyan"])
        self.assertTrue(MirrorChyan.should_choose_source(info))

    def test_no_mirrorchyan_without_rid_or_package_install(self):
        self.assertIsNone(MirrorChyan.setup_mirrorchyan({}, FakePyappify()))
        self.assertIsNone(MirrorChyan.setup_mirrorchyan(CONFIG, FakePyappify(package_install=False)))

    def test_packaged_mirrorchyan_source_without_config(self):
        info = MirrorChyan.setup_mirrorchyan({}, FakePyappify(sources=("mirrorchyan", "github")))
        self.assertEqual(info["sources"], ["mirrorchyan", "github"])

    def test_older_pyappify_is_skipped(self):
        old = SimpleNamespace(is_package_install=lambda: True, get_update_sources=lambda: {})
        self.assertIsNone(MirrorChyan.setup_mirrorchyan(CONFIG, old))

    def test_no_choice_once_chosen_or_single_source(self):
        self.assertFalse(MirrorChyan.should_choose_source({"sources": ["github", "mirrorchyan"], "chosen": True}))
        self.assertFalse(MirrorChyan.should_choose_source({"sources": ["mirrorchyan"], "chosen": False}))

    def test_purchase_url(self):
        self.assertEqual(MirrorChyan.purchase_url(CONFIG, "my-app", "zh_CN"),
                         "https://mirrorchyan.com/zh/projects?rid=my-app&source=my-source")
        self.assertEqual(MirrorChyan.purchase_url({}, "my-app", "en_US"),
                         "https://mirrorchyan.com/en/projects?rid=my-app&source=ok-script")


class TestCard(unittest.TestCase):
    def make(self, pyappify):
        return MirrorChyan.MirrorChyanCard(CONFIG, pyappify, MirrorChyan.setup_mirrorchyan(CONFIG, pyappify))

    def test_valid_cdk_is_saved_and_mirrorchyan_preferred(self):
        pyappify = FakePyappify()
        card = self.make(pyappify)
        changes = []
        card.source_changed.connect(changes.append)
        card.cdk_edit.setText(" good ")
        card.save_cdk()
        wait_for(lambda: changes)
        self.assertEqual((pyappify.cdk, pyappify.source), ("good", "mirrorchyan"))
        self.assertEqual(card.selected_source(), "mirrorchyan")
        self.assertEqual(card.cdk_edit.text(), "")
        self.assertIn("2030", card.status_label.text())

    def test_invalid_cdk_is_not_saved(self):
        pyappify = FakePyappify()
        card = self.make(pyappify)
        card.cdk_edit.setText("bad")
        card.save_cdk()
        wait_for(lambda: not card.checker.busy)
        self.assertIsNone(pyappify.cdk)
        self.assertEqual(card.status_label.text(), "The CD-KEY is invalid.")
        self.assertTrue(card.save_button.isEnabled())

    def test_unreachable_mirrorchyan_is_reported(self):
        pyappify = FakePyappify()
        card = self.make(pyappify)
        card.cdk_edit.setText("offline")
        card.save_cdk()
        wait_for(lambda: not card.checker.busy)
        self.assertIn("Cannot reach MirrorChyan", card.status_label.text())

    def test_selecting_a_source_saves_it(self):
        pyappify = FakePyappify()
        card = self.make(pyappify)
        card.source_combo.setCurrentIndex(1)
        self.assertEqual(pyappify.source, "mirrorchyan")


class TestDialog(unittest.TestCase):
    def setUp(self):
        self.window = QWidget()
        self.window.resize(800, 600)
        self.window.show()
        self.pyappify = FakePyappify()
        self.info = MirrorChyan.setup_mirrorchyan(CONFIG, self.pyappify)
        self.dialog = MirrorChyan.UpdateSourceDialog(self.window, CONFIG, self.pyappify, self.info)
        self.dialog.open()

    def tearDown(self):
        self.dialog.deleteLater()
        self.window.deleteLater()

    def test_choosing_github(self):
        self.assertFalse(self.dialog.cancel_button.isVisible())
        self.assertEqual(self.dialog.selected_source(), "github")
        self.assertFalse(self.dialog.cdk_edit.isEnabled())
        self.dialog.accept()
        self.assertEqual(self.pyappify.source, "github")
        self.assertTrue(self.dialog.result())

    def test_mirrorchyan_needs_a_valid_cdk(self):
        self.dialog.buttons["mirrorchyan"].setChecked(True)
        self.assertTrue(self.dialog.cdk_edit.isEnabled())
        self.dialog.accept()
        self.assertTrue(self.dialog.isVisible())
        self.assertIsNone(self.pyappify.source)
        self.dialog.cdk_edit.setText("bad")
        self.dialog.accept()
        wait_for(lambda: not self.dialog.checker.busy)
        self.assertTrue(self.dialog.isVisible())
        self.assertIsNone(self.pyappify.cdk)
        self.dialog.cdk_edit.setText("good")
        self.dialog.accept()
        wait_for(lambda: not self.dialog.isVisible())
        self.assertEqual((self.pyappify.source, self.pyappify.cdk), ("mirrorchyan", "good"))
        self.assertTrue(self.dialog.result())


if __name__ == "__main__":
    unittest.main()
