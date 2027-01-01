"""Model queued native posts: event creation still sees the previous flags."""

from types import SimpleNamespace

import pytest

import ok.device.interaction_methods.quartz as quartz_module
from ok.device.interaction_methods.quartz import (
    PyObjCQuartzEventSink, QuartzForegroundInteraction, session_isolation_check)
from ok.device.interaction_methods.foreground_safety import ForegroundInputError
from test_quartz_foreground_interaction import FakeCapture, FakePermissionService, FakeSink, FakeTarget


@pytest.fixture(autouse=True)
def console_owner_matches_process(monkeypatch):
    monkeypatch.setattr(quartz_module, 'os', SimpleNamespace(getuid=lambda: 501))
    monkeypatch.setattr(quartz_module, '_console_user_id', lambda: 501)


class QueuedQuartz:
    kCGHIDEventTap = 0
    kCGSessionEventTap = 1
    kCGSessionOnConsoleKey = 'on_console'
    kCGEventSourceStatePrivate = -1
    kCGEventSourceStateHIDSystemState = 1
    kCGEventSourceStateCombinedSessionState = 0
    kCGScrollEventUnitLine = 1
    kCGMouseButtonLeft, kCGMouseButtonRight, kCGMouseButtonCenter = 0, 1, 2
    kCGEventLeftMouseDown, kCGEventLeftMouseUp = 1, 2
    kCGEventRightMouseDown, kCGEventRightMouseUp = 3, 4
    kCGEventMouseMoved, kCGEventLeftMouseDragged, kCGEventRightMouseDragged = 5, 6, 7
    kCGEventOtherMouseDown, kCGEventOtherMouseUp, kCGEventOtherMouseDragged = 25, 26, 27
    kCGEventFlagMaskShift = 1 << 17
    kCGEventFlagMaskControl = 1 << 18
    kCGEventFlagMaskAlternate = 1 << 19
    kCGEventFlagMaskCommand = 1 << 20
    # Public NX_DEVICE* modifier masks; deliberately retain left/right identity.
    modifiers = {
        56: (kCGEventFlagMaskShift, 2, 4),
        60: (kCGEventFlagMaskShift, 4, 2),
        59: (kCGEventFlagMaskControl, 1, 0x2000),
        62: (kCGEventFlagMaskControl, 0x2000, 1),
        58: (kCGEventFlagMaskAlternate, 0x20, 0x40),
        61: (kCGEventFlagMaskAlternate, 0x40, 0x20),
        55: (kCGEventFlagMaskCommand, 8, 0x10),
        54: (kCGEventFlagMaskCommand, 0x10, 8),
    }

    def __init__(self, flags=0):
        self.flags = flags
        self.queue = []
        self.posts = []
        self.fail_up_once = None
        self.on_console = True
        self.taps = []

    def CGSessionCopyCurrentDictionary(self):
        return {self.kCGSessionOnConsoleKey: self.on_console}

    @staticmethod
    def CGEventSourceCreate(_state):
        return object()

    def CGEventCreateKeyboardEvent(self, _source, code, down):
        flags = self.flags
        if code in self.modifiers:
            aggregate, side, other = self.modifiers[code]
            if down:
                flags |= aggregate | side
            else:
                flags &= ~side
                if not flags & other:
                    flags &= ~aggregate
        return {"kind": "key", "code": code, "down": down, "flags": flags}

    def CGEventCreateMouseEvent(self, _source, kind, point, button):
        return {"kind": kind, "point": point, "button": button, "flags": self.flags}

    def CGEventCreateScrollWheelEvent(self, _source, _unit, _axes, amount):
        return {"kind": "scroll", "amount": amount, "flags": self.flags}

    def CGEventSourceKeyState(self, _source, code):
        return bool(self.flags & self.modifiers[code][1])

    @staticmethod
    def CGEventCreate(_source):
        return object()

    @staticmethod
    def CGEventGetLocation(_event):
        return SimpleNamespace(x=100.0, y=100.0)

    @staticmethod
    def CGEventGetFlags(event):
        return event["flags"]

    @staticmethod
    def CGEventSetFlags(event, flags):
        event["flags"] = flags

    def CGEventPost(self, tap, event):
        if (event["kind"] == "key" and not event["down"]
                and event["code"] == self.fail_up_once):
            self.fail_up_once = None
            raise RuntimeError("release failed once")
        self.queue.append(dict(event))
        self.posts.append(dict(event))
        self.taps.append(tap)

    def drain(self):
        for event in self.queue:
            self.flags = event["flags"]
        self.queue.clear()


@pytest.mark.parametrize('on_console, expected_tap', [(True, 0), (False, 1)])
def test_posts_all_event_types_to_the_current_session(on_console, expected_tap):
    q = QueuedQuartz()
    q.on_console = on_console
    source = object()
    q.CGEventSourceCreate = lambda _state: source
    sources = []
    create = q.CGEventCreateMouseEvent
    def mouse(event_source, *args):
        sources.append(event_source)
        return create(event_source, *args)
    q.CGEventCreateMouseEvent = mouse
    sink = PyObjCQuartzEventSink(lambda: None, quartz=q)
    sink.key_event(0, True)
    sink.key_event(0, False)
    sink.mouse_move((5, 6))
    sink.mouse_button('left', True, (5, 6))
    sink.mouse_button('left', False, (5, 6))
    sink.scroll(1)
    assert q.taps == [expected_tap] * 6
    assert sources == ([None] * 3 if on_console else [source] * 3)


@pytest.mark.parametrize('session', [None, {}, {'on_console': None}, {'on_console': 'unknown'}])
def test_ambiguous_session_fails_closed_without_posting(session):
    q = QueuedQuartz()
    q.CGSessionCopyCurrentDictionary = lambda: session
    sink = PyObjCQuartzEventSink(lambda: None, quartz=q)
    with pytest.raises(RuntimeError, match='graphical session'):
        sink.mouse_move((5, 6))
    assert q.posts == []


def test_session_transition_is_rechecked_for_held_release():
    q = QueuedQuartz()
    sink = PyObjCQuartzEventSink(lambda: None, quartz=q)
    sink.mouse_button('left', True, (5, 6))
    q.on_console = False
    sink.mouse_button('left', False, (5, 6))
    assert q.taps == [q.kCGHIDEventTap, q.kCGSessionEventTap]


@pytest.mark.parametrize('current_uid,console_uid,on_console', [
    (501, 501, False), (502, 503, False), (502, 501, True), (502, 501, None)])
def test_isolated_session_rejects_wrong_owner_or_console_session(current_uid, console_uid, on_console):
    q = QueuedQuartz()
    q.on_console = on_console
    check = session_isolation_check(501, quartz=q, getuid=lambda: current_uid,
                                    console_uid=lambda: console_uid)
    with pytest.raises(ForegroundInputError, match='MAC_SESSION_ISOLATION_LOST'):
        check()


@pytest.mark.parametrize('owner', [None, 0, -1, True, '501'])
def test_isolated_session_requires_valid_owner_uid(owner):
    with pytest.raises(ValueError, match='owner_uid'):
        session_isolation_check(owner)


@pytest.mark.parametrize('change', ['console-owner', 'console-session', 'same-user'])
def test_isolated_interaction_stops_on_session_change_and_releases_only_there(change):
    q = QueuedQuartz()
    q.on_console = False
    identity = {'current': 502, 'owner': 501}
    check = session_isolation_check(501, quartz=q, getuid=lambda: identity['current'],
                                    console_uid=lambda: identity['owner'])
    value = QuartzForegroundInteraction(FakeCapture(), FakeTarget(), FakePermissionService(),
        event_sink=FakeSink(), session_check=check, monitor_interval=60)
    value.event_sink = PyObjCQuartzEventSink(value.guard.check, quartz=q, session_check=check)
    try:
        value.on_run()
        value.send_key_down('w')
        if change == 'console-owner':
            identity['owner'] = 503
        elif change == 'console-session':
            q.on_console = True
        else:
            identity['current'] = 501
        with pytest.raises(ForegroundInputError, match='MAC_SESSION_ISOLATION_LOST'):
            value.send_key_down('a')
        assert not value.guard.is_open and not value.held_state.snapshot().keys
        assert [(p['code'], p['down']) for p in q.posts if p['kind'] == 'key'] == [(13, True), (13, False)]
        assert q.taps == [q.kCGSessionEventTap, q.kCGSessionEventTap]
        with pytest.raises(ForegroundInputError):
            value.send_key_down('a')
    finally:
        value.on_destroy()


def test_isolation_rechecked_adjacent_to_post_and_release_never_uses_hid():
    q = QueuedQuartz()
    q.on_console = False
    identity = {'owner': 501}
    check = session_isolation_check(501, quartz=q, getuid=lambda: 502,
                                    console_uid=lambda: identity['owner'])
    def lost_after_guard_check():
        check()
        identity['owner'] = 503
    sink = PyObjCQuartzEventSink(lost_after_guard_check, quartz=q, session_check=check)
    with pytest.raises(ForegroundInputError, match='MAC_SESSION_ISOLATION_LOST'):
        sink.key_event(13, True)
    assert q.posts == []
    q.on_console = True
    sink.key_event(13, False)
    assert q.taps == [q.kCGSessionEventTap]
    assert q.posts[0]['down'] is False


def test_watchdog_releases_held_input_when_console_owner_changes_without_next_command():
    import threading
    q = QueuedQuartz()
    q.on_console = False
    identity = {'owner': 501}
    notified = threading.Event()
    check = session_isolation_check(501, quartz=q, getuid=lambda: 502,
                                    console_uid=lambda: identity['owner'])
    value = QuartzForegroundInteraction(FakeCapture(), FakeTarget(), FakePermissionService(),
        event_sink=FakeSink(), session_check=check, monitor_interval=.005,
        on_invalidated=lambda _: notified.set())
    value.event_sink = PyObjCQuartzEventSink(value.guard.check, quartz=q, session_check=check)
    try:
        value.on_run()
        value.send_key_down('w')
        identity['owner'] = 503
        assert notified.wait(.5)
        assert not value.guard.is_open and not value.held_state.snapshot().keys
        assert [(p['code'], p['down']) for p in q.posts if p['kind'] == 'key'] == [(13, True), (13, False)]
        assert q.taps == [q.kCGSessionEventTap, q.kCGSessionEventTap]
    finally:
        value.on_destroy()


def test_on_console_report_with_different_console_owner_uses_session_tap(monkeypatch):
    q = QueuedQuartz()
    monkeypatch.setattr(quartz_module, '_console_user_id', lambda: 502)
    sink = PyObjCQuartzEventSink(lambda: None, quartz=q)
    sink.mouse_move((5, 6))
    assert q.taps == [q.kCGSessionEventTap]


def test_console_owner_change_routes_held_release_to_session(monkeypatch):
    q = QueuedQuartz()
    sink = PyObjCQuartzEventSink(lambda: None, quartz=q)
    sink.mouse_button('left', True, (5, 6))
    monkeypatch.setattr(quartz_module, '_console_user_id', lambda: 502)
    sink.mouse_button('left', False, (5, 6))
    assert q.taps == [q.kCGHIDEventTap, q.kCGSessionEventTap]


def test_console_owner_unavailable_fails_closed_without_hid(monkeypatch):
    q = QueuedQuartz()
    def unavailable():
        raise OSError('console unavailable')
    monkeypatch.setattr(quartz_module, '_console_user_id', unavailable)
    sink = PyObjCQuartzEventSink(lambda: None, quartz=q)
    with pytest.raises(OSError, match='console unavailable'):
        sink.mouse_move((5, 6))
    assert q.posts == []


@pytest.mark.parametrize("keys", [("shift",), ("shift", "f2"), ("shift", "alt"),
                                  ("lshift", "rshift")])
def test_release_all_does_not_reintroduce_owned_modifiers(keys):
    q = QueuedQuartz()
    value = QuartzForegroundInteraction(
        FakeCapture(), FakeTarget(), FakePermissionService(), event_sink=FakeSink())
    value.event_sink = PyObjCQuartzEventSink(value.guard.check, quartz=q)
    value.on_run()
    try:
        for key in keys:
            value.send_key_down(key)
            q.drain()
        value.mouse_down(key="right")
        value.mouse_down(key="middle")
        q.drain()
        value.stop()
        q.drain()
        assert q.flags == 0
        assert value.held_state.snapshot().keys == ()
        assert value.held_state.snapshot().buttons == ()
    finally:
        value.on_destroy()


@pytest.fixture
def queued_interaction():
    q = QueuedQuartz()
    value = QuartzForegroundInteraction(
        FakeCapture(), FakeTarget(), FakePermissionService(), event_sink=FakeSink())
    value.event_sink = PyObjCQuartzEventSink(value.guard.check, quartz=q)
    value.on_run()
    yield value, q
    value.on_destroy()


@pytest.mark.parametrize("next_event", ["mouse-up", "key-up", "key-down", "move", "scroll"])
def test_normal_modifier_up_cannot_be_reintroduced_by_next_event(queued_interaction, next_event):
    value, q = queued_interaction
    value.send_key_down("shift")
    value.send_key_down("f2")
    value.mouse_down(key="right")
    q.drain()
    value.send_key_up("shift")  # Do not drain before the next event is created.
    if next_event == "mouse-up":
        value.mouse_up(key="right")
    elif next_event == "key-up":
        value.send_key_up("f2")
    elif next_event == "key-down":
        value.send_key_down("w")
    elif next_event == "move":
        value.move(10, 10)
    else:
        value.scroll(-1, -1, 1)
    q.drain()
    assert q.flags == 0


@pytest.mark.parametrize("baseline", [0x10000 | 0x100000 | 0x8, 0x20000 | 0x4])
def test_unowned_modifiers_and_opposite_physical_side_are_preserved(queued_interaction, baseline):
    value, q = queued_interaction
    q.flags = baseline
    value.send_key_down("lshift")
    q.drain()
    value.mouse_down(key="right")
    q.drain()
    value.stop()
    q.drain()
    assert q.flags == baseline


def test_acknowledged_release_retires_override_before_new_physical_input(queued_interaction):
    value, q = queued_interaction
    value.send_key_down("shift")
    q.drain()
    value.send_key_up("shift")
    q.drain()
    value.move(10, 10)  # Observe both sources up, retiring the pending side.
    q.drain()
    q.flags = 0x20000 | 0x2  # A later independent physical left Shift.
    value.move(20, 20)
    q.drain()
    assert q.flags == 0x20000 | 0x2


def test_rapid_modifier_chord_uses_intended_state_before_native_drain(queued_interaction):
    value, q = queued_interaction
    value.send_key_down("shift")
    value.send_key_down("alt")
    q.drain()
    assert q.flags == 0x20000 | 0x2 | 0x80000 | 0x20
    value.stop()
    q.drain()
    assert q.flags == 0


def test_failed_modifier_release_is_not_reasserted_by_remaining_cleanup(queued_interaction):
    value, q = queued_interaction
    value.send_key_down("shift")
    value.mouse_down(key="right")
    q.drain()
    q.fail_up_once = 56
    before = len(q.posts)
    assert not value.release_all()
    q.drain()
    assert q.flags == 0
    assert value.held_state.snapshot().keys == ()
    assert value.held_state.snapshot().buttons == ()
    assert [event["kind"] for event in q.posts[before:]] == [q.kCGEventRightMouseUp]


def test_rejected_modifier_down_does_not_poison_sink_state(queued_interaction):
    value, q = queued_interaction
    value.event_sink._pre_post_check = lambda: (_ for _ in ()).throw(RuntimeError("denied"))
    with pytest.raises(RuntimeError, match="denied"):
        value.event_sink.key_event(56, True)
    assert value.event_sink._modifier_state == {}
    assert q.posts == []


def test_private_source_clears_local_event_suppression_on_isolated_session():
    q = QueuedQuartz()
    q.on_console = False
    intervals = []
    filters = []
    q.kCGEventFilterMaskPermitAllEvents = 7
    q.kCGEventSuppressionStateSuppressionInterval = 0
    q.kCGEventSuppressionStateRemoteMouseDrag = 1
    q.CGEventSourceSetLocalEventsSuppressionInterval = lambda src, sec: intervals.append((src, sec))
    q.CGEventSourceSetLocalEventsFilterDuringSuppressionState = (
        lambda src, mask, state: filters.append((src, mask, state)))
    sink = PyObjCQuartzEventSink(lambda: None, quartz=q)
    sink.mouse_move((10, 20))
    sink.mouse_move((12, 22))
    assert len(intervals) == 1 and intervals[0][1] == 0.0
    assert [(m, s) for _, m, s in filters] == [(7, 0), (7, 1)]


def test_ordinary_key_strips_stale_secondary_fn_flag_while_function_key_keeps_it():
    q = QueuedQuartz(flags=0x20800000)
    q.on_console = False
    sink = PyObjCQuartzEventSink(lambda: None, quartz=q)
    sink.key_event(0x0C, True)   # 'q' must never carry SecondaryFn (Globe+Q Quick Note)
    sink.key_event(0x0C, False)
    sink.key_event(0x7A, True)   # F1 legitimately keeps SecondaryFn
    assert q.posts[0]["flags"] & 0x800000 == 0
    assert q.posts[1]["flags"] & 0x800000 == 0
    assert q.posts[2]["flags"] & 0x800000 == 0x800000


def test_macos_permission_backend_caches_granted_briefly_and_never_caches_denied():
    from ok.device.services.macos_permissions import MacOSPermissionBackend
    from ok.device.services.permissions import PermissionKind

    now = [100.0]
    calls = {"screen": 0, "ax": 0}
    granted = {"screen": True, "ax": True}

    backend = object.__new__(MacOSPermissionBackend)
    backend._quartz = SimpleNamespace(
        CGPreflightScreenCaptureAccess=lambda: (calls.__setitem__("screen", calls["screen"] + 1) or granted["screen"]))
    backend._application_services = SimpleNamespace(
        AXIsProcessTrusted=lambda: (calls.__setitem__("ax", calls["ax"] + 1) or granted["ax"]))
    backend._granted_ttl = 0.25
    backend._monotonic = lambda: now[0]
    backend._granted_until = {}
    import threading
    backend._cache_lock = threading.Lock()

    assert backend.preflight(PermissionKind.ACCESSIBILITY) is True
    assert backend.preflight(PermissionKind.ACCESSIBILITY) is True
    assert calls["ax"] == 1
    now[0] += 0.30
    granted["ax"] = False
    assert backend.preflight(PermissionKind.ACCESSIBILITY) is False
    assert backend.preflight(PermissionKind.ACCESSIBILITY) is False
    assert calls["ax"] == 3  # denied is never cached
    granted["ax"] = True
    assert backend.preflight(PermissionKind.ACCESSIBILITY) is True
    backend.invalidate()
    assert backend.preflight(PermissionKind.ACCESSIBILITY) is True
    assert calls["ax"] == 5
