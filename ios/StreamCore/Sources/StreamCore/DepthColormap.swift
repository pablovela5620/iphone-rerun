import Foundation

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

private extension Comparable {
    func clamped(to range: ClosedRange<Self>) -> Self {
        min(max(self, range.lowerBound), range.upperBound)
    }
}
