import AppKit
import Darwin

typealias Message = [String: Any]

protocol CommandSession {
    func reset()
    func checkHeldInput()
    func handle(_ req: Message) async throws -> (Message, Data?)
}

final class Session: CommandSession {
    let capture: CaptureEngine
    let input: InputEngine

    init(host: uid_t, hello: Message) throws {
        capture = try CaptureEngine(hostUID: host, hello: hello)
        input = InputEngine(capture: capture)
    }

    func reset() {
        input.releaseAll()
        capture.bound = nil
    }

    func checkHeldInput() {
        if input.holdingInput && (try? capture.checkedTarget()) == nil { reset() }
    }

    func handle(_ req: Message) async throws -> (Message, Data?) {
        let cmd = req["cmd"] as? String ?? ""
        if cmd == "release_all" {
            reset()
            return (["ok": true], nil)
        }
        if cmd == "ping" {
            try capture.preflight()
            return (["ok": true], nil)
        }
        let (target, filter) = try await capture.discover()
        if target != capture.bound { reset() }
        switch cmd {
        case "window_info":
            return (["ok": true, "exists": true, "hwnd": target.id, "pid": target.pid,
                     "width": target.width, "height": target.height, "foreground": target.foreground,
                     "title": target.title], nil)
        case "frame":
            let data = try await capture.snapshot(target, filter: filter)
            capture.bound = target
            capture.capturedAt = ProcessInfo.processInfo.systemUptime
            return (["ok": true, "w": target.width, "h": target.height], data)
        default: break
        }
        _ = try capture.checkedTarget()
        let key = req["key"] as? String ?? ""
        let x = req["x"] as? Int ?? -1, y = req["y"] as? Int ?? -1
        let hold = req["down_time"] as? Double ?? 0.02
        switch cmd {
        case "front": break // Check only. Never activate a different window.
        case "key_down": try input.keyDown(key)
        case "key_up": try input.keyUp(key)
        case "send_key": try input.sendKey(key, downTime: hold)
        case "input_text": try input.inputText(req["text"] as? String ?? "")
        case "click": try input.click(x: x, y: y, key: key, downTime: hold)
        case "mouse_down": try input.mouseDown(x: x, y: y, key: key)
        case "mouse_up": try input.mouseUp(key: key)
        case "move": try input.move(x: x, y: y)
        case "move_relative": try input.moveRelative(dx: req["dx"] as? Int ?? 0, dy: req["dy"] as? Int ?? 0)
        case "scroll": try input.scroll(x: x, y: y, amount: req["amount"] as? Int ?? 0)
        case "swipe":
            try input.swipe(fromX: req["from_x"] as? Int ?? -1, fromY: req["from_y"] as? Int ?? -1,
                            toX: req["to_x"] as? Int ?? -1, toY: req["to_y"] as? Int ?? -1,
                            durationSec: min(5, req["duration"] as? Double ?? 0), settleSec: req["settle_time"] as? Double ?? 0)
        case "quit_game":
            guard let app = NSRunningApplication(processIdentifier: target.pid),
                  app.bundleIdentifier == target.bundle else { throw AgentFailure("target exited") }
            reset()
            return (["ok": app.terminate()], nil)
        default: throw AgentFailure("unsupported command")
        }
        return (["ok": true], nil)
    }
}

func serve(_ connection: SocketConnection, host: uid_t,
           create: (uid_t, Message) throws -> CommandSession = { try Session(host: $0, hello: $1) }) async {
    var session: CommandSession?
    defer { session?.reset() }
    while let line = connection.readLine(onIdle: { session?.checkHeldInput() }) {
        do {
            guard let req = try JSONSerialization.jsonObject(with: line) as? Message
            else { throw AgentFailure("invalid request") }
            if let session {
                let (reply, payload) = try await session.handle(req)
                guard connection.sendMessage(reply, payload: payload) else { return }
            } else {
                guard req["cmd"] as? String == "hello", req["version"] as? Int == 1
                else { throw AgentFailure("expected hello") }
                session = try create(host, req)
                guard connection.sendMessage(["ok": true, "platform": "darwin", "capabilities": ["quit_game"]])
                else { return }
            }
        } catch {
            session?.reset()
            guard connection.sendMessage(["error": error.localizedDescription]) else { return }
        }
    }
}

#if !INTEGRATION_TEST
@main
struct Agent {
    static func main() async throws {
        let args = CommandLine.arguments
        guard args.count == 3, let uid = uid_t(args[2]), uid > 0, uid != getuid()
        else { throw AgentFailure("usage: OKChildAgent /path/to/new.sock HOST_UID (another user)") }
        try await listenForHost(path: args[1], uid: uid)
    }

    static func listenForHost(path: String, uid: uid_t) async throws {
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let size = socklen_t(MemoryLayout<sockaddr_un>.size)
        address.sun_len = UInt8(size)
        let bytes = Array(path.utf8) + [UInt8(0)]
        guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else { throw AgentFailure("path too long") }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        defer { close(fd) }
        let result = withUnsafePointer(to: &address) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(fd, $0, size) }
        }
        guard result == 0 else { throw AgentFailure("socket path unavailable") }
        defer { unlink(path) }
        guard listen(fd, 1) == 0 else { throw AgentFailure("listen failed") }
        while true {
            let client = accept(fd, nil, nil)
            if client < 0 { if errno == EINTR { continue }; return }
            var peer: uid_t = 0, group: gid_t = 0
            guard getpeereid(client, &peer, &group) == 0, peer == uid else { close(client); continue }
            await serve(SocketConnection(fd: client), host: uid)
        }
    }
}
#endif
