import SensorProto
import StreamCore
import Testing

@Test func calibrationWithNilExtrinsicOmitsParentMatrix() {
    var intrinsics = IphoneRerun_V1_CameraIntrinsics()
    intrinsics.fx = 494.3
    intrinsics.fy = 494.0
    intrinsics.cx = 640.0
    intrinsics.cy = 360.0
    intrinsics.width = 1280
    intrinsics.height = 720

    let calibration = CameraCalibrationWire.make(
        streamID: NodeRuntimeStream.videoUltraWide,
        intrinsics: intrinsics,
        parentStreamID: NodeRuntimeStream.videoWide,
        parentFromCamera: nil,
        calibrationID: 7
    )

    #expect(calibration.parentStreamID == NodeRuntimeStream.videoWide)
    #expect(!calibration.hasParentFromCamera)
}

@Test func calibrationWithMalformedExtrinsicOmitsParentMatrix() {
    let calibration = CameraCalibrationWire.make(
        streamID: NodeRuntimeStream.videoUltraWide,
        intrinsics: IphoneRerun_V1_CameraIntrinsics(),
        parentStreamID: NodeRuntimeStream.videoWide,
        parentFromCamera: [Float](repeating: 0, count: 15),
        calibrationID: 7
    )

    #expect(calibration.parentStreamID == NodeRuntimeStream.videoWide)
    #expect(!calibration.hasParentFromCamera)
}
