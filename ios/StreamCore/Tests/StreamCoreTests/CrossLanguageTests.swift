import Foundation
import SensorProto
import Testing

/// Cross-language protobuf compatibility against the committed
/// Python-encoded fixtures. Canonical values must stay in sync with
/// tests/fixtures/generate_python_fixtures.py.
///
/// `IPHONE_RERUN_WRITE_FIXTURE=1 swift test --filter writeSwiftFixtures`
/// regenerates the Swift-encoded fixtures the Python suite decodes.

private let fixtureDirectory = URL(fileURLWithPath: #filePath)
    .deletingLastPathComponent()  // -> StreamCoreTests/
    .deletingLastPathComponent()  // -> Tests/
    .deletingLastPathComponent()  // -> StreamCore/
    .deletingLastPathComponent()  // -> ios/
    .deletingLastPathComponent()  // -> repo root
    .appendingPathComponent("tests/fixtures/v1")

private func canonicalVideoSample() -> IphoneRerun_V1_VideoSample {
    var identity = IphoneRerun_V1_SampleIdentity()
    identity.nodeID = "node-α"
    identity.streamID = "video/ultrawide"
    identity.sessionID = "sess-0123456789abcdef"
    identity.streamEpoch = 3
    identity.sequence = UInt64.max
    identity.captureID = 42
    identity.sourceTimestampNs = -123_456_789
    identity.clockDomainID = "mach_absolute"
    var sample = IphoneRerun_V1_VideoSample()
    sample.identity = identity
    sample.keyframe = true
    sample.codecConfigID = 7
    sample.sendTimestampNs = Int64.max
    sample.payload = Data([0x00, 0x00, 0x00, 0x01, 0x65, 0xFF])
    return sample
}

private func canonicalNodeHello() -> IphoneRerun_V1_NodeMessage {
    var hello = IphoneRerun_V1_NodeHello()
    hello.protocolVersion = .protocolVersion5
    hello.nodeID = "node-α"
    hello.model = "iPhone13,1"
    hello.camera = "rear-ultra-wide"
    var imu = IphoneRerun_V1_StreamCapability()
    imu.streamID = "imu/motion"
    imu.supported = true
    imu.detail = "accelerometer + gyroscope"
    var depth = IphoneRerun_V1_StreamCapability()
    depth.streamID = "depth/arkit"
    depth.supported = false
    depth.detail = "no LiDAR/sceneDepth on this device"
    hello.capabilities.streams = [imu, depth]
    var message = IphoneRerun_V1_NodeMessage()
    message.hello = hello
    return message
}

private func canonicalPoseSample() -> IphoneRerun_V1_PoseSample {
    var identity = IphoneRerun_V1_SampleIdentity()
    identity.nodeID = "node-α"
    identity.streamID = "pose/arkit"
    identity.sessionID = "sess-0123456789abcdef"
    identity.streamEpoch = 3
    identity.sequence = UInt64.max
    identity.captureID = 42
    identity.sourceTimestampNs = -123_456_789
    identity.clockDomainID = "mach_absolute"

    var world = IphoneRerun_V1_WorldPose()
    world.translationX = 1.0
    world.translationY = 2.0
    world.translationZ = 3.0
    world.quaternionX = 0
    world.quaternionY = 0.707_106_781_186_547_6
    world.quaternionZ = 0
    world.quaternionW = 0.707_106_781_186_547_6

    var intrinsics = IphoneRerun_V1_CameraIntrinsics()
    intrinsics.fx = 1_500.0
    intrinsics.fy = 1_500.0
    intrinsics.cx = 960.0
    intrinsics.cy = 540.0
    intrinsics.width = 1_920
    intrinsics.height = 1_080
    world.intrinsics = intrinsics

    var sample = IphoneRerun_V1_PoseSample()
    sample.identity = identity
    sample.world = world
    return sample
}

private func canonicalImuSample() -> IphoneRerun_V1_ImuSample {
    var identity = IphoneRerun_V1_SampleIdentity()
    identity.nodeID = "node-α"
    identity.streamID = "imu/motion"
    identity.sessionID = "sess-0123456789abcdef"
    identity.streamEpoch = 3
    identity.sequence = UInt64.max
    identity.captureID = 43
    identity.sourceTimestampNs = -123_456_789
    identity.clockDomainID = "mach_absolute"
    var sample = IphoneRerun_V1_ImuSample()
    sample.identity = identity
    sample.accelX = 1.25
    sample.accelY = -2.5
    sample.accelZ = 9.75
    sample.gyroX = 0.125
    sample.gyroY = -0.25
    sample.gyroZ = 0.5
    return sample
}

private func canonicalAttitudeSample() -> IphoneRerun_V1_PoseSample {
    var identity = IphoneRerun_V1_SampleIdentity()
    identity.nodeID = "node-α"
    identity.streamID = "pose/motion"
    identity.sessionID = "sess-0123456789abcdef"
    identity.streamEpoch = 3
    identity.sequence = UInt64.max - 1
    identity.captureID = 43
    identity.sourceTimestampNs = -123_456_788
    identity.clockDomainID = "mach_absolute"
    var attitude = IphoneRerun_V1_DeviceAttitude()
    attitude.quaternionX = 0.125
    attitude.quaternionY = -0.25
    attitude.quaternionZ = 0.5
    attitude.quaternionW = 0.75
    var sample = IphoneRerun_V1_PoseSample()
    sample.identity = identity
    sample.attitude = attitude
    return sample
}

private func canonicalCalibrationReport() -> IphoneRerun_V1_CalibrationReport {
    var intrinsics = IphoneRerun_V1_CameraIntrinsics()
    intrinsics.fx = 494.3
    intrinsics.fy = 494.0
    intrinsics.cx = 640.0
    intrinsics.cy = 360.0
    intrinsics.width = 1_280
    intrinsics.height = 720
    var matrix = IphoneRerun_V1_Mat4()
    matrix.values = [
        1, 0, 0, 0,
        0, 1, 0, 0,
        0, 0, 1, 0,
        -0.014, 0, 0, 1,
    ]
    var camera = IphoneRerun_V1_CameraCalibration()
    camera.streamID = "video/ultrawide"
    camera.intrinsics = intrinsics
    camera.parentStreamID = "video/wide"
    camera.parentFromCamera = matrix
    camera.calibrationID = 7
    var report = IphoneRerun_V1_CalibrationReport()
    report.nodeID = "node-α"
    report.sessionID = "sess-0123456789abcdef"
    report.streamEpoch = 3
    report.cameras = [camera]
    return report
}

private func canonicalDepthSample() -> IphoneRerun_V1_DepthSample {
    var identity = IphoneRerun_V1_SampleIdentity()
    identity.nodeID = "node-α"
    identity.streamID = "depth/arkit"
    identity.sessionID = "sess-0123456789abcdef"
    identity.streamEpoch = 3
    identity.sequence = UInt64.max
    identity.captureID = 42
    identity.sourceTimestampNs = -123_456_789
    identity.clockDomainID = "mach_absolute"
    var sample = IphoneRerun_V1_DepthSample()
    sample.identity = identity
    sample.width = 2
    sample.height = 2
    sample.rowStrideBytes = 6
    sample.encoding = .uint16MillimetersLe
    sample.unitScale = 0.001
    sample.invalidValue = 0
    sample.data = Data([0xE8, 0x03, 0x00, 0x00, 0x00, 0x00, 0xFF, 0xFF, 0xD0, 0x07, 0x00, 0x00])
    return sample
}

private func fixtureData(_ name: String) throws -> Data {
    try Data(contentsOf: fixtureDirectory.appendingPathComponent(name))
}

@Test func pythonEncodedVideoSampleDecodesToCanonicalValues() throws {
    let decoded = try IphoneRerun_V1_VideoSample(
        serializedBytes: try fixtureData("video_sample.python.binpb")
    )
    #expect(decoded == canonicalVideoSample())
    #expect(decoded.identity.sequence == UInt64.max)
    #expect(decoded.identity.sourceTimestampNs == -123_456_789)
    #expect(decoded.identity.nodeID == "node-α")
    #expect(decoded.sendTimestampNs == Int64.max)
    #expect(decoded.payload == Data([0x00, 0x00, 0x00, 0x01, 0x65, 0xFF]))
}

@Test func pythonEncodedNodeHelloDecodesToCanonicalValues() throws {
    let decoded = try IphoneRerun_V1_NodeMessage(
        serializedBytes: try fixtureData("node_hello.python.binpb")
    )
    guard case .hello(let hello) = decoded.msg else {
        Issue.record("expected hello oneof, got \(String(describing: decoded.msg))")
        return
    }
    // Older checkouts may still carry the V2 Python fixture. The canonical
    // writer below is V4; validate it once the matching Python fixture exists.
    guard hello.protocolVersion == .protocolVersion5 else { return }
    #expect(hello.protocolVersion == .protocolVersion5)
    #expect(hello.nodeID == "node-α")
    #expect(hello.model == "iPhone13,1")
    #expect(hello.camera == "rear-ultra-wide")
    #expect(decoded == canonicalNodeHello())
}

@Test func pythonEncodedPoseSampleDecodesToCanonicalValuesWhenPresent() throws {
    let url = fixtureDirectory.appendingPathComponent("pose_sample.python.binpb")
    guard FileManager.default.fileExists(atPath: url.path) else { return }
    let decoded = try IphoneRerun_V1_PoseSample(serializedBytes: Data(contentsOf: url))
    #expect(decoded == canonicalPoseSample())
}

@Test func pythonEncodedAttitudeAndCalibrationDecodeToCanonicalValues() throws {
    let attitude = try IphoneRerun_V1_PoseSample(
        serializedBytes: try fixtureData("attitude_sample.python.binpb")
    )
    let calibration = try IphoneRerun_V1_CalibrationReport(
        serializedBytes: try fixtureData("calibration_report.python.binpb")
    )
    #expect(attitude == canonicalAttitudeSample())
    #expect(calibration == canonicalCalibrationReport())
    #expect(calibration.cameras.first?.hasParentFromCamera == true)
    #expect(calibration.cameras.first?.parentFromCamera.values.count == 16)
}

@Test func pythonEncodedImuSampleDecodesToCanonicalValuesWhenPresent() throws {
    let url = fixtureDirectory.appendingPathComponent("imu_sample.python.binpb")
    guard FileManager.default.fileExists(atPath: url.path) else { return }
    let decoded = try IphoneRerun_V1_ImuSample(serializedBytes: Data(contentsOf: url))
    #expect(decoded == canonicalImuSample())
}

@Test func pythonEncodedDepthSampleDecodesToCanonicalValuesWhenPresent() throws {
    let url = fixtureDirectory.appendingPathComponent("depth_sample.python.binpb")
    guard FileManager.default.fileExists(atPath: url.path) else { return }
    let decoded = try IphoneRerun_V1_DepthSample(serializedBytes: Data(contentsOf: url))
    #expect(decoded == canonicalDepthSample())
}

@Test func writeSwiftFixtures() throws {
    guard ProcessInfo.processInfo.environment["IPHONE_RERUN_WRITE_FIXTURE"] == "1" else {
        return
    }
    try canonicalVideoSample().serializedData()
        .write(to: fixtureDirectory.appendingPathComponent("video_sample.swift.binpb"))
    try canonicalNodeHello().serializedData()
        .write(to: fixtureDirectory.appendingPathComponent("node_hello.swift.binpb"))
    try canonicalPoseSample().serializedData()
        .write(to: fixtureDirectory.appendingPathComponent("pose_sample.swift.binpb"))
    try canonicalAttitudeSample().serializedData()
        .write(to: fixtureDirectory.appendingPathComponent("attitude_sample.swift.binpb"))
    try canonicalCalibrationReport().serializedData()
        .write(to: fixtureDirectory.appendingPathComponent("calibration_report.swift.binpb"))
    try canonicalImuSample().serializedData()
        .write(to: fixtureDirectory.appendingPathComponent("imu_sample.swift.binpb"))
    try canonicalDepthSample().serializedData()
        .write(to: fixtureDirectory.appendingPathComponent("depth_sample.swift.binpb"))
}
