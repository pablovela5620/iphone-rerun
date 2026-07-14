import Foundation
import Testing
@testable import StreamCore

// MARK: - Framing

private struct DecodedFrame {
    let header: [String: Any]
    let payload: Data
    let consumed: Int
}

/// Reference decoder mirroring the Python coordinator's parser.
private func decodeFrame(_ data: Data) throws -> DecodedFrame {
    let headerLength = Int(UInt32(bigEndian: data.prefix(4).withUnsafeBytes { $0.load(as: UInt32.self) }))
    let headerBytes = data.subdata(in: 4..<(4 + headerLength))
    let header = try JSONSerialization.jsonObject(with: headerBytes) as! [String: Any]
    let payloadLengthOffset = 4 + headerLength
    let payloadLength = Int(UInt32(bigEndian: data.subdata(in: payloadLengthOffset..<(payloadLengthOffset + 4)).withUnsafeBytes { $0.load(as: UInt32.self) }))
    let payloadStart = payloadLengthOffset + 4
    let payload = data.subdata(in: payloadStart..<(payloadStart + payloadLength))
    return DecodedFrame(header: header, payload: payload, consumed: payloadStart + payloadLength)
}

@Test func helloRoundTrip() throws {
    let frame = MessageFraming.encodeHello(deviceID: "dev-1", model: "iPhone13,1", camera: "ultra-wide")
    let decoded = try decodeFrame(frame)
    #expect(decoded.header["version"] as? Int == 1)
    #expect(decoded.header["type"] as? String == "hello")
    #expect(decoded.header["device_id"] as? String == "dev-1")
    #expect(decoded.header["model"] as? String == "iPhone13,1")
    #expect(decoded.header["camera"] as? String == "ultra-wide")
    #expect(decoded.header["payload_size"] as? Int == 0)
    #expect(decoded.payload.isEmpty)
    #expect(decoded.consumed == frame.count)
}

@Test func videoSampleRoundTrip() throws {
    let payload = Data([0x00, 0x00, 0x00, 0x01, 0x65, 0xAA, 0xBB])
    let frame = MessageFraming.encodeVideoSample(
        deviceID: "dev-1", ptsNs: 123_456_789_000, keyframe: true, payload: payload
    )
    let decoded = try decodeFrame(frame)
    #expect(decoded.header["type"] as? String == "video_sample")
    #expect(decoded.header["pts_ns"] as? Int64 == 123_456_789_000)
    #expect(decoded.header["keyframe"] as? Bool == true)
    #expect(decoded.header["payload_size"] as? Int == payload.count)
    #expect(decoded.payload == payload)
    #expect(decoded.consumed == frame.count)
}

@Test func videoSampleWithArkitPoseRoundTrip() throws {
    let pose = ArkitPoseHeader(
        translation: SIMD3(0.1, 1.5, -0.25),
        quaternionXYZW: SIMD4(0.0, 0.7071, 0.0, 0.7071),
        intrinsics: SIMD4(1500.0, 1500.0, 960.0, 540.0),
        resolutionWH: SIMD2(1920, 1080)
    )
    let frame = MessageFraming.encodeVideoSample(
        deviceID: "dev-1", ptsNs: 42, keyframe: true, payload: Data([0x65]), arkit: pose
    )
    let decoded = try decodeFrame(frame)
    let arkit = try #require(decoded.header["arkit"] as? [String: Any])
    let translation = try #require(arkit["t"] as? [Double])
    let quaternion = try #require(arkit["q"] as? [Double])
    let intrinsics = try #require(arkit["k"] as? [Double])
    let resolution = try #require(arkit["res"] as? [Int])
    #expect(abs(translation[1] - 1.5) < 1e-6)
    #expect(abs(quaternion[3] - 0.7071) < 1e-4)
    #expect(intrinsics == [1500.0, 1500.0, 960.0, 540.0])
    #expect(resolution == [1920, 1080])
}

@Test func videoSampleWithoutArkitOmitsField() throws {
    let frame = MessageFraming.encodeVideoSample(
        deviceID: "dev-1", ptsNs: 1, keyframe: false, payload: Data([0x41])
    )
    let decoded = try decodeFrame(frame)
    #expect(decoded.header["arkit"] == nil)
}

@Test func consecutiveFramesConcatenate() throws {
    let first = MessageFraming.encodeHello(deviceID: "dev-1")
    let second = MessageFraming.encodeVideoSample(
        deviceID: "dev-1", ptsNs: 1, keyframe: false, payload: Data([0x01])
    )
    let stream = first + second
    let decodedFirst = try decodeFrame(stream)
    #expect(decodedFirst.consumed == first.count)
    let decodedSecond = try decodeFrame(stream.subdata(in: first.count..<stream.count))
    #expect(decodedSecond.header["type"] as? String == "video_sample")
}

// MARK: - Backoff

@Test func backoffDoublesToCapWithoutJitter() {
    var schedule = BackoffSchedule(base: 0.5, cap: 8.0, jitterFraction: 0, random: { _ in 0 })
    let delays = (0..<6).map { _ in schedule.nextDelay() }
    #expect(delays == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0])
    schedule.reset()
    #expect(schedule.nextDelay() == 0.5)
}

@Test func backoffJitterStaysBounded() {
    var low = BackoffSchedule(base: 0.5, cap: 8.0, jitterFraction: 0.2, random: { $0.lowerBound })
    var high = BackoffSchedule(base: 0.5, cap: 8.0, jitterFraction: 0.2, random: { $0.upperBound })
    #expect(low.nextDelay() == 0.4)
    #expect(high.nextDelay() == 0.6)
}

// MARK: - Annex-B

@Test func avccToAnnexBWithParameterSetsOnKeyframe() throws {
    let sps = Data([0x67, 0x42, 0x00, 0x1E])
    let pps = Data([0x68, 0xCE, 0x38, 0x80])
    let idr = Data([0x65, 0x11, 0x22])
    let avcc = Data([0x00, 0x00, 0x00, 0x03]) + idr
    let annexB = try AnnexB.accessUnit(
        fromAVCC: avcc, nalLengthSize: 4, parameterSets: [sps, pps], isKeyframe: true
    )
    let expected = AnnexB.startCode + sps + AnnexB.startCode + pps + AnnexB.startCode + idr
    #expect(annexB == expected)
}

@Test func avccToAnnexBNonKeyframeSkipsParameterSets() throws {
    let nonIDR = Data([0x41, 0x9A, 0x00])
    let avcc = Data([0x00, 0x00, 0x00, 0x03]) + nonIDR
    let annexB = try AnnexB.accessUnit(
        fromAVCC: avcc, nalLengthSize: 4, parameterSets: [Data([0x67])], isKeyframe: false
    )
    #expect(annexB == AnnexB.startCode + nonIDR)
}

@Test func avccMultipleNALUnits() throws {
    let nalA = Data([0x41, 0x01])
    let nalB = Data([0x41, 0x02, 0x03])
    let avcc = Data([0x00, 0x00, 0x00, 0x02]) + nalA + Data([0x00, 0x00, 0x00, 0x03]) + nalB
    let annexB = try AnnexB.accessUnit(
        fromAVCC: avcc, nalLengthSize: 4, parameterSets: [], isKeyframe: false
    )
    #expect(annexB == AnnexB.startCode + nalA + AnnexB.startCode + nalB)
}

@Test func avccTruncatedNALThrows() {
    let avcc = Data([0x00, 0x00, 0x00, 0x09, 0x41])
    #expect(throws: AnnexB.ConversionError.truncatedNALUnit) {
        _ = try AnnexB.accessUnit(fromAVCC: avcc, nalLengthSize: 4, parameterSets: [], isKeyframe: false)
    }
}

@Test func avccSubdataSliceParsesCorrectly() throws {
    // Regression guard: Data slices keep their parent's indices; the parser
    // must use startIndex-relative offsets.
    let full = Data([0xFF, 0xFF]) + Data([0x00, 0x00, 0x00, 0x01, 0x65])
    let slice = full[2...]
    let annexB = try AnnexB.accessUnit(
        fromAVCC: slice, nalLengthSize: 4, parameterSets: [], isKeyframe: false
    )
    #expect(annexB == AnnexB.startCode + Data([0x65]))
}
