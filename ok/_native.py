"""Optional accelerators. Older wheels can provide a subset of these entry points."""
import os

try:
    if os.environ.get("OK_NATIVE_DISABLE") == "1":
        native = None
    else:
        import ok_script_native as native
except ImportError:
    native = None


count_color = getattr(native, "count_color", None)
filter_matches = getattr(native, "filter_matches", None)
best_match = getattr(native, "best_match", None)
BitBltSession = getattr(native, "BitBltSession", None)
DesktopDuplication = getattr(native, "DesktopDuplication", None)
