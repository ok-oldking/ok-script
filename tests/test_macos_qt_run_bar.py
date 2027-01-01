"""Import the ordinary Qt entry point without starting a GUI or global hotkey."""
import os
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS import and hotkey behavior')
def test_main_window_imports_and_no_windows_hotkey_is_exposed():
    source = """
from types import SimpleNamespace
from unittest.mock import Mock
from ok.ui.qt.MainWindow import MainWindow
from ok.ui.qt.shell.run_bar import RunBar
bar = SimpleNamespace(basic_options={'Start/Stop': 'F11'}, handler=SimpleNamespace(stop=Mock()))
assert RunBar.hotkey(bar) == ''
RunBar._release_hotkey(bar)
bar.handler.stop.assert_called_once()
"""
    result = subprocess.run([sys.executable, '-c', source], capture_output=True, text=True,
                            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
