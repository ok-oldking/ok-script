"""WinRT bindings in ok.rotypes."""
import subprocess
import sys
import unittest
from pathlib import Path

# Runs in a subprocess because a regression crashes the interpreter. The argument names the call made on the second thread.
TWO_THREADS = '''
import ctypes, os, sys, time
from concurrent.futures import ThreadPoolExecutor
ctypes.windll.kernel32.SetErrorMode(0x8003)  # no crash dialog

def use_factory():
    from ok.rotypes.Windows.Graphics.Capture import IGraphicsCaptureItemInterop
    from ok.rotypes.roapi import GetActivationFactory
    GetActivationFactory('Windows.Graphics.Capture.GraphicsCaptureItem').astype(IGraphicsCaptureItemInterop)
    return 'worked'

def fail():
    raise RuntimeError('raised on purpose')

def on_a_new_thread(call):
    with ThreadPoolExecutor(1) as pool:  # leaving the block ends the thread
        return pool.submit(call).result()  # raises here what the call raised there

first = on_a_new_thread(use_factory)
time.sleep(2.5)  # COM unloads the DLL about a second after the last apartment is gone
second = on_a_new_thread(globals()[sys.argv[1]])
print('first call', first, 'second call', second, flush=True)
os._exit(0)
'''


@unittest.skipUnless(sys.platform == 'win32', 'WinRT is only available on Windows')
class TestActivationFactory(unittest.TestCase):
    def two_threads(self, second_call):
        result = subprocess.run([sys.executable, '-c', TWO_THREADS, second_call], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, timeout=60)
        return result.returncode, result.stdout.decode(errors='replace'), result.stderr.decode(errors='replace')

    def test_cached_factory_outlives_the_thread_that_created_it(self):
        code, said, errors = self.two_threads('use_factory')
        self.assertEqual(0, code, errors)
        self.assertIn('first call worked second call worked', said)

    def test_an_error_on_the_second_thread_is_not_taken_for_success(self):
        code, said, errors = self.two_threads('fail')
        self.assertNotEqual(0, code)
        self.assertIn('raised on purpose', said + errors)  # ok logs uncaught errors to stdout
        self.assertNotIn('second call', said)


if __name__ == '__main__':
    unittest.main()
