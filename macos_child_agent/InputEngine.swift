import AppKit
import ApplicationServices
import CoreGraphics
import Darwin
import Foundation

/// Native Quartz session-isolated input engine matching Python QuartzForegroundInteraction:
/// - Strict off-console check (stat("/dev/console") != getuid() && kCGSessionOnConsoleKey == false)
/// - Private CGEventSource with zero local-event suppression
/// - Posts strictly to kCGSessionEventTap (never HID tap)
/// - Strips stale kCGEventFlagMaskSecondaryFn on ordinary keys (prevents Fn+Q Quick Note)
/// - Tracks held keys/buttons & owned modifier flags for fail-closed releaseAll()
final class InputEngine: @unchecked Sendable {
    private static let secondaryFnMask: UInt64 = 0x800000
    private static let defaultAppPaths = [
        "/Applications/鸣潮.app",
        "/Applications/Wuthering Waves.app",
    ]

    private static let keyMap: [String: CGKeyCode] = [
        "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05,
        "z": 0x06, "x": 0x07, "c": 0x08, "v": 0x09, "b": 0x0B, "q": 0x0C,
        "w": 0x0D, "e": 0x0E, "r": 0x0F, "y": 0x10, "t": 0x11,
        "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15, "6": 0x16, "5": 0x17,
        "=": 0x18, "9": 0x19, "7": 0x1A, "-": 0x1B, "8": 0x1C, "0": 0x1D,
        "]": 0x1E, "o": 0x1F, "u": 0x20, "[": 0x21, "i": 0x22, "p": 0x23,
        "enter": 0x24, "return": 0x24, "l": 0x25, "j": 0x26, "'": 0x27,
        "k": 0x28, ";": 0x29, "\\": 0x2A, ",": 0x2B, "/": 0x2C, "n": 0x2D,
        "m": 0x2E, ".": 0x2F, "tab": 0x30, "space": 0x31, "`": 0x32,
        "backspace": 0x33, "esc": 0x35, "escape": 0x35,
        "command": 0x37, "cmd": 0x37, "lshift": 0x38, "shift": 0x38,
        "capslock": 0x39, "lalt": 0x3A, "alt": 0x3A, "lctrl": 0x3B,
        "control": 0x3B, "ctrl": 0x3B, "rshift": 0x3C, "ralt": 0x3D, "rctrl": 0x3E,
        "f17": 0x40, "f18": 0x4F, "f19": 0x50, "f20": 0x5A,
        "f5": 0x60, "f6": 0x61, "f7": 0x62, "f3": 0x63, "f8": 0x64, "f9": 0x65,
        "f11": 0x67, "f13": 0x69, "f16": 0x6A, "f14": 0x6B, "f10": 0x6D,
        "f12": 0x6F, "f15": 0x71, "help": 0x72, "home": 0x73,
        "pageup": 0x74, "page_up": 0x74, "delete": 0x75, "forward_delete": 0x75,
        "f4": 0x76, "end": 0x77, "f2": 0x78, "pagedown": 0x79, "page_down": 0x79,
        "f1": 0x7A, "left": 0x7B, "right": 0x7C, "down": 0x7D, "up": 0x7E,
    ]

    private static let fnKeyCodes: Set<CGKeyCode> = [
        0x40, 0x4F, 0x50, 0x5A,
        0x60, 0x61, 0x62, 0x63, 0x64, 0x65, 0x67, 0x69, 0x6A, 0x6B, 0x6D, 0x6F, 0x71,
        0x72, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x7B, 0x7C, 0x7D, 0x7E,
    ]

    private static let modifierBits: [CGKeyCode: (agg: UInt64, side: UInt64, other: UInt64)] = [
        0x38: (0x20000, 0x2, 0x4),       // left Shift
        0x3C: (0x20000, 0x4, 0x2),       // right Shift
        0x3B: (0x40000, 0x1, 0x2000),    // left Control
        0x3E: (0x40000, 0x2000, 0x1),    // right Control
        0x3A: (0x80000, 0x20, 0x40),     // left Option
        0x3D: (0x80000, 0x40, 0x20),     // right Option
        0x37: (0x100000, 0x8, 0x10),     // left Command
        0x36: (0x100000, 0x10, 0x8),     // right Command
    ]

    private let capture: CaptureEngine
    private let allowConsoleSession: Bool
    private let lock = NSRecursiveLock()
    private var privateSource: CGEventSource?
    private var heldKeys = Set<CGKeyCode>()
    private var heldButtons = Set<String>()
    private var modifierState: [CGKeyCode: Bool] = [:]

    init(capture: CaptureEngine, allowConsoleSession: Bool) {
        self.capture = capture
        self.allowConsoleSession = allowConsoleSession
    }

    private func verifyOffConsoleIsolation() throws {
        guard !allowConsoleSession else { return }
        var st = stat()
        guard stat("/dev/console", &st) == 0 else {
            throw NSError(domain: "OKWWChildAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: "MAC_SESSION_ISOLATION_LOST: cannot stat /dev/console"])
        }
        let onConsole = (CGSessionCopyCurrentDictionary() as? [String: Any])?[kCGSessionOnConsoleKey as String] as? Bool
        guard st.st_uid != getuid(), onConsole == false else {
            throw NSError(domain: "OKWWChildAgent", code: 2, userInfo: [NSLocalizedDescriptionKey: "MAC_SESSION_ISOLATION_LOST: agent is running on the physical console"])
        }
    }

    private func eventSource() throws -> CGEventSource {
        if let src = privateSource { return src }
        guard let src = CGEventSource(stateID: .privateState) else {
            throw NSError(domain: "OKWWChildAgent", code: 3, userInfo: [NSLocalizedDescriptionKey: "failed to create private CGEventSource"])
        }
        src.localEventsSuppressionInterval = 0.0
        let allMask = CGEventFilterMask(rawValue: 7)
        src.setLocalEventsFilterDuringSuppressionState(allMask, state: .eventSuppressionStateSuppressionInterval)
        src.setLocalEventsFilterDuringSuppressionState(allMask, state: .eventSuppressionStateRemoteMouseDrag)
        privateSource = src
        return src
    }

    private func ensureForeground(pid: pid_t) throws {
        if NSWorkspace.shared.frontmostApplication?.processIdentifier == pid { return }
        guard let app = NSRunningApplication(processIdentifier: pid) else {
            throw NSError(domain: "OKWWChildAgent", code: 4, userInfo: [NSLocalizedDescriptionKey: "game process not found"])
        }
        _ = app.activate()
        let deadline = Date().addingTimeInterval(0.7)
        while Date() < deadline {
            if NSWorkspace.shared.frontmostApplication?.processIdentifier == pid { return }
            usleep(25_000)
        }
    }

    private func prepareTarget() throws -> (contentRect: CGRect, frameWidth: Int, frameHeight: Int, pid: pid_t) {
        capture.touchActivity()
        guard AXIsProcessTrusted() else {
            throw NSError(domain: "OKWWChildAgent", code: 5, userInfo: [NSLocalizedDescriptionKey: "MAC_ACCESSIBILITY_PERMISSION_REQUIRED"])
        }
        try verifyOffConsoleIsolation()
        guard let geo = capture.currentGeometryForInput() else {
            throw NSError(domain: "OKWWChildAgent", code: 6, userInfo: [NSLocalizedDescriptionKey: "game window not found in macOS child session"])
        }
        try ensureForeground(pid: geo.pid)
        return (geo.contentRect, geo.frameWidth, geo.frameHeight, geo.pid)
    }

    private func mapFramePoint(_ x: Int, _ y: Int, geo: (contentRect: CGRect, frameWidth: Int, frameHeight: Int, pid: pid_t)) -> CGPoint {
        let fx = max(0, min(geo.frameWidth, x))
        let fy = max(0, min(geo.frameHeight, y))
        let gx = geo.contentRect.origin.x + (CGFloat(fx) / max(1, CGFloat(geo.frameWidth))) * geo.contentRect.width
        let gy = geo.contentRect.origin.y + (CGFloat(fy) / max(1, CGFloat(geo.frameHeight))) * geo.contentRect.height
        return CGPoint(x: gx, y: gy)
    }

    private func currentCursorPosition() -> CGPoint {
        CGEvent(source: nil)?.location ?? .zero
    }

    private func applyModifiersAndPost(_ event: CGEvent, ordinary: Bool, transition: (CGKeyCode, Bool)? = nil, stripFn: Bool = false) throws {
        var state = modifierState
        if let transition {
            state[transition.0] = transition.1
        }
        if !state.isEmpty || stripFn {
            let orig = event.flags.rawValue
            var flags = stripFn ? (orig & ~Self.secondaryFnMask) : orig
            var groups: [(UInt64, UInt64)] = []
            for (code, down) in state {
                guard let bits = Self.modifierBits[code] else { continue }
                flags = down ? (flags | bits.side) : (flags & ~bits.side)
                groups.append((bits.agg, bits.side | bits.other))
            }
            for (agg, sides) in groups {
                flags = ((flags & sides) != 0) ? (flags | agg) : (flags & ~agg)
            }
            if !state.isEmpty || flags != orig {
                event.flags = CGEventFlags(rawValue: flags)
            }
        }
        if ordinary {
            try verifyOffConsoleIsolation()
        }
        event.post(tap: .cgSessionEventTap)
        if let transition {
            modifierState[transition.0] = transition.1
        }
    }

    private static func resolveKeyCode(_ rawKey: Any?) throws -> CGKeyCode {
        if let num = rawKey as? Int, num >= 0, num <= 0xFFFF {
            return CGKeyCode(num)
        }
        let s = String(describing: rawKey ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if let code = keyMap[s] {
            return code
        }
        throw NSError(domain: "OKWWChildAgent", code: 7, userInfo: [NSLocalizedDescriptionKey: "unsupported macOS key: \(s)"])
    }

    private static func mouseTypes(_ button: String) -> (down: CGEventType, up: CGEventType, drag: CGEventType, btn: CGMouseButton) {
        switch button.lowercased() {
        case "right": return (.rightMouseDown, .rightMouseUp, .rightMouseDragged, .right)
        case "middle": return (.otherMouseDown, .otherMouseUp, .otherMouseDragged, .center)
        default: return (.leftMouseDown, .leftMouseUp, .leftMouseDragged, .left)
        }
    }

    func bringToFront() -> Bool {
        guard let win = capture.discoverWindow(forceRefresh: true) else { return false }
        guard let app = NSRunningApplication(processIdentifier: win.pid) else { return false }
        let ok = app.activate()
        if ok {
            let deadline = Date().addingTimeInterval(0.6)
            while Date() < deadline {
                if NSWorkspace.shared.frontmostApplication?.processIdentifier == win.pid { return true }
                usleep(25_000)
            }
        }
        return ok
    }

    func launchGame(width: Int, height: Int) -> [String: Any] {
        let hints = capture.currentHints()
        let ws = NSWorkspace.shared
        var targetURL: URL?
        for bid in hints.bundleIdentifiers {
            if let found = ws.urlForApplication(withBundleIdentifier: bid) {
                targetURL = found
                break
            }
        }
        if targetURL == nil {
            for p in Self.defaultAppPaths where FileManager.default.fileExists(atPath: p) {
                targetURL = URL(fileURLWithPath: p)
                break
            }
        }
        guard let url = targetURL else {
            return ["error": "game app not found (checked bundle ids and /Applications)"]
        }

        let cfg = NSWorkspace.OpenConfiguration()
        cfg.arguments = ["-windowed", "-ResX=\(width)", "-ResY=\(height)"]
        cfg.createsNewApplicationInstance = false
        cfg.activates = true

        let sem = DispatchSemaphore(value: 0)
        var launchErr: Error?
        ws.openApplication(at: url, configuration: cfg) { _, error in
            launchErr = error
            sem.signal()
        }
        guard sem.wait(timeout: .now() + 15.0) == .success else {
            return ["error": "timed out waiting for NSWorkspace to launch game"]
        }
        if let launchErr {
            return ["error": "NSWorkspace launch failed: \(launchErr.localizedDescription)"]
        }
        RotatingLogger.shared.info("launched \(url.path) (\(width)x\(height))")
        return ["ok": true]
    }

    func quitGame(force: Bool = false) -> [String: Any] {
        releaseAll()
        capture.stopStreamSync()

        var targetApp: NSRunningApplication?
        if let win = capture.discoverWindow(forceRefresh: true) {
            targetApp = NSRunningApplication(processIdentifier: win.pid)
        }
        if targetApp == nil {
            let hints = capture.currentHints()
            let bundleSet = Set(hints.bundleIdentifiers.map { $0.lowercased() })
            let nameSet = Set(hints.applicationNames.map { $0.lowercased() })
            for app in NSWorkspace.shared.runningApplications {
                let bid = (app.bundleIdentifier ?? "").lowercased()
                let name = (app.localizedName ?? "").lowercased()
                if (!bid.isEmpty && bundleSet.contains(bid)) || (!name.isEmpty && nameSet.contains(name)) {
                    targetApp = app
                    break
                }
            }
        }
        guard let app = targetApp else {
            return ["ok": true, "terminated": false, "reason": "not_running"]
        }
        let pid = app.processIdentifier
        _ = app.terminate()
        let deadline = Date().addingTimeInterval(5.0)
        while Date() < deadline {
            if app.isTerminated {
                RotatingLogger.shared.info("gracefully terminated game pid=\(pid)")
                return ["ok": true, "terminated": true, "pid": Int(pid), "forced": false]
            }
            usleep(100_000)
        }
        if force {
            _ = app.forceTerminate()
            usleep(300_000)
            RotatingLogger.shared.info("force-terminated game pid=\(pid)")
            return ["ok": true, "terminated": app.isTerminated, "pid": Int(pid), "forced": true]
        }
        RotatingLogger.shared.warn("game pid=\(pid) did not exit within 5s after terminate()")
        return ["ok": true, "terminated": false, "pid": Int(pid), "forced": false]
    }

    func click(x: Int, y: Int, key: String, downTime: Double, holdAlt: Bool = false) throws {
        lock.lock()
        defer { lock.unlock() }
        let geo = try prepareTarget()
        let src = try eventSource()
        let m = Self.mouseTypes(key)
        let pt = (x >= 0 && y >= 0) ? mapFramePoint(x, y, geo: geo) : currentCursorPosition()

        var pressedAlt = false
        if holdAlt {
            try keyDown("lalt")
            pressedAlt = true
            // Give 3D games (e.g. Unreal Engine) time to unlock the cursor onto the HUD.
            usleep(60_000)
        }
        defer {
            if pressedAlt {
                usleep(25_000)
                try? keyUp("lalt")
            }
        }

        if x >= 0 && y >= 0,
           let moveEv = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
            try applyModifiersAndPost(moveEv, ordinary: true)
            // Short hover settle so UI frameworks (e.g. Unreal Slate) update button hit-test before mouseDown.
            usleep(22_000)
        }
        guard let downEv = CGEvent(mouseEventSource: src, mouseType: m.down, mouseCursorPosition: pt, mouseButton: m.btn) else {
            throw NSError(domain: "OKWWChildAgent", code: 8, userInfo: [NSLocalizedDescriptionKey: "failed to create mouse down event"])
        }
        try applyModifiersAndPost(downEv, ordinary: true)
        heldButtons.insert(key.lowercased())

        if downTime > 0 {
            usleep(useconds_t(min(5.0, downTime) * 1_000_000))
        }
        if let upEv = CGEvent(mouseEventSource: src, mouseType: m.up, mouseCursorPosition: pt, mouseButton: m.btn) {
            try? applyModifiersAndPost(upEv, ordinary: false)
        }
        heldButtons.remove(key.lowercased())
    }

    func mouseDown(x: Int, y: Int, key: String) throws {
        lock.lock()
        defer { lock.unlock() }
        let geo = try prepareTarget()
        let src = try eventSource()
        let m = Self.mouseTypes(key)
        let pt = (x >= 0 && y >= 0) ? mapFramePoint(x, y, geo: geo) : currentCursorPosition()
        if x >= 0 && y >= 0,
           let moveEv = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
            try applyModifiersAndPost(moveEv, ordinary: true)
        }
        guard let downEv = CGEvent(mouseEventSource: src, mouseType: m.down, mouseCursorPosition: pt, mouseButton: m.btn) else { return }
        try applyModifiersAndPost(downEv, ordinary: true)
        heldButtons.insert(key.lowercased())
    }

    func mouseUp(key: String) throws {
        lock.lock()
        defer { lock.unlock() }
        let btnKey = key.lowercased()
        let src = try eventSource()
        let m = Self.mouseTypes(btnKey)
        let pt = currentCursorPosition()
        if let upEv = CGEvent(mouseEventSource: src, mouseType: m.up, mouseCursorPosition: pt, mouseButton: m.btn) {
            try applyModifiersAndPost(upEv, ordinary: false)
        }
        heldButtons.remove(btnKey)
    }

    func move(x: Int, y: Int) throws {
        lock.lock()
        defer { lock.unlock() }
        let geo = try prepareTarget()
        let src = try eventSource()
        let pt = mapFramePoint(x, y, geo: geo)
        guard let ev = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) else { return }
        try applyModifiersAndPost(ev, ordinary: true)
    }

    func moveRelative(dx: Int, dy: Int) throws {
        lock.lock()
        defer { lock.unlock() }
        let geo = try prepareTarget()
        let src = try eventSource()
        let scaleX = (geo.contentRect.width > 0) ? (CGFloat(geo.frameWidth) / geo.contentRect.width) : 1.0
        let scaleY = (geo.contentRect.height > 0) ? (CGFloat(geo.frameHeight) / geo.contentRect.height) : 1.0
        let cur = currentCursorPosition()
        let pt = CGPoint(x: cur.x + CGFloat(dx) / max(0.01, scaleX), y: cur.y + CGFloat(dy) / max(0.01, scaleY))
        guard let ev = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) else { return }
        try applyModifiersAndPost(ev, ordinary: true)
    }

    func scroll(x: Int, y: Int, amount: Int) throws {
        lock.lock()
        defer { lock.unlock() }
        let geo = try prepareTarget()
        let src = try eventSource()
        if x >= 0 && y >= 0 {
            let pt = mapFramePoint(x, y, geo: geo)
            if let moveEv = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
                try applyModifiersAndPost(moveEv, ordinary: true)
            }
        }
        if amount != 0, let ev = CGEvent(scrollWheelEvent2Source: src, units: .line, wheelCount: 1, wheel1: Int32(amount), wheel2: 0, wheel3: 0) {
            try applyModifiersAndPost(ev, ordinary: true)
        }
    }

    func swipe(fromX: Int, fromY: Int, toX: Int, toY: Int, durationSec: Double, settleSec: Double) throws {
        lock.lock()
        defer { lock.unlock() }
        let geo = try prepareTarget()
        let src = try eventSource()
        let startPt = mapFramePoint(fromX, fromY, geo: geo)
        let endPt = mapFramePoint(toX, toY, geo: geo)

        if let moveEv = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: startPt, mouseButton: .left) {
            try applyModifiersAndPost(moveEv, ordinary: true)
        }
        if let downEv = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: startPt, mouseButton: .left) {
            try applyModifiersAndPost(downEv, ordinary: true)
            heldButtons.insert("left")
        }
        let dur = max(0.0, durationSec)
        let steps = max(1, Int((dur / 0.01).rounded()))
        for i in 1...steps {
            let t = CGFloat(i) / CGFloat(steps)
            let pt = CGPoint(x: startPt.x + (endPt.x - startPt.x) * t, y: startPt.y + (endPt.y - startPt.y) * t)
            if let dragEv = CGEvent(mouseEventSource: src, mouseType: .leftMouseDragged, mouseCursorPosition: pt, mouseButton: .left) {
                try applyModifiersAndPost(dragEv, ordinary: true)
            }
            if dur > 0 {
                usleep(useconds_t((dur / Double(steps)) * 1_000_000))
            }
        }
        if let upEv = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: endPt, mouseButton: .left) {
            try? applyModifiersAndPost(upEv, ordinary: false)
        }
        heldButtons.remove("left")
        if settleSec > 0 {
            usleep(useconds_t(min(5.0, settleSec) * 1_000_000))
        }
    }

    func keyDown(_ rawKey: Any?) throws {
        lock.lock()
        defer { lock.unlock() }
        _ = try prepareTarget()
        let code = try Self.resolveKeyCode(rawKey)
        if heldKeys.contains(code) { return }
        let src = try eventSource()
        guard let ev = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: true) else { return }
        let isMod = Self.modifierBits[code] != nil
        try applyModifiersAndPost(
            ev,
            ordinary: true,
            transition: isMod ? (code, true) : nil,
            stripFn: (!Self.fnKeyCodes.contains(code) && !isMod)
        )
        heldKeys.insert(code)
    }

    func keyUp(_ rawKey: Any?) throws {
        lock.lock()
        defer { lock.unlock() }
        let code = try Self.resolveKeyCode(rawKey)
        let src = try eventSource()
        let isMod = Self.modifierBits[code] != nil
        if isMod { modifierState[code] = false }
        if let ev = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: false) {
            try applyModifiersAndPost(
                ev,
                ordinary: false,
                transition: isMod ? (code, false) : nil,
                stripFn: (!Self.fnKeyCodes.contains(code) && !isMod)
            )
        }
        heldKeys.remove(code)
    }

    func sendKey(_ rawKey: Any?, downTime: Double) throws {
        try keyDown(rawKey)
        if downTime > 0 {
            usleep(useconds_t(min(5.0, downTime) * 1_000_000))
        }
        try keyUp(rawKey)
    }

    func inputText(_ text: String) throws {
        for ch in text {
            try sendKey(String(ch), downTime: 0.02)
        }
    }

    func releaseAll() {
        lock.lock()
        defer { lock.unlock() }
        guard let src = try? eventSource() else {
            heldKeys.removeAll()
            heldButtons.removeAll()
            modifierState.removeAll()
            return
        }
        for code in heldKeys {
            let isMod = Self.modifierBits[code] != nil
            if let ev = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: false) {
                try? applyModifiersAndPost(ev, ordinary: false, transition: isMod ? (code, false) : nil, stripFn: !isMod)
            }
        }
        let pt = currentCursorPosition()
        for btn in heldButtons {
            let m = Self.mouseTypes(btn)
            if let ev = CGEvent(mouseEventSource: src, mouseType: m.up, mouseCursorPosition: pt, mouseButton: m.btn) {
                try? applyModifiersAndPost(ev, ordinary: false)
            }
        }
        heldKeys.removeAll()
        heldButtons.removeAll()
        modifierState.removeAll()
    }
}
