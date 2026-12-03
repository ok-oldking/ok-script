"""The child-session sign-in password, kept in Windows Credential Manager.

Credential Manager encrypts it for the current Windows user. ok-script never logs it.
"""

CRED_TARGET = 'ok-script/child-session/localhost'
CONNECT_TARGETS = (CRED_TARGET, 'TERMSRV/localhost')


def _decode_blob(blob) -> str:
    if isinstance(blob, str):
        return blob.rstrip('\0')
    if not blob:
        return ''
    if len(blob) % 2 == 0:
        return blob.decode('utf-16-le', errors='ignore').rstrip('\0')
    return blob.decode('utf-8', errors='ignore').rstrip('\0')


def _read_target(target: str):
    import win32cred
    for cred_type in (win32cred.CRED_TYPE_GENERIC, win32cred.CRED_TYPE_DOMAIN_PASSWORD):
        try:
            cred = win32cred.CredRead(target, cred_type)
        except Exception:
            continue
        user_name = cred.get('UserName') or ''
        password = _decode_blob(cred.get('CredentialBlob'))
        if user_name and password:
            return user_name, password
    return None


def load():
    """``(user_name, password)`` saved by ok-script, or None."""
    return _read_target(CRED_TARGET)


def load_for_connect():
    """``(user_name, password)`` from ok-script or Windows RDP saved credentials, or None."""
    for target in CONNECT_TARGETS:
        found = _read_target(target)
        if found is not None:
            return found
    return None


def exists() -> bool:
    return load() is not None


def save(user_name: str, password: str) -> None:
    import win32cred
    win32cred.CredWrite({
        'Type': win32cred.CRED_TYPE_GENERIC,
        'TargetName': CRED_TARGET,
        'UserName': user_name,
        'CredentialBlob': password,
        'Persist': win32cred.CRED_PERSIST_LOCAL_MACHINE,
        'Comment': 'ok-script child session sign-in',
    }, 0)


def forget() -> bool:
    import win32cred
    try:
        win32cred.CredDelete(CRED_TARGET, win32cred.CRED_TYPE_GENERIC, 0)
        return True
    except Exception:
        return False
