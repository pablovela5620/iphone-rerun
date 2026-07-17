import CoreMedia
import CoreVideo
import Foundation
import Synchronization

public struct TurboColor: Sendable, Equatable {
    public let red: UInt8
    public let green: UInt8
    public let blue: UInt8
}

/// Google's Turbo colormap polynomial approximation, published under Apache 2.0:
/// https://ai.googleblog.com/2019/08/turbo-improved-rainbow-colormap-for.html
public enum TurboColormap {
    public static let lookupTable: [TurboColor] = (0..<256).map { index in
        let x = Double(index) / 255
        return TurboColor(
            red: channel(x, [0.13572138, 4.61539260, -42.66032258, 132.13108234, -152.94239396, 59.28637943]),
            green: channel(x, [0.09140261, 2.19418839, 4.84296658, -14.18503333, 4.27729857, 2.82956604]),
            blue: channel(x, [0.10667330, 12.64194608, -60.58204836, 110.36276771, -89.90310912, 27.34824973])
        )
    }

    private static func channel(_ x: Double, _ coefficients: [Double]) -> UInt8 {
        let value = coefficients.reversed().reduce(0) { partial, coefficient in
            partial * x + coefficient
        }
        return UInt8((value.clamped(to: 0...1) * 255).rounded())
    }
}

public enum DepthPreviewNormalizer {
    public static func validRange(in depth: PackedDepthBuffer) -> ClosedRange<UInt16>? {
        var minimum = UInt16.max
        var maximum: UInt16 = 0
        var foundValid = false
        depth.data.withUnsafeBytes { bytes in
            for row in 0..<depth.height {
                for column in 0..<depth.width {
                    let offset = row * depth.rowStrideBytes + column * 2
                    let value = UInt16(bytes[offset]) | (UInt16(bytes[offset + 1]) << 8)
                    guard value != 0 else { continue }
                    foundValid = true
                    minimum = min(minimum, value)
                    maximum = max(maximum, value)
                }
            }
        }
        return foundValid ? minimum...maximum : nil
    }

    public static func lookupIndex(for value: UInt16, range: ClosedRange<UInt16>) -> UInt8 {
        guard value != 0 else { return 0 }
        let span = Int(range.upperBound) - Int(range.lowerBound)
        guard span > 0 else { return 128 }
        let normalized = Double(Int(value) - Int(range.lowerBound)) / Double(span)
        return UInt8((normalized.clamped(to: 0...1) * 255).rounded())
    }
}

public enum DepthPreviewColorizerError: Error {
    case invalidDimensions
    case pixelBufferCreation(CVReturn)
    case missingBaseAddress
}

public final class DepthPreviewColorizer: Sendable {
    private struct PoolState {
        var pool: CVPixelBufferPool?
        var width = 0
        var height = 0
        var creationCount = 0
    }

    private let state = Mutex(PoolState())

    public var poolCreationCount: Int {
        state.withLock { $0.creationCount }
    }

    public init() {}

    public func colorize(_ depth: PackedDepthBuffer) throws -> CVPixelBuffer {
        guard depth.width > 0, depth.height > 0 else {
            throw DepthPreviewColorizerError.invalidDimensions
        }
        return try state.withLock { state in
            if state.pool == nil || state.width != depth.width || state.height != depth.height {
                try rebuildPool(width: depth.width, height: depth.height, state: &state)
            }
            var storage: CVPixelBuffer?
            let status = CVPixelBufferPoolCreatePixelBuffer(
                kCFAllocatorDefault,
                state.pool!,
                &storage
            )
            guard status == kCVReturnSuccess, let pixelBuffer = storage else {
                throw DepthPreviewColorizerError.pixelBufferCreation(status)
            }

            CVPixelBufferLockBaseAddress(pixelBuffer, [])
            defer { CVPixelBufferUnlockBaseAddress(pixelBuffer, []) }
            guard let outputBase = CVPixelBufferGetBaseAddress(pixelBuffer) else {
                throw DepthPreviewColorizerError.missingBaseAddress
            }
            let outputStride = CVPixelBufferGetBytesPerRow(pixelBuffer)
            let validRange = DepthPreviewNormalizer.validRange(in: depth)
            depth.data.withUnsafeBytes { input in
                for row in 0..<depth.height {
                    let output = outputBase
                        .advanced(by: row * outputStride)
                        .assumingMemoryBound(to: UInt8.self)
                    for column in 0..<depth.width {
                        let inputOffset = row * depth.rowStrideBytes + column * 2
                        let value = UInt16(input[inputOffset]) | (UInt16(input[inputOffset + 1]) << 8)
                        let pixel = output.advanced(by: column * 4)
                        guard value != 0, let validRange else {
                            pixel[0] = 6
                            pixel[1] = 6
                            pixel[2] = 6
                            pixel[3] = 255
                            continue
                        }
                        let color = TurboColormap.lookupTable[
                            Int(DepthPreviewNormalizer.lookupIndex(for: value, range: validRange))
                        ]
                        pixel[0] = color.blue
                        pixel[1] = color.green
                        pixel[2] = color.red
                        pixel[3] = 255
                    }
                }
            }
            return pixelBuffer
        }
    }

    private func rebuildPool(width: Int, height: Int, state: inout PoolState) throws {
        let attributes = [
            kCVPixelBufferWidthKey: width,
            kCVPixelBufferHeightKey: height,
            kCVPixelBufferPixelFormatTypeKey: kCVPixelFormatType_32BGRA,
            kCVPixelBufferIOSurfacePropertiesKey: [:],
        ] as CFDictionary
        var storage: CVPixelBufferPool?
        let status = CVPixelBufferPoolCreate(
            kCFAllocatorDefault,
            nil,
            attributes,
            &storage
        )
        guard status == kCVReturnSuccess, let storage else {
            throw DepthPreviewColorizerError.pixelBufferCreation(status)
        }
        state.pool = storage
        state.width = width
        state.height = height
        state.creationCount += 1
    }
}

/// Produces plausible animated millimeter depths for the simulator preview fixture.
public enum DepthPreviewDemoGenerator {
    public static func makeFrame(index: Int, width: Int = 256, height: Int = 192) -> PackedDepthBuffer {
        precondition(width > 0 && height > 0)
        var data = Data(count: width * height * 2)
        let phase = Double(index % 180) / 180 * .pi * 2
        data.withUnsafeMutableBytes { (bytes: UnsafeMutableRawBufferPointer) in
            for y in 0..<height {
                for x in 0..<width {
                    let dx = Double(x) - Double(width - 1) / 2
                    let dy = Double(y) - Double(height - 1) / 2
                    let radius = hypot(dx, dy) / hypot(Double(width), Double(height))
                    let wave = (sin(radius * 18 - phase) + 1) * 350
                    let millimeters = UInt16((700 + radius * 3_000 + wave).rounded())
                    let offset = (y * width + x) * 2
                    bytes[offset] = UInt8(truncatingIfNeeded: millimeters)
                    bytes[offset + 1] = UInt8(truncatingIfNeeded: millimeters >> 8)
                }
            }
        }
        return PackedDepthBuffer(
            width: width,
            height: height,
            rowStrideBytes: width * 2,
            data: data
        )
    }
}

public final class DepthPreviewFrameHandoff: Sendable {
    public typealias Target = @Sendable (CMSampleBuffer) -> Void
    typealias Processor = @Sendable (PackedDepthBuffer, CMTime) throws -> CMSampleBuffer

    private let handoff: LatestFrameHandoff<PackedDepthBuffer>

    public convenience init(
        labelSuffix: String,
        errorHandler: @escaping @Sendable (String) -> Void = { _ in }
    ) {
        let colorizer = DepthPreviewColorizer()
        let factory = PreviewSampleBufferFactory()
        self.init(labelSuffix: labelSuffix, errorHandler: errorHandler) { depth, timestamp in
            let imageBuffer = try colorizer.colorize(depth)
            return try factory.makeSampleBuffer(
                imageBuffer: imageBuffer,
                presentationTimeStamp: timestamp
            )
        }
    }

    init(
        labelSuffix: String,
        errorHandler: @escaping @Sendable (String) -> Void = { _ in },
        processor: @escaping Processor
    ) {
        handoff = LatestFrameHandoff(
            label: "com.emve.iphonererun.depth-preview-handoff.\(labelSuffix)",
            processor: processor,
            errorHandler: {
                errorHandler("depth preview sample creation failed: \($0)")
            }
        )
    }

    public func submit(
        depth: PackedDepthBuffer,
        presentationTimeStamp: CMTime,
        target: @escaping Target
    ) {
        handoff.submit(
            depth,
            presentationTimeStamp: presentationTimeStamp,
            target: target
        )
    }
}

private extension Comparable {
    func clamped(to range: ClosedRange<Self>) -> Self {
        min(max(self, range.lowerBound), range.upperBound)
    }
}
