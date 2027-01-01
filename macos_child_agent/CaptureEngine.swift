import AppKit
import ApplicationServices
import ScreenCaptureKit
import Accelerate

struct AgentFailure: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

struct Target: Equatable {
    let pid: pid_t
    let id: CGWindowID
    let bundle: String
    let title: String
    let rect: CGRect
    let width: Int
    let height: Int

    func matchesFront(pid front: pid_t?, id window: CGWindowID?, bounds: CGRect?) -> Bool {
        front == pid && window == id && bounds == rect
    }

    var foreground: Bool {
        guard let app = NSWorkspace.shared.frontmostApplication,
              app.bundleIdentifier == bundle,
              let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements],
                                                    kCGNullWindowID) as? [[String: Any]],
              let top = list.first(where: { ($0[kCGWindowLayer as String] as? Int) == 0 }),
              top[kCGWindowOwnerPID as String] as? pid_t == pid,
              let bounds = top[kCGWindowBounds as String] as? NSDictionary,
              matchesFront(pid: app.processIdentifier, id: top[kCGWindowNumber as String] as? CGWindowID,
                           bounds: CGRect(dictionaryRepresentation: bounds)),
              (top[kCGWindowName as String] as? String ?? "") == title else { return false }
        return true
    }
}

// The server serializes all requests. A screenshot and its BGR bytes belong to
// exactly one reply. Never publish a frame across a resize, rebind or failure.
final class CaptureEngine {
    let hostUID: uid_t
    let bundles: [String]
    let names: [String]
    let patterns: [NSRegularExpression]
    let minimum: CGSize
    var bound: Target?
    var capturedAt: TimeInterval = 0

    init(hostUID: uid_t, hello: [String: Any]) throws {
        self.hostUID = hostUID
        bundles = hello["bundle_identifiers"] as? [String] ?? []
        names = hello["application_names"] as? [String] ?? []
        minimum = CGSize(width: hello["minimum_width"] as? Double ?? 0,
                         height: hello["minimum_height"] as? Double ?? 0)
        guard !bundles.isEmpty || !names.isEmpty else { throw AgentFailure("missing application identity") }
        patterns = try (hello["title_patterns"] as? [String] ?? []).map {
            try NSRegularExpression(pattern: $0, options: .caseInsensitive)
        }
    }

    func preflight() throws {
        var console = stat()
        let session = CGSessionCopyCurrentDictionary() as? [String: Any]
        guard stat("/dev/console", &console) == 0, console.st_uid == hostUID,
              hostUID != getuid(), session?[kCGSessionOnConsoleKey as String] as? Bool == false
        else { throw AgentFailure("isolated session required") }
        guard CGPreflightScreenCaptureAccess() else { throw AgentFailure("Screen Recording required") }
        guard AXIsProcessTrusted() else { throw AgentFailure("Accessibility required") }
    }

    func checkedTarget() throws -> Target {
        try preflight()
        guard let target = bound, ProcessInfo.processInfo.systemUptime - capturedAt < 2,
              target.foreground else { throw AgentFailure("fresh foreground frame required") }
        return target
    }

    func discover() async throws -> (Target, SCContentFilter) {
        try preflight()
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        let matches = content.windows.filter { window in
            guard window.windowLayer == 0, window.isOnScreen, !window.frame.isEmpty,
                  window.frame.width >= minimum.width, window.frame.height >= minimum.height,
                  let app = window.owningApplication, app.processID != getpid() else { return false }
            let identity = bundles.isEmpty ? names.contains(app.applicationName) : bundles.contains(app.bundleIdentifier)
            let title = window.title ?? ""
            return identity && (patterns.isEmpty || patterns.contains {
                $0.firstMatch(in: title, range: NSRange(title.startIndex..., in: title)) != nil
            })
        }
        guard matches.count == 1, let window = matches.first, let app = window.owningApplication
        else { throw AgentFailure("expected one configured window") }
        let filter = SCContentFilter(desktopIndependentWindow: window)
        let rect = window.frame
        let scale = CGFloat(filter.pointPixelScale)
        let target = Target(pid: app.processID, id: window.windowID, bundle: app.bundleIdentifier,
                            title: window.title ?? "", rect: rect, width: Int((rect.width * scale).rounded()),
                            height: Int((rect.height * scale).rounded()))
        guard (1...8192).contains(target.width), (1...8192).contains(target.height)
        else { throw AgentFailure("unsupported dimensions") }
        return (target, filter)
    }

    func snapshot(_ target: Target, filter: SCContentFilter) async throws -> Data {
        let config = SCStreamConfiguration()
        config.width = target.width
        config.height = target.height
        config.showsCursor = false
        config.ignoreShadowsSingleWindow = true
        let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
        let (after, _) = try await discover()
        guard target == after, image.width == target.width, image.height == target.height
        else { throw AgentFailure("window changed during capture") }
        return try Self.bgr(image)
    }

    static func bgr(_ image: CGImage) throws -> Data {
        let w = image.width, h = image.height
        var pixels = Data(count: w * h * 3)
        try pixels.withUnsafeMutableBytes { (dest: UnsafeMutableRawBufferPointer) in
            let space = CGColorSpaceCreateDeviceRGB()
            let flags = CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.premultipliedFirst.rawValue
            guard let context = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8,
                                          bytesPerRow: w * 4, space: space, bitmapInfo: flags)
            else { throw AgentFailure("failed to allocate capture") }
            context.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
            var src = vImage_Buffer(data: context.data, height: UInt(h), width: UInt(w), rowBytes: w * 4)
            var dst = vImage_Buffer(data: dest.baseAddress, height: UInt(h), width: UInt(w), rowBytes: w * 3)
            guard vImageConvert_RGBA8888toRGB888(&src, &dst, 0) == kvImageNoError
            else { throw AgentFailure("pixel conversion failed") }
        }
        return pixels
    }
}
