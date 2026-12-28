"""Mouse drag timing shared by the mouse interaction methods.

Every mouse swipe performs the same sequence, so apps and games recognise it as a drag:

1. move to the start point and pause (hover), without the button;
2. press, then hold briefly (many controls start a drag only after a short hold);
3. cross the Windows drag threshold in small steps (DragDetect, OLE drag and drop);
4. glide on an eased path (slow start and end) that ends exactly at the end point;
5. a few moves over the end point (drop targets and hover detection need motion there);
6. stay pressed for ``settle_time``, still nudging the end point;
7. release at the end point, also when a step raises.

Only the path and timing live here; each interaction method supplies its own move/press/release.
``duration`` is in seconds here; ``BaseInteraction.swipe`` receives milliseconds.
"""
import math
import time

STEP = 0.01  # seconds between moves
HOVER = 0.05  # pause at the start point before pressing
HOLD = 0.1  # pause after pressing, before moving
MIN_DURATION = 0.05


def drag_threshold():
    """Pixels the mouse must move with a button down before Windows treats it as a drag."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        return max(user32.GetSystemMetrics(68), user32.GetSystemMetrics(69), 4)  # SM_CXDRAG, SM_CYDRAG
    except Exception:
        return 4


def drag_path(x1, y1, x2, y2, duration):
    """Integer points from (x1, y1) to (x2, y2), excluding the start and ending exactly at the end.

    Moves at most every ``STEP`` seconds over ``duration`` seconds: first a few small steps just past the
    drag threshold, then a smoothstep glide."""
    dist = math.hypot(x2 - x1, y2 - y1)
    if dist < 1:
        return [(round(x2), round(y2))]
    raw = []
    nudge = drag_threshold() + 2
    start = 0.0
    if dist > nudge * 2:
        for i in (1, 2, 3):
            f = nudge * i / 3 / dist
            raw.append((x1 + (x2 - x1) * f, y1 + (y2 - y1) * f))
        start = nudge / dist
    steps = max(4, min(500, int(max(duration, MIN_DURATION) / STEP)))
    for i in range(1, steps + 1):
        t = i / steps
        e = start + (1 - start) * (t * t * (3 - 2 * t))
        raw.append((x1 + (x2 - x1) * e, y1 + (y2 - y1) * e))
    points = []
    for x, y in raw:
        p = (round(x), round(y))
        if not points or points[-1] != p:
            points.append(p)
    points[-1] = (round(x2), round(y2))
    return points


def end_hover(x, y):
    """Small moves around the end point, finishing on it."""
    x, y = round(x), round(y)
    return [(x + 1, y), (x, y + 1), (x - 1, y), (x, y)]


def perform_drag(x1, y1, x2, y2, duration, *, down, up, move_held, move=None, settle_time=0, hold=HOLD,
                 sleep=time.sleep):
    """Run the drag sequence with the caller's primitives.

    down(x, y) / up(x, y): press / release the button at a point.
    move_held(x, y): move while the button is down (post-message methods set the button flag here).
    move(x, y): move before the press (defaults to move_held).
    duration and settle_time are in seconds."""
    move = move or move_held
    x1, y1, x2, y2 = round(x1), round(y1), round(x2), round(y2)
    move(x1, y1)
    sleep(HOVER)
    down(x1, y1)
    try:
        sleep(hold)
        for x, y in drag_path(x1, y1, x2, y2, duration):
            move_held(x, y)
            sleep(STEP)
        for x, y in end_hover(x2, y2):
            move_held(x, y)
            sleep(0.03)
        if settle_time and settle_time > 0:
            n = max(1, math.ceil(settle_time / 0.1))
            for _ in range(n):
                sleep(settle_time / n)
                move_held(x2, y2)
    finally:
        up(x2, y2)
