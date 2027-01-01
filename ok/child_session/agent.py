"""The child-session agent.

Runs inside the child session (started from a shortcut in the user's Startup folder) and serves game
launch, capture and input to the host ok-script over localhost TCP:

    pythonw.exe <ok>/child_session/agent.py --project <project dir>

It exits at once outside a child session. When elevation is required, the Startup
process requests elevation once and exits even if the request fails. Only an agent
with sufficient rights publishes its port and token in ``%LOCALAPPDATA%`` and closes
configured startup apps and system error boxes in its own session.
"""

import argparse
import os
import sys
import time
import traceback


def _boot_log(message: str) -> None:
    """Log before anything else is imported, so a crash at sign-in is never silent."""
    try:
        folder = os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'ok-script',
                              'child_session')
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, 'agent-boot.log'), 'a', encoding='utf-8') as f:
            f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + f'pid={os.getpid()} ' + message + '\n')
    except OSError:
        pass


def _bootstrap(project_dir: str) -> None:
    """Make ``ok`` importable when run as a script from the Startup folder shortcut."""
    if sys.stdout is None or sys.stderr is None:
        # pythonw has no console; libraries that print must not fail.
        devnull = open(os.devnull, 'w', encoding='utf-8')
        sys.stdout = sys.stdout or devnull
        sys.stderr = sys.stderr or devnull
    here = os.path.dirname(os.path.abspath(__file__))
    # Running a file puts its folder first on sys.path; module names there must not
    # shadow top-level ones.
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != here]
    ok_root = os.path.dirname(os.path.dirname(here))
    for path in (ok_root, project_dir):
        if path and path not in sys.path:
            sys.path.insert(0, path)
    os.chdir(project_dir)


def _use_physical_pixels() -> None:
    """Report window sizes in physical pixels, like the host process does.

    Otherwise a 1920x1080 window measures 1536x864 at 125% display scaling, and the
    capture code takes the difference for window borders and crops the picture.
    """
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (ImportError, AttributeError, OSError):
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description='ok-script child-session agent')
    parser.add_argument('--project', required=True)
    elevation = parser.add_mutually_exclusive_group()
    elevation.add_argument('--elevated', action='store_true',
                           help='internal: require admin rights without another elevation prompt')
    parser.add_argument('--any-session', action='store_true', help='testing: run outside a child session')
    parser.add_argument('--launch-in-session', type=int, default=None,
                        help='internal: SYSTEM helper mode to spawn the agent inside the given session id')
    parser.add_argument('--launch-helper', type=int, default=None,
                        help='internal: elevated host helper mode to schedule the one-shot SYSTEM launch')
    elevation.add_argument('--no-elevate', action='store_true',
                           help='internal: do not request elevation, even if the configuration changes')
    args = parser.parse_args(argv)
    _use_physical_pixels()
    project_dir = os.path.abspath(args.project)
    try:
        _bootstrap(project_dir)
        from ok.child_session import protocol
        source = ('SYSTEM' if args.launch_in_session is not None else 'host helper' if args.launch_helper is not None
                  else 'direct or elevated relaunch' if args.elevated or args.no_elevate else 'Startup or manual')
        _boot_log(f'source={source} project={protocol.project_key(project_dir)} elevated_flag={args.elevated} '
                  f'no_elevate={args.no_elevate} launch_in_session={args.launch_in_session} '
                  f'launch_helper={args.launch_helper}')
        if args.launch_in_session is not None:
            from ok.child_session import host, launcher
            deadline = time.monotonic() + 12.0
            ok, msg = False, 'not attempted'
            while time.monotonic() < deadline:
                ok, _pid, msg = launcher.launch_in_session(
                    args.launch_in_session,
                    host._pythonw(),
                    launcher._agent_launch_args(project_dir, elevate=not args.no_elevate),
                    working_dir=project_dir,
                    elevate=not args.no_elevate,
                )
                if ok:
                    break
                time.sleep(0.4)
            _boot_log(f'launch-in-session result ok={ok} msg={msg}')
            return 0 if ok else 1
        if args.launch_helper is not None:
            from ok.child_session import launcher
            ok, msg = launcher.launch_via_system_task(
                args.launch_helper, project_dir, elevate=not args.no_elevate)
            _boot_log(f'launch-helper result ok={ok} msg={msg}')
            return 0 if ok else 1
        from ok.child_session.agent_server import run
        return run(project_dir, elevated_relaunch=args.elevated, any_session=args.any_session,
                   no_elevate=args.no_elevate)
    except BaseException:
        _boot_log('crashed:\n' + traceback.format_exc())
        raise


if __name__ == '__main__':
    sys.exit(main())
