"""Exercise native selection without loading fake DLLs into the test runner."""
import sys
from types import ModuleType
from unittest.mock import Mock

import pytest

from ok import _native


@pytest.fixture
def resolver(tmp_path, monkeypatch):
    name = "_test_ok_script_native"
    api = Mock()
    api.machinery.EXTENSION_SUFFIXES = [".cp312-win_amd64.pyd", ".pyd"]
    api.util.module_from_spec.return_value = ModuleType(name)
    api.import_module.return_value = ModuleType(name)
    monkeypatch.setattr(_native, "_NAME", name)
    monkeypatch.setattr(_native, "_BIN", tmp_path)
    monkeypatch.setattr(_native, "importlib", api)
    try:
        yield api, tmp_path / (name + ".cp312-win_amd64.pyd")
    finally:
        sys.modules.pop(name, None)


def test_local_extension_precedes_installed_and_is_reused(resolver):
    api, binary = resolver
    binary.touch()
    local = _native.load_native()
    api.util.spec_from_file_location.assert_called_once_with(_native._NAME, binary)
    assert local is api.util.module_from_spec.return_value
    assert sys.modules[_native._NAME] is local
    api.import_module.assert_not_called()
    api.import_module.side_effect = lambda name: sys.modules[name]
    assert _native.load_native() is local
    api.util.module_from_spec.assert_called_once()


def test_other_abi_and_untagged_files_are_ignored(resolver):
    api, binary = resolver
    for suffix in (".pyd", ".cp311-win_amd64.pyd", ".cp312-win_arm64.pyd"):
        binary.with_name(_native._NAME + suffix).touch()
    assert _native.load_native() is api.import_module.return_value
    api.util.spec_from_file_location.assert_not_called()


@pytest.mark.parametrize("error", [ImportError, OSError])
def test_unusable_local_build_leaves_installed_fallback_available(resolver, error):
    api, binary = resolver
    binary.touch()
    api.util.module_from_spec.side_effect = error("missing DLL")
    assert _native.load_native() is api.import_module.return_value
    assert _native._NAME not in sys.modules
    api.import_module.assert_called_once_with(_native._NAME)
