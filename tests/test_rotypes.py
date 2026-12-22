"""WinRT bindings in ok.rotypes."""
import subprocess
import sys
import unittest
from pathlib import Path

# Runs in a subprocess because a regression crashes the interpreter.
TWO_THREADS = '''
import ctypes, os, threading, time
ctypes.windll.kernel32.SetErrorMode(0x8003)  # no crash dialog

def use_factory():
    from ok.rotypes.Windows.Graphics.Capture import IGraphicsCaptureItemInterop
    from ok.rotypes.roapi import GetActivationFactory
    GetActivationFactory('Windows.Graphics.Capture.GraphicsCaptureItem').astype(IGraphicsCaptureItemInterop)

def run_in_thread():
    thread = threading.Thread(target=use_factory)
    thread.start()
    thread.join()

run_in_thread()
time.sleep(2.5)  # COM unloads the DLL about a second after the last apartment is gone
run_in_thread()
os._exit(0)
'''


@unittest.skipUnless(sys.platform == 'win32', 'WinRT is only available on Windows')
class TestActivationFactory(unittest.TestCase):
    def test_cached_factory_outlives_the_thread_that_created_it(self):
        result = subprocess.run([sys.executable, '-c', TWO_THREADS], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, timeout=60)
        self.assertEqual(0, result.returncode, result.stderr.decode(errors='replace'))


if __name__ == '__main__':
    unittest.main()
