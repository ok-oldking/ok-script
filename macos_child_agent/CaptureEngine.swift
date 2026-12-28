import AppKit
import ApplicationServices
import CoreGraphics
import CoreMedia
import Foundation
import ScreenCaptureKit

struct WindowMatchHints {
    var bundleIdentifiers: [String]
    var applicationNames: [String]
    var titlePatterns: [String]

    static let defaultGame = WindowMatchHints(
        bundleIdentifiers: ["com.kurogame.mingchao", "com.kurogame.wutheringwaves"],
        applicationNames: ["鸣潮", "鳴潮", "Wuthering Waves"],
        titlePatterns: ["^(?:鸣潮|鳴潮|Wuthering Waves)(?:\\s.*)?$"]
    )
}

struct DiscoveredWindow {
    let windowID: CGWindowID
    let pid: pid_t
    let title: String
    let appName: String
    let bundleIdentifier: String
    let outerFrame: CGRect        // macOS global logical points (top-left origin)
    let localContentRect: CGRect  // stream-local logical points (excluding titlebar)
    let globalContentRect: CGRect // global logical points (excluding titlebar)
}

private final class StreamOutputHandler: NSObject, SCStreamOutput, SCStreamDelegate {
    private let onSample: (CMSampleBuffer) -> Void
    private let onStopped: (Error?) -> Void

    init(onSample: @escaping (CMSampleBuffer) -> Void, onStopped: @escaping (Error?) -> Void) {
        self.onSample = onSample
        self.onStopped = onStopped
        super.init()
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen else { return }
        autoreleasepool {
            onSample(sampleBuffer)
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        onStopped(error)
    }
}

/// Native ScreenCaptureKit window capture engine writing directly into SharedFrameRing
/// with automatic idle sleep so standby CPU stays at 0.0%.
final class CaptureEngine: @unchecked Sendable {
    let ring: SharedFrameRing
    private let idleTimeoutSeconds: TimeInterval
    private let lock = NSLock()
    private let sampleQueue = DispatchQueue(label: "org.okww.macos.childagent.samples", qos: .userInteractive)
    private let lifecycleQueue = DispatchQueue(label: "org.okww.macos.childagent.capture", qos: .userInitiated)

    private var hints = WindowMatchHints.defaultGame
    private var stream: SCStream?
    private var outputHandler: StreamOutputHandler?
    private var boundWindowID: CGWindowID = 0
    private var boundPID: pid_t = 0
    private var localContentRect: CGRect = .zero
    private var globalContentRect: CGRect = .zero
    private var displayScale: CGFloat = 2.0
    private var lastActivityMono: TimeInterval = 0
    private var idleTimer: DispatchSourceTimer?
    private var cachedWindow: DiscoveredWindow?
    private var cachedWindowAt: TimeInterval = 0
    private var screenGrantedUntil: TimeInterval = 0
    private var inputGrantedUntil: TimeInterval = 0
    private let firstFrameSem = DispatchSemaphore(value: 0)
    private var waitingForFirstFrame = false

    init(ring: SharedFrameRing, idleTimeoutSeconds: TimeInterval = 8.0) {
        self.ring = ring
        self.idleTimeoutSeconds = max(2.0, idleTimeoutSeconds)
        startIdleWatchdog()
    }

    deinit {
        idleTimer?.cancel()
        stopStreamSync()
    }

    var isStreamActive: Bool {
        lock.lock()
        defer { lock.unlock() }
        return stream != nil
    }

    func updateHints(bundles: [String]?, names: [String]?, patterns: [String]?) {
        lock.lock()
        if let bundles, !bundles.isEmpty { hints.bundleIdentifiers = bundles }
        if let names, !names.isEmpty { hints.applicationNames = names }
        if let patterns, !patterns.isEmpty { hints.titlePatterns = patterns }
        cachedWindow = nil
        lock.unlock()
    }

    func currentHints() -> WindowMatchHints {
        lock.lock()
        defer { lock.unlock() }
        return hints
    }

    func touchActivity() {
        lock.lock()
        lastActivityMono = ProcessInfo.processInfo.systemUptime
        lock.unlock()
    }

    func hasScreenAccess() -> Bool {
        let now = ProcessInfo.processInfo.systemUptime
        lock.lock()
        if screenGrantedUntil > now {
            lock.unlock()
            return true
        }
        lock.unlock()
        let ok = CGPreflightScreenCaptureAccess()
        lock.lock()
        screenGrantedUntil = ok ? (now + 0.5) : 0
        lock.unlock()
        return ok
    }

    func hasInputAccess() -> Bool {
        let now = ProcessInfo.processInfo.systemUptime
        lock.lock()
        if inputGrantedUntil > now {
            lock.unlock()
            return true
        }
        lock.unlock()
        let ok = AXIsProcessTrusted()
        lock.lock()
        inputGrantedUntil = ok ? (now + 0.5) : 0
        lock.unlock()
        return ok
    }

    /// Fast, non-prompting window discovery using CGWindowList + NSWorkspace.
    func discoverWindow(forceRefresh: Bool = false) -> DiscoveredWindow? {
        guard hasScreenAccess() else { return nil }
        let now = ProcessInfo.processInfo.systemUptime
        lock.lock()
        let currentHints = hints
        if !forceRefresh, let cached = cachedWindow, (now - cachedWindowAt) < 0.4 {
            lock.unlock()
            return cached
        }
        lock.unlock()

        let runningApps = NSWorkspace.shared.runningApplications
        let bundleSet = Set(currentHints.bundleIdentifiers.map { $0.lowercased() })
        let nameSet = Set(currentHints.applicationNames.map { $0.lowercased() })

        var appByPid: [pid_t: NSRunningApplication] = [:]
        for app in runningApps {
            let bid = (app.bundleIdentifier ?? "").lowercased()
            let name = (app.localizedName ?? "").lowercased()
            if (!bid.isEmpty && bundleSet.contains(bid)) || (!name.isEmpty && nameSet.contains(name)) {
                appByPid[app.processIdentifier] = app
            }
        }
        if appByPid.isEmpty {
            lock.lock()
            cachedWindow = nil
            cachedWindowAt = now
            lock.unlock()
            return nil
        }

        guard let rawList = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }

        let regexes: [NSRegularExpression] = currentHints.titlePatterns.compactMap {
            try? NSRegularExpression(pattern: $0, options: [.caseInsensitive])
        }

        var best: DiscoveredWindow?
        var bestArea: CGFloat = 0

        for entry in rawList {
            guard let pidNum = entry[kCGWindowOwnerPID as String] as? NSNumber,
                  let app = appByPid[pid_t(pidNum.int32Value)],
                  let layerNum = entry[kCGWindowLayer as String] as? NSNumber,
                  layerNum.intValue == 0,
                  let widNum = entry[kCGWindowNumber as String] as? NSNumber,
                  let boundsDict = entry[kCGWindowBounds as String] as? NSDictionary,
                  let outer = CGRect(dictionaryRepresentation: boundsDict),
                  outer.width >= 320, outer.height >= 200 else {
                continue
            }

            let title = (entry[kCGWindowName as String] as? String) ?? (app.localizedName ?? "")
            if !regexes.isEmpty && !title.isEmpty {
                let nsRange = NSRange(title.startIndex..<title.endIndex, in: title)
                let matched = regexes.contains { $0.firstMatch(in: title, range: nsRange) != nil }
                if !matched { continue }
            }

            let area = outer.width * outer.height
            if area > bestArea {
                let (localRect, globalRect) = Self.computeContentRegion(outer: outer)
                best = DiscoveredWindow(
                    windowID: CGWindowID(widNum.uint32Value),
                    pid: pid_t(pidNum.int32Value),
                    title: title.isEmpty ? (app.localizedName ?? "鸣潮") : title,
                    appName: app.localizedName ?? "鸣潮",
                    bundleIdentifier: app.bundleIdentifier ?? "",
                    outerFrame: outer,
                    localContentRect: localRect,
                    globalContentRect: globalRect
                )
                bestArea = area
            }
        }

        lock.lock()
        cachedWindow = best
        cachedWindowAt = now
        lock.unlock()
        return best
    }

    static func computeContentRegion(outer: CGRect) -> (local: CGRect, global: CGRect) {
        let content = NSWindow.contentRect(
            forFrameRect: NSRect(x: 0, y: 0, width: outer.width, height: outer.height),
            styleMask: .titled
        )
        let topInset = max(0, outer.height - content.origin.y - content.size.height)
        let local = CGRect(x: content.origin.x, y: topInset, width: content.size.width, height: content.size.height)
        let global = CGRect(
            x: outer.origin.x + local.origin.x,
            y: outer.origin.y + local.origin.y,
            width: local.width,
            height: local.height
        )
        return (local, global)
    }

    func windowInfo() -> [String: Any] {
        let screenOK = hasScreenAccess()
        let inputOK = hasInputAccess()
        var info: [String: Any] = [
            "platform": "darwin",
            "impl": "swift-native",
            "user": AgentProtocol.currentUserName(),
            "uid": Int(getuid()),
            "session": Int(getuid()),
            "elevated": false,
            "screen_access": screenOK,
            "input_access": inputOK,
            "hwnd": 0,
            "exists": false,
            "stream_active": isStreamActive,
        ]
        guard screenOK, let win = discoverWindow() else {
            return info
        }
        let frontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? 0
        var w = Int((win.localContentRect.width * effectiveScale(for: win.outerFrame)).rounded())
        var h = Int((win.localContentRect.height * effectiveScale(for: win.outerFrame)).rounded())
        if let snap = ring.latestSnapshot(), boundWindowID == win.windowID {
            w = snap.width
            h = snap.height
        }
        info["exists"] = true
        info["hwnd"] = Int(win.windowID)
        info["pid"] = Int(win.pid)
        info["title"] = win.title
        info["width"] = w
        info["height"] = h
        info["foreground"] = (frontPid == win.pid)
        info["bundle_identifier"] = win.bundleIdentifier
        return info
    }

    func currentGeometryForInput() -> (contentRect: CGRect, frameWidth: Int, frameHeight: Int, pid: pid_t, windowID: CGWindowID)? {
        lock.lock()
        let activeStream = (stream != nil)
        let rect = globalContentRect
        let wid = boundWindowID
        let pid = boundPID
        lock.unlock()

        if activeStream, rect.width > 0, rect.height > 0, let snap = ring.latestSnapshot() {
            return (rect, snap.width, snap.height, pid, wid)
        }
        guard let win = discoverWindow(forceRefresh: true) else { return nil }
        let scale = effectiveScale(for: win.outerFrame)
        let fw = Int((win.localContentRect.width * scale).rounded())
        let fh = Int((win.localContentRect.height * scale).rounded())
        return (win.globalContentRect, fw, fh, win.pid, win.windowID)
    }

    private func effectiveScale(for outer: CGRect) -> CGFloat {
        var bestScale: CGFloat = 2.0
        var bestArea: CGFloat = 0
        for screen in NSScreen.screens {
            // Convert AppKit bottom-left screen frame only approximately; fallback to largest backingScaleFactor.
            let area = screen.frame.width * screen.frame.height
            if area > bestArea {
                bestArea = area
                bestScale = max(1.0, screen.backingScaleFactor)
            }
        }
        return bestScale
    }

    /// Ensures the ScreenCaptureKit stream is running for the current game window and
    /// at least one frame has landed in the SharedFrameRing.
    func ensureFrameReady(timeout: TimeInterval = 4.0) -> SharedFrameRing.SnapshotInfo? {
        touchActivity()
        guard hasScreenAccess() else { return nil }
        guard let win = discoverWindow() else {
            stopStreamSync()
            return nil
        }

        lock.lock()
        let alreadyBound = (stream != nil && boundWindowID == win.windowID && boundPID == win.pid)
        lock.unlock()

        if alreadyBound, let snap = ring.latestSnapshot() {
            let ageSec = Double(DispatchTime.now().uptimeNanoseconds &- snap.timestampNs) / 1_000_000_000.0
            if ageSec < 2.0 {
                return snap
            }
        }

        let started = lifecycleQueue.sync { () -> Bool in
            self.startStreamIfNeeded(target: win, timeout: min(timeout, 4.0))
        }
        guard started else { return nil }

        if let snap = ring.latestSnapshot() {
            let ageSec = Double(DispatchTime.now().uptimeNanoseconds &- snap.timestampNs) / 1_000_000_000.0
            if ageSec < 2.0 {
                return snap
            }
        }

        let deadline = Date().addingTimeInterval(min(timeout, 3.0))
        while Date() < deadline {
            if let snap = ring.latestSnapshot() {
                let ageSec = Double(DispatchTime.now().uptimeNanoseconds &- snap.timestampNs) / 1_000_000_000.0
                if ageSec < 2.0 { return snap }
            }
            _ = firstFrameSem.wait(timeout: .now() + 0.05)
        }
        return ring.latestSnapshot()
    }

    private func startStreamIfNeeded(target: DiscoveredWindow, timeout: TimeInterval) -> Bool {
        lock.lock()
        if stream != nil && boundWindowID == target.windowID && boundPID == target.pid {
            lock.unlock()
            return true
        }
        lock.unlock()

        stopStreamLockedOnLifecycle()

        // Fetch SCShareableContent once to bind SCWindow & exact SCDisplay scale.
        let contentSem = DispatchSemaphore(value: 0)
        var shareable: SCShareableContent?
        var fetchErr: Error?
        SCShareableContent.getExcludingDesktopWindows(true, onScreenWindowsOnly: true) { content, error in
            shareable = content
            fetchErr = error
            contentSem.signal()
        }
        guard contentSem.wait(timeout: .now() + timeout) == .success, let content = shareable else {
            if let fetchErr {
                RotatingLogger.shared.warn("SCShareableContent failed: \(fetchErr.localizedDescription)")
            }
            return false
        }

        guard let scWindow = content.windows.first(where: { $0.windowID == target.windowID }) else {
            return false
        }

        let outer = scWindow.frame
        let (localRect, globalRect) = Self.computeContentRegion(outer: outer)
        let scale = Self.displayScale(displays: content.displays, windowFrame: outer)
        let outW = max(1, Int((localRect.width * scale).rounded()))
        let outH = max(1, Int((localRect.height * scale).rounded()))

        let cfg = SCStreamConfiguration()
        cfg.width = outW
        cfg.height = outH
        cfg.sourceRect = localRect
        cfg.destinationRect = CGRect(x: 0, y: 0, width: outW, height: outH)
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: 24)
        cfg.queueDepth = 2
        cfg.showsCursor = false
        cfg.capturesAudio = false
        cfg.scalesToFit = true
        cfg.ignoreShadowsSingleWindow = true
        if #available(macOS 14.0, *) {
            cfg.captureResolution = .automatic
        }

        let filter = SCContentFilter(desktopIndependentWindow: scWindow)
        let handler = StreamOutputHandler(
            onSample: { [weak self] sampleBuffer in
                self?.handleSampleBuffer(sampleBuffer)
            },
            onStopped: { [weak self] error in
                RotatingLogger.shared.warn("SCStream stopped: \(error?.localizedDescription ?? "unknown")")
                self?.lifecycleQueue.async {
                    self?.stopStreamLockedOnLifecycle()
                }
            }
        )

        let newStream = SCStream(filter: filter, configuration: cfg, delegate: handler)
        do {
            try newStream.addStreamOutput(handler, type: .screen, sampleHandlerQueue: sampleQueue)
        } catch {
            RotatingLogger.shared.error("addStreamOutput failed: \(error.localizedDescription)")
            return false
        }

        lock.lock()
        self.localContentRect = localRect
        self.globalContentRect = globalRect
        self.displayScale = scale
        self.boundWindowID = target.windowID
        self.boundPID = target.pid
        self.waitingForFirstFrame = true
        lock.unlock()

        let startSem = DispatchSemaphore(value: 0)
        var startErr: Error?
        newStream.startCapture { error in
            startErr = error
            startSem.signal()
        }
        guard startSem.wait(timeout: .now() + timeout) == .success, startErr == nil else {
            RotatingLogger.shared.error("SCStream startCapture failed: \(startErr?.localizedDescription ?? "timeout")")
            return false
        }

        lock.lock()
        self.stream = newStream
        self.outputHandler = handler
        self.lastActivityMono = ProcessInfo.processInfo.systemUptime
        lock.unlock()
        RotatingLogger.shared.info("SCStream started wid=\(target.windowID) \(outW)x\(outH) scale=\(scale)")
        return true
    }

    private static func displayScale(displays: [SCDisplay], windowFrame: CGRect) -> CGFloat {
        var bestArea: CGFloat = 0
        var selected: SCDisplay?
        for d in displays {
            let inter = d.frame.intersection(windowFrame)
            let area = inter.isNull ? 0 : (inter.width * inter.height)
            if area > bestArea {
                bestArea = area
                selected = d
            }
        }
        guard let display = selected ?? displays.first else { return 2.0 }
        let targetID = display.displayID
        for screen in NSScreen.screens {
            if let num = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber,
               CGDirectDisplayID(num.uint32Value) == targetID {
                return max(1.0, screen.backingScaleFactor)
            }
        }
        if let mode = CGDisplayCopyDisplayMode(targetID), display.frame.width > 0 {
            let s = CGFloat(mode.pixelWidth) / display.frame.width
            if s.isFinite && s >= 1.0 { return s }
        }
        return 2.0
    }

    private func handleSampleBuffer(_ sampleBuffer: CMSampleBuffer) {
        guard CMSampleBufferIsValid(sampleBuffer), CMSampleBufferDataIsReady(sampleBuffer) else { return }
        guard let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
              let info = attachments.first,
              let statusRaw = info[.status] as? Int,
              statusRaw == SCFrameStatus.complete.rawValue else {
            return
        }
        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }

        // Keep globalContentRect synced if window moved.
        if let screenRectDict = info[.screenRect] as? NSDictionary,
           let screenRect = CGRect(dictionaryRepresentation: screenRectDict) {
            lock.lock()
            globalContentRect = CGRect(
                x: screenRect.origin.x + localContentRect.origin.x,
                y: screenRect.origin.y + localContentRect.origin.y,
                width: localContentRect.width,
                height: localContentRect.height
            )
            lock.unlock()
        }

        CVPixelBufferLockBaseAddress(pixelBuffer, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(pixelBuffer, .readOnly) }

        guard let baseAddr = CVPixelBufferGetBaseAddress(pixelBuffer) else { return }
        let width = CVPixelBufferGetWidth(pixelBuffer)
        let height = CVPixelBufferGetHeight(pixelBuffer)
        let bytesPerRow = CVPixelBufferGetBytesPerRow(pixelBuffer)
        guard width > 0, height > 0, bytesPerRow >= width * 4 else { return }

        var cropX = 0
        var cropY = 0
        var cropW = width
        var cropH = height
        if let contentRectDict = info[.contentRect] as? NSDictionary,
           let contentRect = CGRect(dictionaryRepresentation: contentRectDict) {
            let sf = (info[.scaleFactor] as? CGFloat) ?? displayScale
            let left = max(0, Int(floor(contentRect.origin.x * sf)))
            let top = max(0, Int(floor(contentRect.origin.y * sf)))
            let right = min(width, Int(ceil((contentRect.origin.x + contentRect.size.width) * sf)))
            let bottom = min(height, Int(ceil((contentRect.origin.y + contentRect.size.height) * sf)))
            if right > left && bottom > top {
                cropX = left
                cropY = top
                cropW = right - left
                cropH = bottom - top
            }
        }

        if ring.writeBGRA(
            srcBase: baseAddr,
            srcBytesPerRow: bytesPerRow,
            cropX: cropX,
            cropY: cropY,
            width: cropW,
            height: cropH
        ) != nil {
            lock.lock()
            let wasWaiting = waitingForFirstFrame
            waitingForFirstFrame = false
            lock.unlock()
            if wasWaiting {
                firstFrameSem.signal()
            }
        }
    }

    func stopStreamSync() {
        lifecycleQueue.sync {
            self.stopStreamLockedOnLifecycle()
        }
    }

    private func stopStreamLockedOnLifecycle() {
        lock.lock()
        let active = stream
        stream = nil
        outputHandler = nil
        boundWindowID = 0
        boundPID = 0
        lock.unlock()
        guard let active else { return }

        let sem = DispatchSemaphore(value: 0)
        active.stopCapture { _ in
            sem.signal()
        }
        _ = sem.wait(timeout: .now() + 2.0)
        ring.releaseIdleMemory()
        RotatingLogger.shared.info("SCStream stopped (idle sleep or reset)")
    }

    private func startIdleWatchdog() {
        let timer = DispatchSource.makeTimerSource(queue: lifecycleQueue)
        timer.schedule(deadline: .now() + 1.0, repeating: 1.0, leeway: .milliseconds(200))
        timer.setEventHandler { [weak self] in
            guard let self else { return }
            self.lock.lock()
            let active = (self.stream != nil)
            let last = self.lastActivityMono
            self.lock.unlock()
            guard active else { return }
            let idle = ProcessInfo.processInfo.systemUptime - last
            if idle >= self.idleTimeoutSeconds {
                self.stopStreamLockedOnLifecycle()
            }
        }
        idleTimer = timer
        timer.resume()
    }
}
