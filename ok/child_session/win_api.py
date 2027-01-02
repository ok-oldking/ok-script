"""Windows session helpers for child sessions (ctypes, no admin needed unless noted)."""

import ctypes
import hashlib
import os
import winreg
from ctypes import wintypes

NO_SESSION = 0xFFFFFFFF
_WTS_CONNECT_STATE = 8
_WTS_CLIENT_NAME = 10
_WTS_IS_REMOTE_SESSION = 29
_STATES = ('Active', 'Connected', 'ConnectQuery', 'Shadow', 'Disconnected', 'Idle', 'Listen', 'Reset', 'Down',
           'Init')
BS = chr(92)


def _wts():
    return ctypes.WinDLL('wtsapi32', use_last_error=True)


def _kernel32():
    return ctypes.WinDLL('kernel32', use_last_error=True)


def is_enabled() -> bool:
    enabled = wintypes.BOOL()
    return bool(_wts().WTSIsChildSessionsEnabled(ctypes.byref(enabled)) and enabled.value)


def enable(enabled: bool = True) -> bool:
    """Turn child sessions on or off for this computer. Needs admin."""
    return bool(_wts().WTSEnableChildSessions(bool(enabled)))


def process_integrity_sid() -> str:
    """Best-effort diagnostic for writes denied even when the agent is elevated."""
    try:
        import win32api
        import win32security
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
        try:
            sid, _ = win32security.GetTokenInformation(token, win32security.TokenIntegrityLevel)
            return win32security.ConvertSidToStringSid(sid)
        finally:
            token.Close()
    except Exception:
        return 'unknown'


def current_session_id() -> int:
    session = wintypes.DWORD()
    kernel32 = _kernel32()
    kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(session))
    return session.value


def process_session_id(pid: int):
    session = wintypes.DWORD()
    if _kernel32().ProcessIdToSessionId(pid, ctypes.byref(session)):
        return session.value
    return None


def child_session_id(*, strict=False):
    """The child session of the calling (parent) session, or None.

    Only meaningful from the parent session; inside a child session it reports none.
    """
    session = wintypes.ULONG()
    if _wts().WTSGetChildSessionId(ctypes.byref(session)):
        return None if session.value == NO_SESSION else session.value
    error = ctypes.get_last_error()
    if strict and error != 1168:  # ERROR_NOT_FOUND means the parent has no child.
        raise ctypes.WinError(error)
    return None


def _session_info(session: int, info_class: int):
    wts = _wts()
    buf = ctypes.c_void_p()
    size = wintypes.DWORD()
    if not wts.WTSQuerySessionInformationW(None, session, info_class, ctypes.byref(buf), ctypes.byref(size)):
        return None
    try:
        return ctypes.string_at(buf, size.value)
    finally:
        wts.WTSFreeMemory(buf)


def session_state(session: int):
    raw = _session_info(session, _WTS_CONNECT_STATE)
    if not raw or len(raw) < 4:
        return None
    value = int.from_bytes(raw[:4], 'little')
    return _STATES[value] if value < len(_STATES) else str(value)


def in_child_session():
    """``(is_child, reason)`` for the calling process.

    ``WTSGetChildSessionId`` only works from the parent session, so inside a session
    check: not the console session, a remote session, and the client is this computer.
    """
    current = current_session_id()
    if current == _kernel32().WTSGetActiveConsoleSessionId():
        return False, 'console session'
    remote = _session_info(current, _WTS_IS_REMOTE_SESSION)
    client = _session_info(current, _WTS_CLIENT_NAME)
    client_name = client.decode('utf-16-le').rstrip('\0') if client else ''
    is_remote = bool(remote and remote[0])
    same_computer = client_name.lower() == os.environ.get('COMPUTERNAME', '').lower()
    return is_remote and same_computer, f'remote={is_remote} client={client_name!r}'


def logoff(session: int, wait: bool = True) -> bool:
    """Sign out ``session``. The user's own child session needs no admin."""
    return bool(_wts().WTSLogoffSession(None, session, bool(wait)))


def sign_out_current_session() -> bool:
    """Sign out the session this process runs in (used by the agent, inside it).

    Asks the Remote Desktop service first; when that service is stopped or restarting
    (after a crash) it cannot, so sign out through Windows directly, which does not need it.
    """
    if _wts().WTSLogoffSession(None, NO_SESSION, False):  # NO_SESSION is WTS_CURRENT_SESSION
        return True
    ewx_logoff, ewx_force, reason_planned = 0x0, 0x4, 0x80000000
    return bool(ctypes.WinDLL('user32').ExitWindowsEx(ewx_logoff | ewx_force, reason_planned))


def blank_password_remote_logon_blocked() -> bool:
    """True when Windows lets blank-password accounts sign in only at the console.

    That is the default (policy "Accounts: Limit local account use of blank passwords to
    console logon only", ``Lsa\\LimitBlankPasswordUse``); a missing value counts as on. The
    child session is a loopback Remote Desktop sign-in, so it refuses such accounts then.
    """
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Lsa') as key:
            value, value_type = winreg.QueryValueEx(key, 'LimitBlankPasswordUse')
    except OSError:
        return True
    return value_type != winreg.REG_DWORD or value != 0


def termservice_pid():
    """The process the Remote Desktop service (TermService) runs in: its pid while running,
    0 while stopped, None when it cannot be read. A new pid means it was restarted."""
    try:
        import win32service
        manager = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
        try:
            service = win32service.OpenService(manager, 'TermService', win32service.SERVICE_QUERY_STATUS)
            try:
                return int(win32service.QueryServiceStatusEx(service)['ProcessId'])
            finally:
                win32service.CloseServiceHandle(service)
        finally:
            win32service.CloseServiceHandle(manager)
    except Exception:
        return None


def is_termservice_restart(pid_at_connect, pid_now) -> bool:
    """Whether a disconnect came from the Remote Desktop service stopping: it ran as
    ``pid_at_connect`` when the view connected and now runs in another process or not at all."""
    return bool(pid_at_connect) and pid_at_connect > 0 and pid_now is not None and pid_now != pid_at_connect


def start_termservice() -> bool:
    """Start the Remote Desktop service. Needs admin; Windows normally restarts it by itself."""
    try:
        import win32serviceutil
        win32serviceutil.StartService('TermService')
        return True
    except Exception:
        return False


def is_elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


class _USER_INFO_24(ctypes.Structure):
    _fields_ = [('internet_identity', wintypes.BOOL), ('flags', wintypes.DWORD),
                ('internet_provider_name', wintypes.LPWSTR), ('internet_principal_name', wintypes.LPWSTR),
                ('user_sid', ctypes.c_void_p)]


def sign_in_name() -> str:
    """The user name RDP accepts for the current user.

    A Microsoft-account user must sign in as ``MicrosoftAccount\\<email>``; the local
    name and the display name are rejected. Local accounts use ``COMPUTER\\user``.
    """
    user = os.environ.get('USERNAME', '')
    netapi = ctypes.WinDLL('netapi32')
    buf = ctypes.c_void_p()
    if netapi.NetUserGetInfo(None, user, 24, ctypes.byref(buf)) == 0 and buf:
        try:
            info = ctypes.cast(buf, ctypes.POINTER(_USER_INFO_24)).contents
            if info.internet_identity and info.internet_principal_name:
                return f'{info.internet_provider_name}{BS}{info.internet_principal_name}'
        finally:
            netapi.NetApiBufferFree(buf)
    return f"{os.environ.get('COMPUTERNAME', '.')}{BS}{user}"


class _CRYPT_INTEGER_BLOB(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_ubyte))]


class _CRYPT_ALGORITHM_IDENTIFIER(ctypes.Structure):
    _fields_ = [('pszObjId', ctypes.c_char_p), ('Parameters', _CRYPT_INTEGER_BLOB)]


class _CERT_INFO(ctypes.Structure):
    _fields_ = [
        ('dwVersion', wintypes.DWORD),
        ('SerialNumber', _CRYPT_INTEGER_BLOB),
        ('SignatureAlgorithm', _CRYPT_ALGORITHM_IDENTIFIER),
        ('Issuer', _CRYPT_INTEGER_BLOB),
        ('NotBefore', wintypes.FILETIME),
        ('NotAfter', wintypes.FILETIME),
    ]


class _CERT_CONTEXT(ctypes.Structure):
    _fields_ = [
        ('dwCertEncodingType', wintypes.DWORD),
        ('pbCertEncoded', ctypes.POINTER(ctypes.c_ubyte)),
        ('cbCertEncoded', wintypes.DWORD),
        ('pCertInfo', ctypes.POINTER(_CERT_INFO)),
        ('hCertStore', ctypes.c_void_p),
    ]


_RDP_LOCALHOST_KEY = r'Software\Microsoft\Terminal Server Client\Servers\localhost'


def _latest_rdp_cert_sha256():
    """Return the SHA-256 digest of the newest cert in LocalMachine\\Remote Desktop, or None."""
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    crypt32.CertOpenStore.restype = ctypes.c_void_p
    crypt32.CertOpenStore.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.LPCWSTR,
    ]
    crypt32.CertEnumCertificatesInStore.restype = ctypes.POINTER(_CERT_CONTEXT)
    crypt32.CertEnumCertificatesInStore.argtypes = [ctypes.c_void_p, ctypes.POINTER(_CERT_CONTEXT)]
    crypt32.CertCloseStore.restype = wintypes.BOOL
    crypt32.CertCloseStore.argtypes = [ctypes.c_void_p, wintypes.DWORD]

    cert_store_prov_system_w = ctypes.c_void_p(10)
    flags = 0x00020000 | 0x00008000  # CERT_SYSTEM_STORE_LOCAL_MACHINE | CERT_STORE_READONLY_FLAG
    store = crypt32.CertOpenStore(cert_store_prov_system_w, 0, None, flags, 'Remote Desktop')
    if not store:
        return None
    best = None
    ctx = None
    try:
        while True:
            ctx = crypt32.CertEnumCertificatesInStore(store, ctx)
            if not ctx:
                break
            cert = ctx.contents
            ft = cert.pCertInfo.contents.NotAfter
            not_after = (ft.dwHighDateTime << 32) | ft.dwLowDateTime
            der = ctypes.string_at(cert.pbCertEncoded, cert.cbCertEncoded)
            digest = hashlib.sha256(der).digest()
            if best is None or not_after > best[0]:
                best = (not_after, digest)
    finally:
        crypt32.CertCloseStore(store, 0)
    return best[1] if best is not None else None


def ensure_localhost_rdp_cert_trusted() -> bool:
    """Pre-trust this machine's Remote Desktop TLS cert for loopback localhost.

    Prevents CredSSP from blocking unattended child-session sign-in with a certificate prompt.
    Returns True if the trusted hash is present (newly written or already up to date).
    """
    try:
        digest = _latest_rdp_cert_sha256()
        if not digest:
            return False
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RDP_LOCALHOST_KEY, 0,
                                winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            try:
                existing, _ = winreg.QueryValueEx(key, 'CertHash')
                if existing == digest:
                    return True
            except FileNotFoundError:
                pass
            winreg.SetValueEx(key, 'CertHash', 0, winreg.REG_BINARY, digest)
            return True
    except Exception:
        return False
