import CommonCrypto
import Darwin
import Foundation

enum AgentProtocol {
    static let version = 1
    static let defaultHost = "127.0.0.1"
    static let defaultProjectDir = "/Users/Shared/OK-WW-Official"

    static func stateDir() -> String {
        if let override = ProcessInfo.processInfo.environment["OK_CHILD_SESSION_DIR"], !override.isEmpty {
            try? FileManager.default.createDirectory(atPath: override, withIntermediateDirectories: true)
            return override
        }
        let parent = "/Users/Shared/ok-script"
        let dir = "/Users/Shared/ok-script/child_session"
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        chmod(parent, 0o777)
        chmod(dir, 0o777)
        return dir
    }

    static func currentUserName() -> String {
        if let pw = getpwuid(getuid()), let name = pw.pointee.pw_name {
            return String(cString: name)
        }
        return "\(getuid())"
    }

    static func projectKey(_ projectDir: String) -> String {
        let absPath = URL(fileURLWithPath: projectDir).standardizedFileURL.path
        let data = Data(absPath.utf8)
        var digest = [UInt8](repeating: 0, count: Int(CC_SHA1_DIGEST_LENGTH))
        data.withUnsafeBytes { raw in
            _ = CC_SHA1(raw.baseAddress, CC_LONG(data.count), &digest)
        }
        return digest.prefix(6).map { String(format: "%02x", $0) }.joined()
    }

    static func agentFile(_ projectDir: String) -> String {
        (stateDir() as NSString).appendingPathComponent("\(projectKey(projectDir)).agent.json")
    }

    static func shmFile(_ projectDir: String) -> String {
        (stateDir() as NSString).appendingPathComponent("\(projectKey(projectDir)).frames.shm")
    }

    static func randomTokenHex(byteCount: Int = 16) -> String {
        var bytes = [UInt8](repeating: 0, count: byteCount)
        arc4random_buf(&bytes, byteCount)
        return bytes.map { String(format: "%02x", $0) }.joined()
    }

    static func writeJSONAtomic(path: String, object: [String: Any]) throws {
        let data = try JSONSerialization.data(withJSONObject: object, options: [.prettyPrinted])
        let tmp = "\(path).\(getpid()).tmp"
        try data.write(to: URL(fileURLWithPath: tmp), options: .atomic)
        chmod(tmp, 0o644)
        if rename(tmp, path) != 0 {
            let err = errno
            unlink(tmp)
            throw POSIXError(POSIXErrorCode(rawValue: err) ?? .EIO)
        }
    }

    static func readJSON(path: String) -> [String: Any]? {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)) else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }
}

final class RotatingLogger: @unchecked Sendable {
    static let shared = RotatingLogger()

    private let lock = NSLock()
    private var logPath: String = ""
    private let maxBytes: UInt64 = 2 * 1024 * 1024
    private let formatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    func configure() {
        let dir = AgentProtocol.stateDir()
        let path = (dir as NSString).appendingPathComponent("macos_agent_\(AgentProtocol.currentUserName()).log")
        lock.lock()
        logPath = path
        lock.unlock()
    }

    func log(_ level: String, _ message: String) {
        let line = "\(formatter.string(from: Date())) \(level) OKWWChildAgent: \(message)\n"
        lock.lock()
        defer { lock.unlock() }
        guard !logPath.isEmpty else { return }
        if let attrs = try? FileManager.default.attributesOfItem(atPath: logPath),
           let size = attrs[.size] as? UInt64, size >= maxBytes {
            let backup = logPath + ".1"
            unlink(backup)
            rename(logPath, backup)
        }
        let fd = open(logPath, O_WRONLY | O_CREAT | O_APPEND, 0o644)
        if fd >= 0 {
            _ = line.withCString { ptr in
                Darwin.write(fd, ptr, strlen(ptr))
            }
            fchmod(fd, 0o644)
            Darwin.close(fd)
        }
    }

    func info(_ msg: String) { log("INFO", msg) }
    func warn(_ msg: String) { log("WARNING", msg) }
    func error(_ msg: String) { log("ERROR", msg) }
}

final class SocketConnection {
    let fd: Int32
    private var readBuffer = [UInt8]()
    private var readCursor = 0

    init(fd: Int32) {
        self.fd = fd
        var one: Int32 = 1
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, socklen_t(MemoryLayout<Int32>.size))
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
    }

    deinit {
        Darwin.close(fd)
    }

    func readLine(maxBytes: Int = 1024 * 1024) -> Data? {
        while true {
            if let nlIndex = readBuffer[readCursor...].firstIndex(of: 0x0A) {
                let line = Data(readBuffer[readCursor..<nlIndex])
                readCursor = nlIndex + 1
                if readCursor >= readBuffer.count {
                    readBuffer.removeAll(keepingCapacity: true)
                    readCursor = 0
                } else if readCursor > 65536 {
                    readBuffer.removeFirst(readCursor)
                    readCursor = 0
                }
                return line
            }
            if readBuffer.count - readCursor > maxBytes {
                return nil
            }
            var chunk = [UInt8](repeating: 0, count: 4096)
            let n = Darwin.recv(fd, &chunk, chunk.count, 0)
            if n <= 0 {
                if n < 0 && errno == EINTR { continue }
                return nil
            }
            readBuffer.append(contentsOf: chunk[0..<n])
        }
    }

    @discardableResult
    func sendAll(_ ptr: UnsafeRawPointer, count: Int) -> Bool {
        var sent = 0
        while sent < count {
            let n = Darwin.send(fd, ptr.advanced(by: sent), count - sent, 0)
            if n < 0 {
                if errno == EINTR { continue }
                return false
            }
            if n == 0 { return false }
            sent += n
        }
        return true
    }

    @discardableResult
    func sendMessage(_ reply: [String: Any], payload: Data? = nil) -> Bool {
        var msg = reply
        if let payload, !payload.isEmpty {
            msg["len"] = payload.count
        }
        guard var headerData = try? JSONSerialization.data(withJSONObject: msg) else {
            return false
        }
        headerData.append(0x0A)
        let headerOK = headerData.withUnsafeBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return false }
            return sendAll(base, count: raw.count)
        }
        guard headerOK else { return false }
        if let payload, !payload.isEmpty {
            return payload.withUnsafeBytes { raw -> Bool in
                guard let base = raw.baseAddress else { return false }
                return sendAll(base, count: raw.count)
            }
        }
        return true
    }

    @discardableResult
    func sendMessage(_ reply: [String: Any], rawPointer: UnsafeRawPointer, rawCount: Int) -> Bool {
        var msg = reply
        if rawCount > 0 {
            msg["len"] = rawCount
        }
        guard var headerData = try? JSONSerialization.data(withJSONObject: msg) else {
            return false
        }
        headerData.append(0x0A)
        let headerOK = headerData.withUnsafeBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return false }
            return sendAll(base, count: raw.count)
        }
        guard headerOK else { return false }
        if rawCount > 0 {
            return sendAll(rawPointer, count: rawCount)
        }
        return true
    }
}
