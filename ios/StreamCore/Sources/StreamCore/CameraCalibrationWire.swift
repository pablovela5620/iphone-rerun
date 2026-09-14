
/// Constructs camera calibration metadata while preserving an unavailable extrinsic.
public enum CameraCalibrationWire {
    public static func make(
        streamID: String,
        intrinsics: CameraIntrinsics,
        parentStreamID: String,
        parentFromCamera: [Float]?,
        calibrationID: UInt32
    ) -> CameraCalibration {
        var calibration = CameraCalibration()
        calibration.streamID = streamID
        calibration.intrinsics = intrinsics
        calibration.parentStreamID = parentStreamID
        if let parentFromCamera, parentFromCamera.count == 16 {
            var matrix = CalibrationMatrix()
            matrix.values = parentFromCamera
            calibration.parentFromCamera = matrix
        }
        calibration.calibrationID = calibrationID
        return calibration
    }
}
