"""Current-user Windows login entries. Never run a command from a saved plan."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import winreg
from xml.etree import ElementTree

from ok.child_session import host

# Only direct programs. In particular do not offer script hosts, input methods,
# shell components, security software, drivers or the child agent itself.
_PROTECTED = set("""
ctfmon explorer userinit winlogon taskhostw textinputhost inputapp tabtip msctfmonitor
osk narrator magnify utilman smartscreen securityhealthsystray msmpeng msascuil
sihost dwm audiodg conhost dllhost svchost wuauclt musnotification amdnoisesuppression
cmd powershell pwsh rundll32 regsvr32 wscript cscript mshta explorer launcher
""".split())
_PREFIXES = ('python', 'ok-script', 'securityhealth', 'microsoftsecurity', 'windowsdefender',
             'microsoft.windows.', 'microsoftwindows.', 'windows.', 'mpdefender', 'mssec',
             'nvcontainer', 'nvdisplay', 'rtkaud', 'igfx', 'sogou', 'baidupinyin', 'rdp')
_STATE = r'Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\SystemAppData'


def allowed(name, target):
    exe = Path(target).name.casefold()
    if not exe.endswith('.exe') or not name:
        return False
    for part in (exe, Path(name).name.casefold()):
        if part.split('.')[0] in _PROTECTED or part.startswith(_PREFIXES):
            return False
    return True


def _direct(command):
    match = re.match(r'^\s*(?:"([^"]+)"|(\S+))(?:\s|$)', command)
    if not match:
        return ''
    path = Path(os.path.expandvars(match[1] or match[2]))
    if not path.is_absolute() or path.drive.startswith('\\') or not path.is_file():
        return ''
    if path.resolve().is_relative_to(Path(os.environ['SystemRoot']).resolve()):
        return ''
    return str(path)


def _run(key, name):
    try:
        value, kind = winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
        raise ValueError('Unsupported Run value')
    return [value, kind]


def _runs():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, host.RUN_KEY) as key:
        for i in range(winreg.QueryInfoKey(key)[1]):
            name, command, kind = winreg.EnumValue(key, i)
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                yield name, _direct(command), [command, kind]


def _fingerprint(path):
    info = path.lstat()
    if (not path.is_file() or path.is_symlink() or info.st_nlink != 1
            or info.st_file_attributes & 0x400 or info.st_size > 1024 * 1024):
        raise ValueError('Unsafe shortcut')
    return [info.st_dev, info.st_ino, info.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()]


def _shortcuts():
    from win32com.shell import shell
    import pythoncom
    for path in Path(host.startup_folder()).glob('*.lnk'):
        if path.name.casefold().startswith('ok-script-'):
            continue
        try:
            before = _fingerprint(path)
            link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
                                              shell.IID_IShellLink)
            link.QueryInterface(pythoncom.IID_IPersistFile).Load(str(path), 0)
            target = _direct('"' + link.GetPath(shell.SLGP_RAWPATH)[0] + '"')
            if before == _fingerprint(path):
                yield path.name, target, [str(path), before]
        except Exception:
            continue


def _scheduler():
    import win32com.client
    service = win32com.client.dynamic.Dispatch('Schedule.Service')
    service.Connect()
    return service


def _call(obj, method, *args, prop=False):
    # Generated COM wrappers may be missing or stale in portable installations.
    from win32com.client.dynamic import Dispatch
    import pythoncom
    raw = obj._oleobj_
    flag = pythoncom.DISPATCH_PROPERTYGET if prop else pythoncom.DISPATCH_METHOD
    return Dispatch(raw.Invoke(raw.GetIDsOfNames(method), 0, flag, True, *args))


def _items(collection):
    for index in range(1, collection.Count + 1):
        yield _call(collection, 'Item', index, prop=True)


def _task_identity(task):
    root = ElementTree.fromstring(task.Xml)
    settings = root.find('{*}Settings')
    enabled = settings.find('{*}Enabled')
    if enabled is not None:
        settings.remove(enabled)
    for node in root.iter():
        if node.text and not node.text.strip() and len(node):
            node.text = None
        if node.tail and not node.tail.strip():
            node.tail = None
    return hashlib.sha256(ElementTree.tostring(root)).hexdigest()


def _tasks():
    import win32api
    import win32security
    account = win32api.GetUserNameEx(2).casefold()
    sid = win32security.ConvertSidToStringSid(win32security.LookupAccountName(None, account)[0])

    def matches(user):
        if not user:
            return False
        if user.casefold() in {account, sid.casefold()}:
            return True
        return win32security.ConvertSidToStringSid(win32security.LookupAccountName(None, user)[0]) == sid

    folders = [_call(_scheduler(), 'GetFolder', '\\')]
    while folders:
        folder = folders.pop()
        folders.extend(f for f in _items(_call(folder, 'GetFolders', 0)) if f.Path.casefold() != r'\microsoft')
        for task in _items(_call(folder, 'GetTasks', 1)):
            try:
                definition = _call(task, 'Definition', prop=True)
                triggers = _call(definition, 'Triggers', prop=True)
                actions = _call(definition, 'Actions', prop=True)
                if not task.Enabled or triggers.Count != 1 or actions.Count != 1:
                    continue
                trigger, action = next(_items(triggers)), next(_items(actions))
                if (trigger.Type == 9 and trigger.Enabled and action.Type == 0
                        and matches(trigger.UserId)
                        and matches(_call(definition, 'Principal', prop=True).UserId)):
                    yield task.Path, _direct('"' + action.Path.strip('"') + '"'), _task_identity(task)
            except Exception:
                continue


# Read the installed manifests only. No AppX registration or application activation.
_MANIFESTS = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
foreach ($p in Get-AppxPackage -PackageTypeFilter Main) {
    try { $manifest=Get-AppxPackageManifest -Package $p.PackageFullName } catch { continue }
    foreach ($t in $manifest.SelectNodes("//*[local-name()='Extension' and @Category='windows.startupTask']/*[local-name()='StartupTask']")) {
        $exe=$t.ParentNode.GetAttribute('Executable')
        if (!$exe) { $exe=$t.ParentNode.ParentNode.ParentNode.GetAttribute('Executable') }
        @($p.PackageFamilyName,$p.PackageFullName,$t.GetAttribute('TaskId'),$exe) | ConvertTo-Json -Compress
    }
}
"""


def _packages():
    import win32api
    shell = Path(win32api.GetSystemDirectory()) / 'WindowsPowerShell/v1.0/powershell.exe'
    result = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-Command', _MANIFESTS],
                            capture_output=True, timeout=25, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    for line in result.stdout.decode('utf-8-sig').splitlines():
        family, full, task, exe = json.loads(line)
        if not exe or not task or any(c in family + task for c in '\\/'):
            continue
        path = _STATE + '\\' + family + '\\' + task
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                if winreg.QueryValueEx(key, 'State') == (2, winreg.REG_DWORD):
                    yield family + ' / ' + task, exe, [path, full, winreg.QueryInfoKey(key)[2]]
        except OSError:
            continue


SOURCES = {'Run': _runs, 'Startup': _shortcuts, 'Task': _tasks, 'MSIX': _packages}


@contextmanager
def _com_scope():
    import pythoncom
    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    except pythoncom.com_error as exc:
        if exc.hresult != -2147417850:  # RPC_E_CHANGED_MODE: already initialized as MTA
            raise
        yield
    else:
        try:
            yield
        finally:
            pythoncom.CoUninitialize()


def scan(kinds):
    """Return display rows with opaque fingerprints. Keep command lines out of settings."""
    with _com_scope():
        entries, errors = {}, []
        for kind in kinds:
            try:
                for name, exe, data in SOURCES[kind]():
                    if exe and allowed(name, exe):
                        identity = data[:2] if kind == 'MSIX' else data
                        digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                        row = (kind, name, Path(exe).name, digest)
                        entries[row] = data
            except Exception:
                errors.append(kind)
        return entries, errors


def _check_package(full):
    import ctypes
    from ctypes import wintypes
    count = wintypes.UINT()
    fn = ctypes.WinDLL('kernel32').GetPackagePathByFullName
    fn.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.UINT), wintypes.LPWSTR]
    if fn(full, ctypes.byref(count), None) != 122 or not count.value:
        raise ValueError('Package changed')


def change(entry, held, restore=False):
    """Revalidate immediately before writing. Never overwrite a conflicting value."""
    kind, name, _, _ = entry['row']
    original = entry['original']
    if kind == 'Run':
        access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, host.RUN_KEY, 0, access) as key:
            current = _run(key, name)
            if restore and current == original:
                return
            if restore and current is None and entry.get('applied'):
                winreg.SetValueEx(key, name, 0, original[1], original[0])
            elif not restore and current == original:
                winreg.DeleteValue(key, name)
            else:
                raise ValueError('Run entry changed')
            if _run(key, name) != (original if restore else None):
                raise ValueError('Run verification failed')
    elif kind == 'Startup':
        path = Path(host.startup_folder()) / name
        if str(path) != original[0] or Path(name).name != name:
            raise ValueError('Startup folder changed')
        src, dst = (held, path) if restore else (path, held)
        if restore and not os.path.lexists(src) and _fingerprint(dst) == original[1]:
            return
        if os.path.lexists(dst) or _fingerprint(src) != original[1]:
            raise ValueError('Shortcut changed')
        src.rename(dst)
        if _fingerprint(dst) != original[1]:
            raise ValueError('Shortcut verification failed')
    elif kind == 'Task':
        # Recovery can run in a fresh process with no preceding inventory.
        with _com_scope():
            folder, task_name = name.rsplit('\\', 1)
            task = _call(_call(_scheduler(), 'GetFolder', folder or '\\'), 'GetTask', task_name)
            if task.Path != name or _task_identity(task) != original:
                raise ValueError('Task changed')
            if restore and task.Enabled:
                return
            if bool(task.Enabled) == restore or (restore and not entry.get('applied')):
                raise ValueError('Task state changed')
            task.Enabled = restore
            if bool(task.Enabled) != restore:
                raise ValueError('Task verification failed')
    elif kind == 'MSIX':
        path, full, stamp = original
        _check_package(full)
        access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, access) as key:
            value = winreg.QueryValueEx(key, 'State')
            if restore and value == (2, winreg.REG_DWORD):
                return
            expected = entry.get('stamp') if restore else stamp
            if value != (0 if restore else 2, winreg.REG_DWORD) or winreg.QueryInfoKey(key)[2] != expected:
                raise ValueError('Package state changed')
            winreg.SetValueEx(key, 'State', 0, winreg.REG_DWORD, 2 if restore else 0)
            if winreg.QueryValueEx(key, 'State') != (2 if restore else 0, winreg.REG_DWORD):
                raise ValueError('Package verification failed')
            entry['stamp'] = winreg.QueryInfoKey(key)[2]
    else:
        raise ValueError('Unknown startup source')
    entry['applied'] = not restore
