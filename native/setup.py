from pybind11.setup_helpers import Pybind11Extension
from setuptools import setup


def extension(*, bundled=False):
    """Share one extension definition between the local helper and release wheels."""
    prefix = "native/" if bundled else ""
    return Pybind11Extension(
        "ok._bin.ok_script_native" if bundled else "ok_script_native",
        [prefix + name for name in ("wgc.cpp", "vision.cpp", "desktop.cpp")],
        depends=[prefix + name for name in ("pack.h", "recognition.h")],
        libraries=["windowsapp", "d3d11", "d3dcompiler", "dxgi", "gdi32", "user32"],
        # The constexpr std::mutex constructor needs msvcp140.dll 14.40 or newer. With an older
        # runtime on the machine, importing the module is an access violation (ok-wuthering-waves#1948).
        define_macros=[("_DISABLE_CONSTEXPR_MUTEX_CONSTRUCTOR", None)],
        cxx_std=20,
    )


if __name__ == "__main__":
    setup(packages=[], ext_modules=[extension()])
