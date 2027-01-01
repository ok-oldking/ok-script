"""Opt-in check of two disposable AppKit windows. Never sends desktop input."""
import json
import os
import subprocess
import sys
import time


def windows():
    import AppKit as kit
    import select

    app = kit.NSApplication.sharedApplication()
    app.setActivationPolicy_(kit.NSApplicationActivationPolicyAccessory)
    app.finishLaunching()
    items = []
    for index, color in enumerate((kit.NSColor.redColor(), kit.NSColor.blueColor())):
        window = kit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((80 + index * 380, 150), (320, 240)), kit.NSWindowStyleMaskTitled |
            kit.NSWindowStyleMaskResizable, kit.NSBackingStoreBuffered, False)
        window.setTitle_(f"OK disposable fixture {index}")
        window.setBackgroundColor_(color)
        window.setReleasedWhenClosed_(False)
        window.orderFrontRegardless()
        items.append(window)
    print(json.dumps([(int(w.windowNumber()), w.backingScaleFactor()) for w in items]), flush=True)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        kit.NSRunLoop.currentRunLoop().runUntilDate_(kit.NSDate.dateWithTimeIntervalSinceNow_(0.03))
        if select.select([sys.stdin], [], [], 0)[0]:
            command = sys.stdin.readline().strip()
            if not command:
                break
            item = items[int(command)]
            item.setContentSize_((360, 260))
            item.orderFrontRegardless()
            print(json.dumps(list(item.frame().size)), flush=True)
    for window in items:
        window.close()


def probe():
    from ok.device.DeviceManager import DeviceManager
    from ok.device.window_target.macos import PyObjCMacOSWindowSystem
    from ok.util.handler import ExitEvent

    system = PyObjCMacOSWindowSystem()
    exit_event = ExitEvent()
    manager = DeviceManager({"macos": {"title_patterns": ["^OK disposable fixture [01]$"]},
                             "macos_capture_area": "window"}, exit_event)
    with subprocess.Popen([sys.executable, "-I", __file__, "--windows"], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            items = json.loads(child.stdout.readline())
            assert len(set(wid for wid, _ in items)) == 2
            print([(s.kind.value, s.state.value) for s in manager.macos_permission_status()])
            for index, (wid, scale) in enumerate(items):
                time.sleep(.2)
                before = system.window_geometry(child.pid, wid)
                assert before and system.window_exists(child.pid, wid)
                assert not system.window_exists(os.getpid(), wid)
                try:
                    packet = manager.prepare_macos_capture(manual_window_id=wid)
                except PermissionError:
                    assert not all(s.granted for s in manager.macos_permission_status())
                    assert manager.interaction is None or not manager.interaction.guard.is_open
                    packet = None
                if packet:
                    assert manager.window_target.process_id == child.pid
                    assert manager.window_target.window_id == wid
                    channel = 2 if index == 0 else 0
                    assert packet.frame[:, :, channel].mean() > 190
                    assert not manager.interaction.guard.is_open
                child.stdin.write(f"{index}\n")
                child.stdin.flush()
                expected = json.loads(child.stdout.readline())
                for _ in range(20):
                    time.sleep(.05)
                    after = system.window_geometry(child.pid, wid)
                    if [after.width, after.height] == expected:
                        break
                print("CG dimensions", (before.width, before.height), (after.width, after.height),
                      "AppKit dimensions", expected)
                assert [after.width, after.height] == expected and after.width > before.width
                if packet:
                    fresh = manager.capture_method.wait_until_ready()
                    assert fresh.sequence > packet.sequence
                    assert fresh.geometry.frame_width > packet.geometry.frame_width
                    assert fresh.geometry.display_scale == scale
                    x, y = fresh.geometry.frame_pixel_to_global_point(
                        fresh.geometry.frame_width / 2, fresh.geometry.frame_height / 2)
                    assert abs(x - after.x - after.width / 2) < 1
                    assert abs(y - after.y - after.height / 2) < 1
                print(f"fixture {index}: verified owner, window ID, {scale}x backing, "
                      f"resize {before.width} -> {after.width}, top window {system.frontmost_window_id() == wid}, "
                      f"capture {'fresh' if packet else 'denied'}")
        finally:
            child.stdin.close()
            manager.close()
            exit_event.set()
            child.wait(timeout=5)
    assert all(not system.window_exists(child.pid, wid) for wid, _ in items)
    print("fixture windows and providers closed")


if __name__ == "__main__":
    windows() if "--windows" in sys.argv else probe()
