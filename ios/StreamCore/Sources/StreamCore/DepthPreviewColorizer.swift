import CoreVideo
import Foundation
import Synchronization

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
