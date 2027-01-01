import Foundation
import Darwin

final class SocketConnection {
    let fd: Int32
    private var readBuffer = [UInt8]()
    private var readCursor = 0

    init(fd: Int32) {
        self.fd = fd
        var one: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
    }

    deinit {
        Darwin.close(fd)
    }

    func readLine(maxBytes: Int = 1024 * 1024, onIdle: () -> Void) -> Data? {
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
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let ready = poll(&descriptor, 1, 100)
            if ready == 0 { onIdle(); continue }
            if ready < 0 && errno == EINTR { continue }
            guard ready > 0 else { return nil }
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

}
