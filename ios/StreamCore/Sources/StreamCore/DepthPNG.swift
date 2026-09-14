import Foundation
import CoreGraphics
import ImageIO
import UniformTypeIdentifiers

/// Lossless 16-bit grayscale encoding of millimeter depth. No color conversion.
public enum DepthPNG {
    public static func encode(width: Int, height: Int, rowStrideBytes: Int, data: Data) -> Data? {
        guard width > 0, height > 0, rowStrideBytes >= width * 2,
              data.count == rowStrideBytes * height,
              let provider = CGDataProvider(data: data as CFData),
              let image = CGImage(
                width: width, height: height, bitsPerComponent: 16, bitsPerPixel: 16,
                bytesPerRow: rowStrideBytes, space: CGColorSpaceCreateDeviceGray(),
                bitmapInfo: [.byteOrder16Little], provider: provider,
                decode: nil, shouldInterpolate: false, intent: .defaultIntent
              ) else { return nil }
        let output = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(output, UTType.png.identifier as CFString, 1, nil)
        else { return nil }
        CGImageDestinationAddImage(destination, image, nil)
        guard CGImageDestinationFinalize(destination) else { return nil }
        return output as Data
    }
}
