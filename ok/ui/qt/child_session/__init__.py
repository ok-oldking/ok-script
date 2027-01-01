"""Select a child session page without importing the other platform's UI."""
from ok.util.os_support import IS_MACOS, IS_WINDOWS


def child_session_page(config, manager):
    if not config.get('child_session') or not manager.child_session_config:
        return None
    if IS_MACOS and config.get('macos'):
        from .macos_child_session_tab import MacOSChildSessionTab
        return MacOSChildSessionTab(config, manager)
    if IS_WINDOWS and config.get('windows'):
        from .child_session_tab import ChildSessionTab
        return ChildSessionTab(config, manager)
    return None
