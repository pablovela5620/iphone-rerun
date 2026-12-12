import Foundation

public enum AnnexB {
    public static let startCode = Data([0, 0, 0, 1])
    public enum ConversionError: Error, Equatable { case invalidNALLengthSize(Int), truncatedNALUnit }

    public static func accessUnit(fromAVCC data: Data, nalLengthSize: Int, parameterSets: [Data], isKeyframe: Bool) throws -> Data {
        guard (1...4).contains(nalLengthSize) else { throw ConversionError.invalidNALLengthSize(nalLengthSize) }
        var out = Data(capacity: data.count + 64)
        if isKeyframe { for ps in parameterSets { out.append(startCode); out.append(ps) } }
        var i = data.startIndex
        while i < data.endIndex {
            guard data.distance(from: i, to: data.endIndex) >= nalLengthSize else { throw ConversionError.truncatedNALUnit }
            var len = 0
            for _ in 0..<nalLengthSize { len = (len << 8) | Int(data[i]); i = data.index(after: i) }
            guard len > 0, data.distance(from: i, to: data.endIndex) >= len else { throw ConversionError.truncatedNALUnit }
            let end = data.index(i, offsetBy: len)
            out.append(startCode); out.append(data[i..<end])
            i = end
        }
        return out
    }
}

public struct BackoffSchedule {
    private let base: Double, cap: Double, jitterFraction: Double, random: (ClosedRange<Double>) -> Double
    private var attempt = 0
    public init(base: Double = 0.5, cap: Double = 8.0, jitterFraction: Double = 0.2,
                random: @escaping (ClosedRange<Double>) -> Double = { Double.random(in: $0) }) {
        self.base = base; self.cap = cap; self.jitterFraction = jitterFraction; self.random = random
    }
    public mutating func nextDelay() -> Double {
        let raw = min(base * pow(2.0, Double(attempt)), cap)
        attempt += 1
        let j = raw * jitterFraction
        return max(0, random(-j...j) + raw)
    }
    public mutating func reset() { attempt = 0 }
}

public enum DepthConversion {
    public static func float32Meters(values: UnsafeBufferPointer<Float16>, width: Int, height: Int, sourceRowStride: Int) -> [Float] {
        precondition(width >= 0 && height >= 0 && sourceRowStride >= width && values.count >= sourceRowStride * height)
        var out: [Float] = []
        out.reserveCapacity(width * height)
        for r in 0..<height { for c in 0..<width { out.append(Float(values[r * sourceRowStride + c])) } }
        return out
    }
    public static func uint16MillimetersLE(values: UnsafeBufferPointer<Float>, width: Int, height: Int, sourceRowStride: Int) -> PackedDepthBuffer {
        pack(values: values, width: width, height: height, stride: sourceRowStride) { $0 }
    }
    public static func uint16MillimetersLE(values: UnsafeBufferPointer<Float16>, width: Int, height: Int, sourceRowStride: Int) -> PackedDepthBuffer {
        pack(values: values, width: width, height: height, stride: sourceRowStride, asFloat: Float.init)
    }
    private static func pack<T>(values: UnsafeBufferPointer<T>, width: Int, height: Int, stride: Int, asFloat: (T) -> Float) -> PackedDepthBuffer {
        precondition(width >= 0 && height >= 0 && stride >= width && values.count >= stride * height)
        var bytes = Data(count: width * height * 2)
        bytes.withUnsafeMutableBytes { raw in
            let out = raw.bindMemory(to: UInt16.self)
            for r in 0..<height {
                for c in 0..<width {
                    let m = asFloat(values[r * stride + c])
                    let rounded = (m * 1_000).rounded(.toNearestOrEven)
                    let mm: UInt16 = m.isFinite && m > 0 && rounded >= 1 && rounded <= Float(UInt16.max) ? UInt16(rounded) : 0
                    out[r * width + c] = mm.littleEndian
                }
            }
        }
        return PackedDepthBuffer(width: width, height: height, rowStrideBytes: width * 2, data: bytes)
    }
}

public struct DualCameraDepthCandidate: Sendable, Equatable {
    public let isLidar, pairedWithUltraWide: Bool, width, height: Int, supports30FPS, isMultiCamSupported: Bool, depthFloat16PixelCounts: [Int]
    public init(isLidar: Bool, pairedWithUltraWide: Bool, width: Int, height: Int, supports30FPS: Bool, isMultiCamSupported: Bool, depthFloat16PixelCounts: [Int]) {
        self.isLidar = isLidar; self.pairedWithUltraWide = pairedWithUltraWide; self.width = width; self.height = height
        self.supports30FPS = supports30FPS; self.isMultiCamSupported = isMultiCamSupported; self.depthFloat16PixelCounts = depthFloat16PixelCounts
    }
}

public enum DualCameraDepthPolicy {
    public static func shouldWireDepthOutput(depthEnabled: Bool, sessionRunning: Bool, lidarActive: Bool, hasDepthOutput: Bool) -> Bool {
        depthEnabled && sessionRunning && lidarActive && !hasDepthOutput
    }
    public static func eligible(_ c: DualCameraDepthCandidate?) -> Bool {
        guard let c else { return false }
        return c.isLidar && c.pairedWithUltraWide && c.width == 1_280 && c.height == 720 && c.supports30FPS && c.isMultiCamSupported && !c.depthFloat16PixelCounts.isEmpty
    }
    public static func largestDepthFormatIndex(pixelCounts: [Int]) -> Int? {
        pixelCounts.indices.max { pixelCounts[$0] < pixelCounts[$1] }
    }
}
