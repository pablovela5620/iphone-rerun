import Foundation
import CoreGraphics
import ImageIO
import Testing
@testable import StreamCore

@Test func depthPNGRoundTripsUInt16ValuesExactly() throws {
    let values: [UInt16] = [0, 1, 255, 256, 1000, 65535]
    let data = values.withUnsafeBytes { Data($0) }
    let png = try #require(DepthPNG.encode(width: 3, height: 2, rowStrideBytes: 6, data: data))
    let source = try #require(CGImageSourceCreateWithData(png as CFData, nil))
    let image = try #require(CGImageSourceCreateImageAtIndex(source, 0, nil))
    #expect(image.width == 3 && image.height == 2)
    #expect(image.bitsPerComponent == 16 && image.bitsPerPixel == 16)
    let buffer = try #require(image.dataProvider?.data)
    let bytes = try #require(CFDataGetBytePtr(buffer))
    let littleEndian = image.bitmapInfo.intersection(.byteOrderMask) == .byteOrder16Little
    var decoded: [UInt16] = []
    for row in 0..<2 {
        for column in 0..<3 {
            let offset = row * image.bytesPerRow + column * 2
            let first = UInt16(bytes[offset])
            let second = UInt16(bytes[offset + 1])
            decoded.append(littleEndian ? first | (second << 8) : (first << 8) | second)
        }
    }
    #expect(decoded == values)
}
