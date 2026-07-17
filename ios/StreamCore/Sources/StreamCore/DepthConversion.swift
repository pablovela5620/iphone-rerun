import Foundation

public struct PackedDepthBuffer: Sendable, Equatable {
    public let width: Int
    public let height: Int
    public let rowStrideBytes: Int
    public let data: Data

    public init(width: Int, height: Int, rowStrideBytes: Int, data: Data) {
        precondition(width >= 0 && height >= 0)
        precondition(rowStrideBytes >= width * MemoryLayout<UInt16>.size)
        precondition(data.count >= rowStrideBytes * height)
        self.width = width
        self.height = height
        self.rowStrideBytes = rowStrideBytes
        self.data = data
    }
}

/// Framework-neutral depth extracted from one ARFrame. Tests can fabricate
/// this value without constructing ARKit objects or CVPixelBuffers.
public struct ArkitDepthFrame: Sendable, Equatable {
    public let width: UInt32
    public let height: UInt32
    public let depthMillimetersLE: Data
    public let confidence: Data?

    public init(
        width: UInt32,
        height: UInt32,
        depthMillimetersLE: Data,
        confidence: Data? = nil
    ) {
        precondition(depthMillimetersLE.count == Int(width * height) * 2)
        precondition(confidence == nil || confidence?.count == Int(width * height))
        self.width = width
        self.height = height
        self.depthMillimetersLE = depthMillimetersLE
        self.confidence = confidence
    }
}

public enum DepthConversion {
    /// Expands strided Float16 meters into row-major Float32 values.
    public static func float32Meters(
        values: UnsafeBufferPointer<Float16>,
        width: Int,
        height: Int,
        sourceRowStride: Int
    ) -> [Float] {
        precondition(width >= 0 && height >= 0)
        precondition(sourceRowStride >= width)
        precondition(values.count >= sourceRowStride * height)
        var result = [Float]()
        result.reserveCapacity(width * height)
        for row in 0..<height {
            for column in 0..<width {
                result.append(Float(values[row * sourceRowStride + column]))
            }
        }
        return result
    }

    /// Converts Float32 meters into tightly packed little-endian UInt16 millimeters.
    /// Float32 arithmetic and IEEE nearest-even rounding are the cross-language
    /// rule. Nonpositive and
    /// nonfinite values, plus rounded results outside 1...65535, become zero.
    public static func uint16MillimetersLE(
        values: UnsafeBufferPointer<Float>,
        width: Int,
        height: Int,
        sourceRowStride: Int
    ) -> PackedDepthBuffer {
        uint16MillimetersLE(
            values: values,
            width: width,
            height: height,
            sourceRowStride: sourceRowStride,
            asFloat: { $0 }
        )
    }

    /// Converts strided Float16 meters directly to packed UInt16 millimeters.
    /// Each value is promoted to Float before conversion to preserve the
    /// Float32 arithmetic and rounding semantics of the Float overload.
    public static func uint16MillimetersLE(
        values: UnsafeBufferPointer<Float16>,
        width: Int,
        height: Int,
        sourceRowStride: Int
    ) -> PackedDepthBuffer {
        uint16MillimetersLE(
            values: values,
            width: width,
            height: height,
            sourceRowStride: sourceRowStride,
            asFloat: Float.init
        )
    }

    private static func uint16MillimetersLE<Value>(
        values: UnsafeBufferPointer<Value>,
        width: Int,
        height: Int,
        sourceRowStride: Int,
        asFloat: (Value) -> Float
    ) -> PackedDepthBuffer {
        precondition(width >= 0 && height >= 0)
        precondition(sourceRowStride >= width)
        precondition(values.count >= sourceRowStride * height)

        let rowStrideBytes = width * MemoryLayout<UInt16>.size
        var bytes = Data(count: rowStrideBytes * height)
        bytes.withUnsafeMutableBytes { rawBytes in
            let output = rawBytes.bindMemory(to: UInt16.self)
            for row in 0..<height {
                let rowOffset = row * sourceRowStride
                for column in 0..<width {
                    let meters = asFloat(values[rowOffset + column])
                    let millimeters = meters * 1_000
                    let encoded: UInt16
                    if meters.isFinite, meters > 0 {
                        let rounded = millimeters.rounded(.toNearestOrEven)
                        encoded = rounded >= 1 && rounded <= Float(UInt16.max)
                            ? UInt16(rounded)
                            : 0
                    } else {
                        encoded = 0
                    }
                    output[row * width + column] = encoded.littleEndian
                }
            }
        }
        return PackedDepthBuffer(
            width: width,
            height: height,
            rowStrideBytes: rowStrideBytes,
            data: bytes
        )
    }
}
