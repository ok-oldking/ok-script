# Child session

A child session is a second Windows session of the same user, nested in the
current one. ok-script can run a Windows game there: the game, screen capture and
mouse and keyboard input all stay inside the child session, so automation never
moves the user's own mouse or types on their keyboard.

The feature is optional. An application opts in with a `child_session` section in
its config. That adds a **ChildSession** capture method and a **ChildSession**
interaction to the PC game window; the user opts in by selecting the ChildSession
capture (the interaction follows it).

## Requirements

- Windows 10 or 11 Pro, Enterprise or Education.
- Child sessions enabled once on the computer (the Child Session page has an
  **Enable** button; it needs ok-script to run as admin once).
- For accounts that cannot sign in automatically via Windows CredSSP (such as a
  Microsoft account signed in with a Windows Hello PIN), ok-script offers a password
  prompt and saves the credential in Windows Credential Manager.

## Application config

```python
config = {
    'windows': {
        'exe': 'Game.exe',
        'hwnd_class': 'UnrealWindow',
        # ... the usual Windows game settings
    },
    'child_session': {
        'resolution': (1920, 1080),   # the child session's screen size
        'nick': 'Game (Child Session)',
    },
}
```

The child session uses the `windows` section to find and start the game, including
`calculate_pc_exe_path` and `launch_arguments`.

## How it works

- The **Child Session** page (Run section) sets things up and embeds the child
  session's screen. Starting a task with the ChildSession capture selected connects it
  if needed and starts the game inside the child session. Closing or
  minimizing the view keeps the session and the game running; capture is faster
  when the view is hidden.
- **Start** pre-trusts the local Remote Desktop certificate and connects automatically
  via CredSSP (using a saved credential in Windows Credential Manager if present, or
  attempting passwordless sign-in first). If automatic sign-in fails, ok-script offers
  to save your Windows account password (`ok-script/child-session/localhost`).
- Once the desktop connects, the host checks for an existing agent. It can
  launch one directly or through a one-shot `SYSTEM` scheduled task. A temporary
  Startup shortcut provides a fallback at sign-in. Windows may ask for UAC
  approval on the host or in the child session.
- The agent finds the game window, captures it with Windows Graphics Capture, and
  sends input with pynput, all inside the child session. ok-script talks to it over
  localhost with a random token.
- While the child session signs in, ok-script briefly suppresses Windows `Run`
  startup entries (`DisableCurrentUserRun` / `DisableLocalMachineRun`) and the agent
  also closes any remaining configured startup apps (QQ, OneDrive, ...) in the child
  session only, plus dismisses the error boxes of Windows system apps that cannot run
  in a child session.
- **View only** blocks your mouse and keyboard from reaching the session while the
  agent runs, so a hand over the view cannot disturb a task.

## Optional startup isolation (Windows, experimental)

Open **Child session → Settings → Startup isolation → Advanced → Manage**.
Select eligible entries, save, and turn on **Isolate selected items before login**.
Review the list before each connection, including automatic connections. Cancel to
leave the session stopped. With isolation off (default) or no selection, the
existing startup guard runs as before. With a selection, the guard is replaced
for that login. Agent-side process cleanup remains independent.

The same Windows account shares its startup settings across desktops. During
isolation, other logins to that account are affected too. Use a local console
without other sessions. Only select programs you recognize. The inventory is
filtered and cannot guarantee that a program has no other way to start.

| Source | Temporary change |
| --- | --- |
| Current-user Run | Remove the selected value and retain its type and command |
| User Startup folder | Move a local shortcut on the same volume |
| Task Scheduler | Disable a single-action, single-logon task for the current user |
| Packaged startup tasks | Change an enabled per-user MSIX State from 2 to 0 |

MSIX state relies on Windows implementation details and may differ across builds.
The worker uses the host's privileges. If preparation fails, the connection is
blocked and rollback waits for Windows to confirm no child or other session remains.
Disconnecting the viewer alone does not sign out. Reconnecting to the same
child in the same host reuses its active isolation without disabling entries again.
Sign out before switching modes.

A separate Python process watches the host. If both stop, reopen the child-session
page after sign-out or choose **Retry recovery after sign-out**. Keep the
DPAPI-protected journal and any held shortcuts in
`%LOCALAPPDATA%/ok-script/child_session/startup-isolation` until recovery finishes.
A conflicting edit or an ambiguous interrupted write can leave a pending backup
requiring manual inspection. Recovery cannot distinguish edits that leave exactly
the same observable state, such as deleting a Run value that was already absent.

### Interrupted Run changes

If the worker stops between removing a Run value and recording that removal,
the journal contains only the intent. After sign-out, retry recovery in
**Manage**. Other entries can recover independently. **Run entries to verify**
lists unresolved value names and executable names even when the entry no longer
appears in the inventory.

Check the named value under
`HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Run` against a
trusted backup. If you want the original setting, restore just that value with
its original type and command (or re-enable startup in the app if it recreates
the exact value), then retry. A matching value clears the record without a write.
A missing or different value stays untouched. If that change was intentional,
keep the backup and postpone new isolated logins pending manual reconciliation. Repeated
retries cannot infer consent to recreate a missing value. Do not delete the
journal or import an entire Run key.

## Agent permissions and recovery

**Run the agent as admin** is on by default. Leave it on for elevated games.
The page shows **Running** only after the host verifies the agent's response
for this project, Windows session and permission setting. A connected desktop
can still be waiting for the agent. Turning the option off allows either an
ordinary or an elevated agent.

Stop tasks and release held keys and mouse buttons before changing permissions.
If an ordinary agent is already running when you switch to admin, close
the old agent normally when idle and retry. The host waits for a suitable
agent and leaves the existing process running.

If startup times out, check `logs/child_session_agent.log` in the project and
`%LOCALAPPDATA%\ok-script\child_session\agent-boot.log`. Check for denied access,
cancelled elevation or an existing instance. A missing reply to input or an
application launch leaves its outcome unknown. Check the application before
retrying. The client does not automatically repeat these commands.

These Windows settings do not apply to the [macOS helper](../macos.md).

## Limitations

- Tasks that call Win32 functions or Pynput on the host directly (for example to
  read a window handle or move the real cursor) do not reach the child session.
  Use the task's interaction methods instead.
- The game's own popup windows (for example a web announcement page) are separate
  windows and can cover the game; tasks should handle them as usual.
- Relative mouse moves are scaled by Windows pointer acceleration.
