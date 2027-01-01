"""Qt selection for projects with both macOS and Windows targets."""
import os
import subprocess
import sys

import pytest


def test_mixed_project_uses_only_the_current_platform_tab():
    pytest.importorskip("PySide6")
    source = """
import sys
from unittest.mock import Mock
from PySide6.QtWidgets import QApplication
from ok.ui.qt import child_session
from ok.ui.qt.shell.connection import capture_options, interaction_options, device_label
app = QApplication([])
child_session.IS_MACOS = True
child_session.IS_WINDOWS = False
config = {'windows': {'exe': 'test.exe'}, 'macos': {'bundle_identifiers': ['org.example']},
          'child_session': {'socket_path': '/tmp/example.sock', 'agent_uid': 502}}
manager = Mock(child_session_config=config['child_session'])
page = child_session.child_session_page(config, manager)
assert type(page).__name__ == "MacOSChildSessionTab"
assert "ok.ui.qt.child_session.child_session_tab" not in sys.modules
assert "ok.ui.qt.child_session.rdp_view" not in sys.modules
manager.child_session_client.return_value.call.side_effect = PermissionError("Screen Recording required")
page._check()
assert page.status.text() == "Screen Recording required"
device = {'device': 'macos'}
manager.available_capture_methods.return_value = ['ScreenCaptureKit', 'ChildSession']
manager.get_preferred_capture.return_value = 'ChildSession'
manager.available_interaction_methods.return_value = ['ChildSession']
assert capture_options(manager, device)[1:] == (1, ['ScreenCaptureKit', 'ChildSession'])
assert interaction_options(manager, device)[2] == ['ChildSession']
assert device_label(device) == 'macOS'
child_session.IS_MACOS = False
assert child_session.child_session_page(config, manager) is None
"""
    subprocess.run([sys.executable, "-c", source], timeout=30, check=True,
                   env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
