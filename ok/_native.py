"""Resolve one native module for linked source trees and installed projects."""
import importlib
import importlib.machinery
import importlib.util
import logging
import os
from pathlib import Path
import sys
import threading


_NAME = "ok_script_native"
_BIN = Path(__file__).resolve().parent / "_bin"
_LOCK = threading.Lock()


def _local_binary():
    # Never try an untagged .pyd or a binary for a different interpreter.
    for suffix in importlib.machinery.EXTENSION_SUFFIXES:
        if suffix.startswith(".cp") and suffix.endswith(".pyd"):
            return _BIN / (_NAME + suffix)
    return None


def load_native():
    """Prefer a local build. Never load a second copy of the pybind11 types."""
    with _LOCK:
        if _NAME not in sys.modules:
            binary = _local_binary()
            if binary is not None and binary.is_file():
                try:
                    spec = importlib.util.spec_from_file_location(_NAME, binary)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                except (ImportError, OSError) as exc:
                    logging.getLogger(__name__).warning(
                        "Cannot load %s, trying installed native package: %s", binary, exc)
                else:
                    sys.modules[_NAME] = module
                    return module
        return importlib.import_module(_NAME)


try:
    native = None if os.environ.get("OK_NATIVE_DISABLE") == "1" else load_native()
except (ImportError, OSError):
    native = None


count_color = getattr(native, "count_color", None)
filter_matches = getattr(native, "filter_matches", None)
best_match = getattr(native, "best_match", None)
BitBltSession = getattr(native, "BitBltSession", None)
DesktopDuplication = getattr(native, "DesktopDuplication", None)
