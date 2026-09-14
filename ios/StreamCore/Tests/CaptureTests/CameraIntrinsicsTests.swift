import Testing
import StreamCore

@Test func depthCalibrationScalesToEncodedImageDimensions() throws {
    var calibration = CameraIntrinsics()
    calibration.fx = 1000; calibration.fy = 1000
    calibration.cx = 800; calibration.cy = 450
    calibration.width = 1600; calibration.height = 900
    let depth = try #require(calibration.scaled(width: 256, height: 144))
    #expect(depth.fx == 160)
    #expect(depth.fy == 160)
    #expect(depth.cx == 128)
    #expect(depth.cy == 72)
    #expect(depth.width == 256 && depth.height == 144)
    #expect(CameraIntrinsics().scaled(width: 256, height: 144) == nil)
}
