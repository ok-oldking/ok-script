"""macOS TCC permission checks using public Quartz/Accessibility APIs."""

from __future__ import annotations

import threading
import time

from ok.device.services.permissions import PermissionKind
from ok.platform import MACOS, require_platform


class MacOSPermissionBackend:
    available = True

    def __init__(self, *, granted_ttl_seconds: float = 0.25, monotonic=time.monotonic):
        require_platform("macOS permission checks", (MACOS,))
        import ApplicationServices
        import Quartz

        self._application_services = ApplicationServices
        self._quartz = Quartz
        self._granted_ttl = max(0.0, float(granted_ttl_seconds))
        self._monotonic = monotonic
        self._granted_until: dict[PermissionKind, float] = {}
        self._cache_lock = threading.Lock()

    def invalidate(self) -> None:
        with self._cache_lock:
            self._granted_until.clear()

    def preflight(self, kind: PermissionKind) -> bool:
        if self._granted_ttl > 0:
            now = self._monotonic()
            with self._cache_lock:
                if self._granted_until.get(kind, 0.0) > now:
                    return True
        if kind is PermissionKind.SCREEN_RECORDING:
            granted = bool(self._quartz.CGPreflightScreenCaptureAccess())
        elif kind is PermissionKind.ACCESSIBILITY:
            granted = bool(self._application_services.AXIsProcessTrusted())
        else:
            raise ValueError(f"unsupported permission kind: {kind!r}")
        if self._granted_ttl > 0:
            with self._cache_lock:
                if granted:
                    self._granted_until[kind] = self._monotonic() + self._granted_ttl
                else:
                    self._granted_until.pop(kind, None)
        return granted

    def request(self, kind: PermissionKind) -> bool:
        self.invalidate()
        if kind is PermissionKind.SCREEN_RECORDING:
            return bool(self._quartz.CGRequestScreenCaptureAccess())
        if kind is PermissionKind.ACCESSIBILITY:
            options = {
                self._application_services.kAXTrustedCheckOptionPrompt: True,
            }
            return bool(
                self._application_services.AXIsProcessTrustedWithOptions(options))
        raise ValueError(f"unsupported permission kind: {kind!r}")
