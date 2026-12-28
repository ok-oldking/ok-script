"""Operating system detection shared by the platform-neutral core.

Platform-specific code (Win32 capture, PostMessage input, Windows notifications,
and later macOS, Linux or Android back ends) must not be imported at module level
by the core. Gate those imports with the flags here, or import them inside the
function that needs them, so ``import ok`` and task execution keep working on
every operating system.
"""

import sys

WINDOWS = "windows"
MACOS = "macos"
LINUX = "linux"
ANDROID = "android"
IOS = "ios"


def _detect() -> str:
    platform = sys.platform
    if platform == "win32":
        return WINDOWS
    if platform == "darwin":
        return MACOS
    # Python 3.13+ reports "android"/"ios"; older embedded builds (Chaquopy,
    # python-for-android) report "linux" but expose the Android API level.
    if platform == "android" or hasattr(sys, "getandroidapilevel"):
        return ANDROID
    if platform == "ios":
        return IOS
    return LINUX


CURRENT_OS = _detect()
IS_WINDOWS = CURRENT_OS == WINDOWS
IS_MACOS = CURRENT_OS == MACOS
IS_LINUX = CURRENT_OS == LINUX
IS_ANDROID = CURRENT_OS == ANDROID


class PlatformNotSupportedError(NotImplementedError):
    """Raised when a feature is used on an operating system it does not support."""

    def __init__(self, feature: str, supported=(WINDOWS,)):
        self.feature = feature
        self.supported = tuple(supported)
        super().__init__(
            f"{feature} is not supported on {CURRENT_OS}; supported: {', '.join(self.supported)}"
        )


def require_os(feature: str, *supported: str) -> None:
    """Raise PlatformNotSupportedError unless the current OS is one of ``supported``."""
    supported = supported or (WINDOWS,)
    if CURRENT_OS not in supported:
        raise PlatformNotSupportedError(feature, supported)


def unsupported_class(name: str, feature: str = None, supported=(WINDOWS,)):
    """Return a stand-in class for one that is not available on this OS.

    ``isinstance(obj, Placeholder)`` stays valid and is always False; creating
    an instance raises PlatformNotSupportedError.
    """

    def __init__(self, *args, **kwargs):
        raise PlatformNotSupportedError(feature or name, supported)

    return type(name, (), {'__init__': __init__, '__doc__': f'{name} is not available on {CURRENT_OS}.'})


def unsupported_function(name: str, feature: str = None, supported=(WINDOWS,)):
    """Return a stand-in function that raises PlatformNotSupportedError when called."""

    def unsupported(*args, **kwargs):
        raise PlatformNotSupportedError(feature or name, supported)

    unsupported.__name__ = name
    return unsupported
