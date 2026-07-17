import Foundation
import StreamCore

/// Produces plausible animated millimeter depths for the simulator preview fixture.
enum DepthPreviewDemoGenerator {
    static func makeFrame(index: Int, width: Int = 256, height: Int = 192) -> PackedDepthBuffer {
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
