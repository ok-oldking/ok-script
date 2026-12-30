import AppKit
import Darwin
import Foundation

final class ChildAgentServer: @unchecked Sendable {
    let projectDir: String
    let token: String
    let agentPath: String
    let ring: SharedFrameRing
    let capture: CaptureEngine
    let input: InputEngine

    private let exitFlag = NSLock()
    private var shouldExit = false
    private var listenFD: Int32 = -1

    init(projectDir: String, allowConsole: Bool, idleSeconds: TimeInterval) throws {
        self.projectDir = URL(fileURLWithPath: projectDir).standardizedFileURL.path
        self.token = AgentProtocol.randomTokenHex(byteCount: 16)
        self.agentPath = AgentProtocol.agentFile(self.projectDir)
        let shmPath = AgentProtocol.shmFile(self.projectDir)
        self.ring = try SharedFrameRing(path: shmPath)
        self.capture = CaptureEngine(ring: ring, idleTimeoutSeconds: idleSeconds)
        self.input = InputEngine(capture: capture, allowConsoleSession: allowConsole)
    }

    func requestStop() {
        exitFlag.lock()
        shouldExit = true
        let fd = listenFD
        exitFlag.unlock()
        if fd >= 0 {
            Darwin.shutdown(fd, SHUT_RDWR)
            Darwin.close(fd)
        }
    }

    private func isStopping() -> Bool {
        exitFlag.lock()
        defer { exitFlag.unlock() }
        return shouldExit
    }

    private func helloInfo() -> [String: Any] {
        [
            "ok": true,
            "version": AgentProtocol.version,
            "platform": "darwin",
            "impl": "swift-native",
            "capabilities": ["quit_game", "frame_shm", "preview_frame", "release_all"],
            "shm": true,
            "shm_path": ring.path,
            "shm_stride": SharedFrameRing.slotStride,
            "user": AgentProtocol.currentUserName(),
            "uid": Int(getuid()),
            "session": Int(getuid()),
            "elevated": false,
        ]
    }

    private func handleCommand(_ cmd: String, req: [String: Any], conn: SocketConnection) {
        switch cmd {
        case "hello", "ping":
            conn.sendMessage(helloInfo())

        case "configure":
            let spec = (req["macos"] as? [String: Any]) ?? (req["window"] as? [String: Any]) ?? [:]
            capture.updateHints(
                bundles: spec["bundle_identifiers"] as? [String],
                names: spec["application_names"] as? [String],
                patterns: spec["title_patterns"] as? [String]
            )
            conn.sendMessage(["ok": true])

        case "window_info":
            conn.sendMessage(capture.windowInfo())

        case "launch":
            let w = (req["width"] as? NSNumber)?.intValue ?? 1920
            let h = (req["height"] as? NSNumber)?.intValue ?? 1080
            conn.sendMessage(input.launchGame(width: w, height: h))

        case "quit_game":
            let force = (req["force"] as? Bool) ?? false
            conn.sendMessage(input.quitGame(force: force))

        case "front":
            conn.sendMessage(["ok": input.bringToFront()])

        case "frame_shm":
            guard let snap = capture.ensureFrameReady(timeout: 4.0) else {
                if capture.discoverWindow() == nil {
                    conn.sendMessage(["error": "game window not found in the child session"])
                } else {
                    conn.sendMessage(["ok": false, "w": 0, "h": 0])
                }
                return
            }
            if let lastSeq = (req["last_seq"] as? NSNumber)?.uint64Value, lastSeq == snap.seq {
                conn.sendMessage([
                    "ok": true,
                    "shm": true,
                    "unchanged": true,
                    "seq": snap.seq,
                    "w": snap.width,
                    "h": snap.height,
                ])
                return
            }
            conn.sendMessage([
                "ok": true,
                "shm": true,
                "shm_path": ring.path,
                "shm_stride": SharedFrameRing.slotStride,
                "slot": snap.slot,
                "seq": snap.seq,
                "w": snap.width,
                "h": snap.height,
            ])

        case "frame":
            guard capture.ensureFrameReady(timeout: 4.0) != nil else {
                if capture.discoverWindow() == nil {
                    conn.sendMessage(["error": "game window not found in the child session"])
                } else {
                    conn.sendMessage(["ok": false, "w": 0, "h": 0])
                }
                return
            }
            guard let snap = ring.latestSnapshot() else {
                conn.sendMessage(["ok": false, "w": 0, "h": 0])
                return
            }
            let byteCount = snap.rowBytes * snap.height
            conn.sendMessage(
                ["ok": true, "w": snap.width, "h": snap.height, "seq": snap.seq],
                rawPointer: ring.slotPointer(snap.slot),
                rawCount: byteCount
            )

        case "preview_frame":
            guard capture.hasScreenAccess() else {
                conn.sendMessage(["ok": false, "w": 0, "h": 0, "fmt": "jpeg"])
                return
            }
            guard let snap = capture.ensureFrameReady(timeout: 3.0) else {
                conn.sendMessage(["ok": false, "w": 0, "h": 0, "fmt": "jpeg"])
                return
            }
            if let lastSeq = (req["last_seq"] as? NSNumber)?.uint64Value, lastSeq == snap.seq {
                conn.sendMessage([
                    "ok": true,
                    "unchanged": true,
                    "seq": snap.seq,
                    "w": snap.width,
                    "h": snap.height,
                    "fmt": "jpeg",
                ])
                return
            }
            let maxW = (req["max_width"] as? NSNumber)?.intValue ?? 1280
            let qInt = (req["quality"] as? NSNumber)?.intValue ?? 80
            guard let enc = ring.encodePreviewJPEG(maxWidth: maxW, quality: Double(qInt) / 100.0) else {
                conn.sendMessage(["ok": false, "w": 0, "h": 0, "fmt": "jpeg"])
                return
            }
            conn.sendMessage(
                ["ok": true, "seq": enc.seq, "w": enc.width, "h": enc.height, "fmt": "jpeg"],
                payload: enc.data
            )

        case "release_all":
            input.releaseAll()
            conn.sendMessage(["ok": true])

        case "quit":
            conn.sendMessage(["ok": true])
            requestStop()

        case "click", "mouse_down", "mouse_up", "move", "move_relative",
             "scroll", "swipe", "key_down", "key_up", "send_key", "input_text":
            do {
                switch cmd {
                case "click":
                    try input.click(
                        x: (req["x"] as? NSNumber)?.intValue ?? -1,
                        y: (req["y"] as? NSNumber)?.intValue ?? -1,
                        key: (req["key"] as? String) ?? "left",
                        downTime: (req["down_time"] as? NSNumber)?.doubleValue ?? 0.05,
                        holdAlt: (req["hold_alt"] as? Bool) ?? false
                    )
                case "mouse_down":
                    try input.mouseDown(
                        x: (req["x"] as? NSNumber)?.intValue ?? -1,
                        y: (req["y"] as? NSNumber)?.intValue ?? -1,
                        key: (req["key"] as? String) ?? "left"
                    )
                case "mouse_up":
                    try input.mouseUp(key: (req["key"] as? String) ?? "left")
                case "move":
                    try input.move(
                        x: (req["x"] as? NSNumber)?.intValue ?? 0,
                        y: (req["y"] as? NSNumber)?.intValue ?? 0
                    )
                case "move_relative":
                    try input.moveRelative(
                        dx: (req["dx"] as? NSNumber)?.intValue ?? 0,
                        dy: (req["dy"] as? NSNumber)?.intValue ?? 0
                    )
                case "scroll":
                    try input.scroll(
                        x: (req["x"] as? NSNumber)?.intValue ?? -1,
                        y: (req["y"] as? NSNumber)?.intValue ?? -1,
                        amount: (req["amount"] as? NSNumber)?.intValue ?? 0
                    )
                case "swipe":
                    try input.swipe(
                        fromX: (req["from_x"] as? NSNumber)?.intValue ?? 0,
                        fromY: (req["from_y"] as? NSNumber)?.intValue ?? 0,
                        toX: (req["to_x"] as? NSNumber)?.intValue ?? 0,
                        toY: (req["to_y"] as? NSNumber)?.intValue ?? 0,
                        durationSec: (req["duration"] as? NSNumber)?.doubleValue ?? 0.5,
                        settleSec: (req["settle_time"] as? NSNumber)?.doubleValue ?? 0.0
                    )
                case "key_down":
                    try input.keyDown(req["key"])
                case "key_up":
                    try input.keyUp(req["key"])
                case "send_key":
                    try input.sendKey(req["key"], downTime: (req["down_time"] as? NSNumber)?.doubleValue ?? 0.02)
                case "input_text":
                    try input.inputText((req["text"] as? String) ?? "")
                default:
                    break
                }
                conn.sendMessage(["ok": true])
            } catch {
                RotatingLogger.shared.warn("input \(cmd) failed: \(error.localizedDescription)")
                conn.sendMessage(["error": error.localizedDescription])
            }

        default:
            conn.sendMessage(["error": "unknown command \(cmd)"])
        }
    }

    private func serveClient(fd: Int32) {
        let conn = SocketConnection(fd: fd)
        var authed = false
        while !isStopping() {
            var keepGoing = true
            autoreleasepool {
                guard let line = conn.readLine() else {
                    keepGoing = false
                    return
                }
                guard let obj = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any],
                      let cmd = obj["cmd"] as? String else {
                    conn.sendMessage(["error": "invalid json request"])
                    keepGoing = false
                    return
                }
                if !authed {
                    guard cmd == "hello", (obj["token"] as? String) == token else {
                        conn.sendMessage(["error": "unauthorized"])
                        keepGoing = false
                        return
                    }
                    authed = true
                }
                handleCommand(cmd, req: obj, conn: conn)
            }
            if !keepGoing { return }
        }
    }

    func serveForever(port: UInt16 = 0) throws {
        let srv = socket(AF_INET, SOCK_STREAM, 0)
        guard srv >= 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        var one: Int32 = 1
        setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &one, socklen_t(MemoryLayout<Int32>.size))

        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = port.bigEndian
        inet_pton(AF_INET, AgentProtocol.defaultHost, &addr.sin_addr)

        let bound = withUnsafePointer(to: &addr) { ptr -> Int32 in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.bind(srv, sa, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bound == 0 else {
            let err = errno
            Darwin.close(srv)
            throw POSIXError(POSIXErrorCode(rawValue: err) ?? .EADDRINUSE)
        }
        guard Darwin.listen(srv, 16) == 0 else {
            let err = errno
            Darwin.close(srv)
            throw POSIXError(POSIXErrorCode(rawValue: err) ?? .EIO)
        }

        var boundAddr = sockaddr_in()
        var addrLen = socklen_t(MemoryLayout<sockaddr_in>.size)
        _ = withUnsafeMutablePointer(to: &boundAddr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                getsockname(srv, sa, &addrLen)
            }
        }
        let actualPort = Int(UInt16(bigEndian: boundAddr.sin_port))

        exitFlag.lock()
        listenFD = srv
        exitFlag.unlock()

        try AgentProtocol.writeJSONAtomic(
            path: agentPath,
            object: [
                "version": AgentProtocol.version,
                "platform": "darwin",
                "impl": "swift-native",
                "shm": true,
                "shm_path": ring.path,
                "shm_stride": SharedFrameRing.slotStride,
                "port": actualPort,
                "token": token,
                "pid": Int(getpid()),
                "uid": Int(getuid()),
                "user": AgentProtocol.currentUserName(),
                "session": Int(getuid()),
                "elevated": false,
                "project_dir": projectDir,
            ]
        )

        RotatingLogger.shared.info(
            "native Swift child-session agent listening on 127.0.0.1:\(actualPort) "
            + "user=\(AgentProtocol.currentUserName())(uid=\(getuid())) shm=\(ring.path)"
        )

        defer {
            input.releaseAll()
            capture.stopStreamSync()
            if let cur = AgentProtocol.readJSON(path: agentPath),
               (cur["pid"] as? NSNumber)?.intValue == Int(getpid()) {
                unlink(agentPath)
            }
            exitFlag.lock()
            let fd = listenFD
            listenFD = -1
            exitFlag.unlock()
            if fd >= 0 { Darwin.close(fd) }
        }

        while !isStopping() {
            let clientFD = Darwin.accept(srv, nil, nil)
            if clientFD < 0 {
                if errno == EINTR { continue }
                break
            }
            DispatchQueue.global(qos: .userInteractive).async { [weak self] in
                self?.serveClient(fd: clientFD)
            }
        }
    }
}

// MARK: - Entry point

signal(SIGPIPE, SIG_IGN)

// Keep AppKit initialized as a silent LSUIElement accessory app and run the
// main AppKit RunLoop so NSWorkspace.frontmostApplication, NSWindow.contentRect,
// and ScreenCaptureKit stay fresh inside the Aqua user session.
let app = NSApplication.shared
app.setActivationPolicy(.accessory)

RotatingLogger.shared.configure()

var projectDir = ProcessInfo.processInfo.environment["OK_CHILD_SESSION_PROJECT"] ?? AgentProtocol.defaultProjectDir
var port: UInt16 = 0
var allowConsole = false
var idleSeconds: TimeInterval = 8.0

let args = Array(CommandLine.arguments.dropFirst())
var idx = 0
while idx < args.count {
    switch args[idx] {
    case "--project":
        if idx + 1 < args.count { projectDir = args[idx + 1]; idx += 1 }
    case "--port":
        if idx + 1 < args.count, let p = UInt16(args[idx + 1]) { port = p; idx += 1 }
    case "--idle-seconds":
        if idx + 1 < args.count, let s = Double(args[idx + 1]) { idleSeconds = s; idx += 1 }
    case "--allow-console":
        allowConsole = true
    default:
        break
    }
    idx += 1
}

do {
    let server = try ChildAgentServer(
        projectDir: projectDir,
        allowConsole: allowConsole,
        idleSeconds: idleSeconds
    )

    let sigInt = DispatchSource.makeSignalSource(signal: SIGINT, queue: .global())
    sigInt.setEventHandler { server.requestStop() }
    sigInt.resume()
    signal(SIGINT, SIG_IGN)

    let sigTerm = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .global())
    sigTerm.setEventHandler { server.requestStop() }
    sigTerm.resume()
    signal(SIGTERM, SIG_IGN)

    DispatchQueue(label: "org.okww.macos.childagent.server", qos: .userInteractive).async {
        var exitCode: Int32 = 0
        do {
            try server.serveForever(port: port)
        } catch {
            RotatingLogger.shared.error("fatal error: \(error.localizedDescription)")
            fputs("OKWWChildAgent fatal error: \(error.localizedDescription)\n", stderr)
            exitCode = 1
        }
        DispatchQueue.main.async {
            exit(exitCode)
        }
    }

    app.run()
} catch {
    RotatingLogger.shared.error("fatal error: \(error.localizedDescription)")
    fputs("OKWWChildAgent fatal error: \(error.localizedDescription)\n", stderr)
    exit(1)
}
