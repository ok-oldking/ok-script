import Accelerate
import CoreGraphics
import Darwin
import Foundation
import ImageIO
import UniformTypeIdentifiers

/// Cross-user lock-free A/B double-buffered POSIX mmap frame ring.
///
/// Header layout (64 bytes, little-endian):
///   [0..4]   magic      = "OKSH" (0x48534B4F)
///   [4..8]   version    = 1
///   [8..12]  slot_count = 2
///   [12..16] slot_stride = 26 * 1024 * 1024 (26 MiB sparse; supports up to 4K 3840x2160x3)
///   [16..24] active_seq (UInt64, written with release barrier after pixel write)
///   [24..28] active_slot (UInt32: 0 or 1)
///   [28..32] width (UInt32)
///   [32..36] height (UInt32)
///   [36..40] row_bytes (UInt32 = width * 3)
///   [40..48] timestamp_ns (UInt64)
///   [48..64] reserved (0)
final class SharedFrameRing: @unchecked Sendable {
    static let headerSize = 64
    static let slotCount = 2
    static let slotStride = 26 * 1024 * 1024
    static let totalBytes = headerSize + slotCount * slotStride
    private static let magic: UInt32 = 0x48534B4F // "OKSH" little-endian
    private static let formatVersion: UInt32 = 1

    struct SnapshotInfo {
        let seq: UInt64
        let slot: Int
        let width: Int
        let height: Int
        let rowBytes: Int
        let timestampNs: UInt64
    }

    let path: String
    private let fd: Int32
    private let base: UnsafeMutableRawPointer
    private let lock = NSLock()
    private var currentSeq: UInt64 = 0
    private var currentSlot: Int = 0
    private var currentWidth: Int = 0
    private var currentHeight: Int = 0
    private var currentTimestampNs: UInt64 = 0

    // Reusable preview scratch buffers (keeps preview encoding zero-churn).
    private let previewLock = NSLock()
    private var rgbScratch: UnsafeMutableRawPointer?
    private var rgbScratchCap: Int = 0
    private var scaledScratch: UnsafeMutableRawPointer?
    private var scaledScratchCap: Int = 0
    private let rgbColorSpace = CGColorSpaceCreateDeviceRGB()

    init(path: String) throws {
        self.path = path
        unlink(path)
        let opened = open(path, O_RDWR | O_CREAT | O_TRUNC, 0o644)
        guard opened >= 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        fchmod(opened, 0o644)
        if ftruncate(opened, off_t(Self.totalBytes)) != 0 {
            let err = errno
            Darwin.close(opened)
            unlink(path)
            throw POSIXError(POSIXErrorCode(rawValue: err) ?? .EIO)
        }
        let mapped = mmap(nil, Self.totalBytes, PROT_READ | PROT_WRITE, MAP_SHARED, opened, 0)
        guard mapped != MAP_FAILED, let ptr = mapped else {
            let err = errno
            Darwin.close(opened)
            unlink(path)
            throw POSIXError(POSIXErrorCode(rawValue: err) ?? .ENOMEM)
        }
        self.fd = opened
        self.base = ptr

        // Initialize 64-byte header only (leaving slot pages untouched/unbacked until first write).
        memset(ptr, 0, Self.headerSize)
        ptr.storeBytes(of: Self.magic.littleEndian, toByteOffset: 0, as: UInt32.self)
        ptr.storeBytes(of: Self.formatVersion.littleEndian, toByteOffset: 4, as: UInt32.self)
        ptr.storeBytes(of: UInt32(Self.slotCount).littleEndian, toByteOffset: 8, as: UInt32.self)
        ptr.storeBytes(of: UInt32(Self.slotStride).littleEndian, toByteOffset: 12, as: UInt32.self)
        OSMemoryBarrier()
    }

    deinit {
        if let rgbScratch { free(rgbScratch) }
        if let scaledScratch { free(scaledScratch) }
        munmap(base, Self.totalBytes)
        Darwin.close(fd)
        unlink(path)
    }

    func slotPointer(_ slot: Int) -> UnsafeMutableRawPointer {
        base.advanced(by: Self.headerSize + slot * Self.slotStride)
    }

    /// Releases transient preview scratch buffers and advises macOS that the mmap
    /// pixel slots can be reclaimed while the capture stream is sleeping.
    func releaseIdleMemory() {
        previewLock.lock()
        if let p = rgbScratch {
            free(p)
            rgbScratch = nil
            rgbScratchCap = 0
        }
        if let p = scaledScratch {
            free(p)
            scaledScratch = nil
            scaledScratchCap = 0
        }
        previewLock.unlock()

        lock.lock()
        let slotsPtr = base.advanced(by: Self.headerSize)
        _ = madvise(slotsPtr, Self.slotCount * Self.slotStride, MADV_FREE)
        lock.unlock()
    }

    /// Converts a locked BGRA pixel buffer (with optional pixel crop) directly into
    /// the inactive mmap slot using Apple Accelerate vImage hardware SIMD (zero malloc).
    @discardableResult
    func writeBGRA(
        srcBase: UnsafeRawPointer,
        srcBytesPerRow: Int,
        cropX: Int,
        cropY: Int,
        width: Int,
        height: Int
    ) -> SnapshotInfo? {
        let dstRowBytes = width * 3
        let dstByteCount = dstRowBytes * height
        guard width > 0, height > 0, dstByteCount <= Self.slotStride else { return nil }

        lock.lock()
        let nextSlot = (currentSlot == 0) ? 1 : 0
        let nextSeq = currentSeq + 1
        lock.unlock()

        let srcStart = UnsafeMutableRawPointer(mutating: srcBase.advanced(by: cropY * srcBytesPerRow + cropX * 4))
        var srcBuf = vImage_Buffer(
            data: srcStart,
            height: vImagePixelCount(height),
            width: vImagePixelCount(width),
            rowBytes: srcBytesPerRow
        )
        let dstPtr = slotPointer(nextSlot)
        var dstBuf = vImage_Buffer(
            data: dstPtr,
            height: vImagePixelCount(height),
            width: vImagePixelCount(width),
            rowBytes: dstRowBytes
        )

        // vImageConvert_BGRA8888toBGR888 is a C macro aliasing vImageConvert_RGBA8888toRGB888
        // (keeps bytes 0,1,2 and drops byte 3 using ARM NEON SIMD, zero heap allocation).
        let err = vImageConvert_RGBA8888toRGB888(&srcBuf, &dstBuf, vImage_Flags(kvImageNoFlags))
        guard err == kvImageNoError else { return nil }

        let ts = DispatchTime.now().uptimeNanoseconds

        lock.lock()
        currentSlot = nextSlot
        currentSeq = nextSeq
        currentWidth = width
        currentHeight = height
        currentTimestampNs = ts

        base.storeBytes(of: UInt32(nextSlot).littleEndian, toByteOffset: 24, as: UInt32.self)
        base.storeBytes(of: UInt32(width).littleEndian, toByteOffset: 28, as: UInt32.self)
        base.storeBytes(of: UInt32(height).littleEndian, toByteOffset: 32, as: UInt32.self)
        base.storeBytes(of: UInt32(dstRowBytes).littleEndian, toByteOffset: 36, as: UInt32.self)
        base.storeBytes(of: ts.littleEndian, toByteOffset: 40, as: UInt64.self)
        OSMemoryBarrier()
        base.storeBytes(of: nextSeq.littleEndian, toByteOffset: 16, as: UInt64.self)
        OSMemoryBarrier()
        lock.unlock()

        return SnapshotInfo(
            seq: nextSeq,
            slot: nextSlot,
            width: width,
            height: height,
            rowBytes: dstRowBytes,
            timestampNs: ts
        )
    }

    func latestSnapshot() -> SnapshotInfo? {
        lock.lock()
        defer { lock.unlock() }
        guard currentSeq > 0, currentWidth > 0, currentHeight > 0 else { return nil }
        return SnapshotInfo(
            seq: currentSeq,
            slot: currentSlot,
            width: currentWidth,
            height: currentHeight,
            rowBytes: currentWidth * 3,
            timestampNs: currentTimestampNs
        )
    }

    func copyLatestBGR() -> (SnapshotInfo, Data)? {
        guard let snap = latestSnapshot() else { return nil }
        let byteCount = snap.rowBytes * snap.height
        let data = Data(bytes: slotPointer(snap.slot), count: byteCount)
        return (snap, data)
    }

    /// Downscales and JPEG-encodes the latest BGR frame using Accelerate vImage + Apple ImageIO
    /// (zero OpenCV, zero CoreImage Metal context, ~1 ms on Apple Silicon).
    func encodePreviewJPEG(maxWidth: Int, quality: Double) -> (seq: UInt64, width: Int, height: Int, data: Data)? {
        guard let snap = latestSnapshot() else { return nil }
        let srcW = snap.width
        let srcH = snap.height
        let srcRowBytes = snap.rowBytes
        let clampedMaxW = max(320, min(1920, maxWidth))
        let dstW = min(srcW, clampedMaxW)
        let dstH = (dstW == srcW) ? srcH : max(1, Int((Double(srcH) * Double(dstW) / Double(srcW)).rounded()))

        previewLock.lock()
        defer { previewLock.unlock() }

        // Expand BGR888 -> BGRX8888 (native CGImage little-endian XRGB = byteOrder32Little | noneSkipFirst).
        let srcBGRA_RowBytes = srcW * 4
        let srcBGRA_Bytes = srcBGRA_RowBytes * srcH
        if rgbScratchCap < srcBGRA_Bytes {
            if let rgbScratch { free(rgbScratch) }
            rgbScratch = malloc(srcBGRA_Bytes)
            rgbScratchCap = (rgbScratch != nil) ? srcBGRA_Bytes : 0
        }
        guard let bgraPtr = rgbScratch else { return nil }

        var srcBuf = vImage_Buffer(
            data: slotPointer(snap.slot),
            height: vImagePixelCount(srcH),
            width: vImagePixelCount(srcW),
            rowBytes: srcRowBytes
        )
        var bgraBuf = vImage_Buffer(
            data: bgraPtr,
            height: vImagePixelCount(srcH),
            width: vImagePixelCount(srcW),
            rowBytes: srcBGRA_RowBytes
        )
        guard vImageConvert_RGB888toRGBA8888(&srcBuf, nil, 0xFF, &bgraBuf, false, vImage_Flags(kvImageNoFlags)) == kvImageNoError else {
            return nil
        }

        let encodePtr: UnsafeMutableRawPointer
        let encodeRowBytes: Int
        if dstW != srcW || dstH != srcH {
            let dstRowBytes = dstW * 4
            let dstBytes = dstRowBytes * dstH
            if scaledScratchCap < dstBytes {
                if let scaledScratch { free(scaledScratch) }
                scaledScratch = malloc(dstBytes)
                scaledScratchCap = (scaledScratch != nil) ? dstBytes : 0
            }
            guard let scaledPtr = scaledScratch else { return nil }
            var scaledBuf = vImage_Buffer(
                data: scaledPtr,
                height: vImagePixelCount(dstH),
                width: vImagePixelCount(dstW),
                rowBytes: dstRowBytes
            )
            guard vImageScale_ARGB8888(&bgraBuf, &scaledBuf, nil, vImage_Flags(kvImageNoFlags)) == kvImageNoError else {
                return nil
            }
            encodePtr = scaledPtr
            encodeRowBytes = dstRowBytes
        } else {
            encodePtr = bgraPtr
            encodeRowBytes = srcBGRA_RowBytes
        }

        let encodeBytes = encodeRowBytes * dstH
        let rawData = CFDataCreateWithBytesNoCopy(
            kCFAllocatorDefault,
            encodePtr.assumingMemoryBound(to: UInt8.self),
            encodeBytes,
            kCFAllocatorNull
        )
        let bitmapInfo = CGBitmapInfo(rawValue: CGImageAlphaInfo.noneSkipFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue)
        guard let cfData = rawData,
              let provider = CGDataProvider(data: cfData),
              let cgImage = CGImage(
                  width: dstW,
                  height: dstH,
                  bitsPerComponent: 8,
                  bitsPerPixel: 32,
                  bytesPerRow: encodeRowBytes,
                  space: rgbColorSpace,
                  bitmapInfo: bitmapInfo,
                  provider: provider,
                  decode: nil,
                  shouldInterpolate: false,
                  intent: .defaultIntent
              ) else {
            return nil
        }

        let outData = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(
            outData as CFMutableData,
            UTType.jpeg.identifier as CFString,
            1,
            nil
        ) else {
            return nil
        }
        let q = max(0.35, min(0.95, quality))
        let opts: CFDictionary = [kCGImageDestinationLossyCompressionQuality: q] as CFDictionary
        CGImageDestinationAddImage(dest, cgImage, opts)
        guard CGImageDestinationFinalize(dest) else { return nil }
        return (snap.seq, dstW, dstH, outData as Data)
    }
}
