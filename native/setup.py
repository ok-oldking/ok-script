from pybind11.setup_helpers import Pybind11Extension
from setuptools import setup

setup(
    packages=[],
    ext_modules=[Pybind11Extension(
        "ok_script_native", ["wgc.cpp", "vision.cpp", "desktop.cpp", "ocr.cpp"], depends=["pack.h", "recognition.h"],
        libraries=["windowsapp", "d3d11", "d3dcompiler", "dxgi", "gdi32", "user32"],
        cxx_std=20,
    )],
)
