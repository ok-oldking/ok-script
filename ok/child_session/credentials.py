"""The child-session sign-in password, kept in Windows Credential Manager.

Credential Manager encrypts it for the current Windows user. When Windows refuses to save
there (for example error 1312 under a restricted or scheduled-task token), it goes to a
DPAPI-encrypted file readable only by this user and administrators instead.
ok-script never logs it.

The password may be blank: a passwordless account can sign in to the child session while
Windows allows blank-password remote sign-ins (see ``win_api.blank_password_remote_logon_blocked``).
Only ok-script's own entry may hold a blank password.
"""

import json
import os

from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

CRED_TARGET = 'ok-script/child-session/localhost'
CONNECT_TARGETS = (CRED_TARGET, 'TERMSRV/localhost')
FALLBACK_FILE = 'credential.bin'
_FALLBACK_ENTROPY = b'ok-script.child-session.credential.v1'
_CRYPTPROTECT_LOCAL_MACHINE = 0x4  # not exported by win32crypt


def _decode_blob(blob) -> str:
    if isinstance(blob, str):
        return blob.rstrip('\0')
    if not blob:
        return ''
    if len(blob) % 2 == 0:
        return blob.decode('utf-16-le', errors='ignore').rstrip('\0')
    return blob.decode('utf-8', errors='ignore').rstrip('\0')


def _read_target(target: str, allow_blank: bool = False):
    import win32cred
    for cred_type in (win32cred.CRED_TYPE_GENERIC, win32cred.CRED_TYPE_DOMAIN_PASSWORD):
        try:
            cred = win32cred.CredRead(target, cred_type)
        except Exception:
            continue
        user_name = cred.get('UserName') or ''
        password = _decode_blob(cred.get('CredentialBlob'))
        if user_name and (password or allow_blank):
            return user_name, password
    return None


def fallback_path() -> str:
    from ok.child_session import protocol
    return os.path.join(protocol.state_dir(), FALLBACK_FILE)


def _restrict_to_user_and_admins(path: str) -> None:
    """Give only this user and administrators access to ``path``, with no inherited entries."""
    import ntsecuritycon
    import win32api
    import win32security
    user = win32security.GetTokenInformation(
        win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY),
        win32security.TokenUser)[0]
    admins = win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid, None)
    dacl = win32security.ACL()
    for sid in (user, admins):
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, sid)
    win32security.SetNamedSecurityInfo(
        path, win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, dacl, None)


def _write_fallback(user_name: str, password: str) -> None:
    import win32crypt
    data = json.dumps({'user': user_name, 'password': password}).encode('utf-8')
    # Machine scope, like OK-Manager: user-scope DPAPI fails the same way Credential Manager
    # does without a full logon session. The file's access list keeps it to this user.
    encrypted = win32crypt.CryptProtectData(data, 'ok-script child session', _FALLBACK_ENTROPY, None, None,
                                            _CRYPTPROTECT_LOCAL_MACHINE)
    path = fallback_path()
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'wb') as f:
        f.write(encrypted)
    try:
        _restrict_to_user_and_admins(tmp)
    except Exception as e:
        logger.warning(f'could not restrict access to the saved child-session password: {e}')
    os.replace(tmp, path)


def _read_fallback():
    path = fallback_path()
    try:
        with open(path, 'rb') as f:
            encrypted = f.read()
    except OSError:
        return None
    try:
        import win32crypt
        _, data = win32crypt.CryptUnprotectData(encrypted, _FALLBACK_ENTROPY, None, None, 0)
        saved = json.loads(data.decode('utf-8'))
        user_name, password = saved.get('user') or '', saved.get('password')
    except Exception as e:
        logger.warning(f'could not read the saved child-session password: {e}')
        return None
    if not user_name or not isinstance(password, str):
        return None
    return user_name, password


def _delete_fallback() -> bool:
    try:
        os.remove(fallback_path())
        return True
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warning(f'could not delete the saved child-session password file: {e}')
        return False


def load():
    """``(user_name, password)`` saved by ok-script, or None. The password may be blank."""
    return _read_target(CRED_TARGET, allow_blank=True) or _read_fallback()


def load_for_connect():
    """``(user_name, password)`` from ok-script or Windows RDP saved credentials, or None."""
    return load() or _read_target('TERMSRV/localhost')


def exists() -> bool:
    return load() is not None


def save(user_name: str, password: str) -> None:
    """Save in Credential Manager, or in the DPAPI file when Windows refuses that."""
    import win32cred
    try:
        win32cred.CredWrite({
            'Type': win32cred.CRED_TYPE_GENERIC,
            'TargetName': CRED_TARGET,
            'UserName': user_name,
            'CredentialBlob': password,
            'Persist': win32cred.CRED_PERSIST_LOCAL_MACHINE,
            'Comment': 'ok-script child session sign-in',
        }, 0)
    except Exception as e:
        logger.warning(f'Credential Manager refused the child-session password ({e}); saving it encrypted in a file')
        _write_fallback(user_name, password)
        return
    # Credential Manager works again: drop an older fallback copy.
    _delete_fallback()


def forget() -> bool:
    import win32cred
    removed = _delete_fallback()
    try:
        win32cred.CredDelete(CRED_TARGET, win32cred.CRED_TYPE_GENERIC, 0)
        return True
    except Exception:
        return removed
