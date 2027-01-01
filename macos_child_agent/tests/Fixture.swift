import AppKit
import Darwin

final class HeldInputFixture: CommandSession {
    var held = Set<String>()
    var released = Set<String>()
    func checkHeldInput() {}
    func handle(_ req: Message) async throws -> (Message, Data?) {
        held.insert(req["cmd"] as! String)
        return (["ok": true], nil)
    }
    func reset() {
        released.formUnion(held)
        held.removeAll()
    }
}

@main
struct Fixture {
    static func main() async throws {
        let rect = CGRect(x: 10, y: 20, width: 40, height: 30)
        let a = Target(pid: 8, id: 9, bundle: "fixture", title: "Test", rect: rect, width: 80, height: 60)
        precondition(a.matchesFront(pid: 8, id: 9, bounds: rect))
        precondition(!a.matchesFront(pid: 8, id: 10, bounds: rect))
        precondition(!a.matchesFront(pid: 7, id: 9, bounds: rect))
        precondition(!a.matchesFront(pid: 8, id: 9, bounds: rect.insetBy(dx: 1, dy: 1)))
        let context = CGContext(data: nil, width: 40, height: 30, bitsPerComponent: 8, bytesPerRow: 160,
                                space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        context.setFillColor(red: 1, green: 0, blue: 0, alpha: 1)
        context.fill(CGRect(x: 0, y: 0, width: 40, height: 30))
        let pixels = try CaptureEngine.bgr(context.makeImage()!)
        precondition(pixels == Data(Array(repeating: [UInt8(0), 0, 255], count: 1200).flatMap { $0 }))
        let fixture = HeldInputFixture()
        var pair = [Int32](repeating: -1, count: 2)
        precondition(socketpair(AF_UNIX, SOCK_STREAM, 0, &pair) == 0)
        let sender = SocketConnection(fd: pair[0])
        precondition(sender.sendMessage(["cmd": "hello", "version": 1]))
        precondition(sender.sendMessage(["cmd": "key_down"]))
        precondition(sender.sendMessage(["cmd": "mouse_down"]))
        shutdown(sender.fd, SHUT_WR)
        await serve(SocketConnection(fd: pair[1]), host: getuid()) { _, _ in fixture }
        precondition(fixture.held.isEmpty && fixture.released == ["key_down", "mouse_down"])
        // Same user deliberately fails isolation. No access to the desktop is possible.
        await serve(SocketConnection(fd: Int32(CommandLine.arguments[1])!), host: getuid())
    }
}
