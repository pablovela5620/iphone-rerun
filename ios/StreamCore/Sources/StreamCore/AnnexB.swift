import Foundation

/// Converts AVCC (length-prefixed) H264 sample data from VideoToolbox into
/// Annex-B access units, prepending SPS/PPS parameter sets on keyframes so
/// every keyframe is independently decodable by the Rerun ingestion path.
public enum AnnexB {
    public static let startCode = Data([0x00, 0x00, 0x00, 0x01])

    public enum ConversionError: Error, Equatable {
        case invalidNALLengthSize(Int)
        case truncatedNALUnit
    }

    public static func accessUnit(
        fromAVCC data: Data,
        nalLengthSize: Int,
        parameterSets: [Data],
        isKeyframe: Bool
    ) throws -> Data {
        guard (1...4).contains(nalLengthSize) else {
            throw ConversionError.invalidNALLengthSize(nalLengthSize)
        }
        var out = Data(capacity: data.count + 64)
        if isKeyframe {
            for parameterSet in parameterSets {
                out.append(startCode)
                out.append(parameterSet)
            }
        }
        var offset = data.startIndex
        while offset < data.endIndex {
            guard data.distance(from: offset, to: data.endIndex) >= nalLengthSize else {
                throw ConversionError.truncatedNALUnit
            }
            var nalLength = 0
            for _ in 0..<nalLengthSize {
                nalLength = (nalLength << 8) | Int(data[offset])
                offset = data.index(after: offset)
            }
            guard nalLength > 0,
                  data.distance(from: offset, to: data.endIndex) >= nalLength else {
                throw ConversionError.truncatedNALUnit
            }
            let nalEnd = data.index(offset, offsetBy: nalLength)
            out.append(startCode)
            out.append(data[offset..<nalEnd])
            offset = nalEnd
        }
        return out
    }
}
