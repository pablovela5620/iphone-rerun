import SensorProto

/// Constructs calibration protobufs while preserving an unavailable extrinsic.
public enum CameraCalibrationWire {
    public static func make(
        streamID: String,
        intrinsics: IphoneRerun_V1_CameraIntrinsics,
        parentStreamID: String,
        parentFromCamera: [Float]?,
        calibrationID: UInt32
    ) -> IphoneRerun_V1_CameraCalibration {
        var calibration = IphoneRerun_V1_CameraCalibration()
        calibration.streamID = streamID
        calibration.intrinsics = intrinsics
        calibration.parentStreamID = parentStreamID
        if let parentFromCamera, parentFromCamera.count == 16 {
            var matrix = IphoneRerun_V1_Mat4()
            matrix.values = parentFromCamera
            calibration.parentFromCamera = matrix
        }
        calibration.calibrationID = calibrationID
        return calibration
    }
}
