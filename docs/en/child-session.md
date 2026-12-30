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
- Once the child session connects, the host launches the small agent
  (`ok/child_session/agent.py`) directly into the child session via a one-shot
  `SYSTEM` scheduled task using the session's linked elevated token, so the agent
  starts in seconds already elevated with **no UAC prompt inside the child session**.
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

## Startup apps

Edit `configs/child_session.json` while the application is closed. To leave shared
Windows Run policies alone and close listed apps in the child desktop for five
minutes, set `startup_guard_seconds` to `0` and `startup_cleanup_seconds` to `300`.
Keep your existing `close_apps` list. Restart the application and sign in to a
new child session to apply both settings.

- `startup_guard_seconds` defaults to 15. It limits how long the host suppresses
  Run entries during sign-in. These user and machine policies can affect other
  sign-ins. The host checks each entry before restoring it. If its value or type
  has changed, or the entry has been removed, the host preserves the change and
  logs a warning. A write of the same DWORD value of 1 is indistinguishable from
  the guard's own setting.
- `startup_cleanup_seconds` defaults to 180. Starting when the agent runs, it
  checks every two seconds and terminates matching processes in the child session.
  Apps can appear briefly. The list also applies to apps opened manually during
  this interval. The agent logs the session, duration and cleanup results.

Both settings accept whole seconds from 0 to 3600. Zero disables the corresponding
action. Missing or invalid values use the defaults.

## Limitations

- Tasks that call Win32 functions or Pynput on the host directly (for example to
  read a window handle or move the real cursor) do not reach the child session.
  Use the task's interaction methods instead.
- The game's own popup windows (for example a web announcement page) are separate
  windows and can cover the game; tasks should handle them as usual.
- Relative mouse moves are scaled by Windows pointer acceleration.
