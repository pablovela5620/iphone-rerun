import LocalRecorder
import SensorProto

extension NodeRuntime {
    public func reportCalibration() async {
        let calibrationEpoch = epoch
        let calibrationSessionID = sessionID
        let cameras = await callbacks.onProvideCalibration()
        guard !cameras.isEmpty else { return }
        sendCalibration(
            cameras,
            epoch: calibrationEpoch,
            sessionID: calibrationSessionID
        )
    }

    func startCalibrationReporting() {
        calibrationTask?.cancel()
        let calibrationEpoch = epoch
        let calibrationSessionID = sessionID
        calibrationTask = Task {
            while !Task.isCancelled {
                let cameras = await callbacks.onProvideCalibration()
                guard !Task.isCancelled else { return }
                if !cameras.isEmpty {
                    self.sendCalibration(
                        cameras,
                        epoch: calibrationEpoch,
                        sessionID: calibrationSessionID
                    )
                    return
                }
                do {
                    try await Task.sleep(for: .milliseconds(250))
                } catch {
                    return
                }
            }
        }
    }

    private func sendCalibration(
        _ cameras: [IphoneRerun_V1_CameraCalibration],
        epoch calibrationEpoch: UInt64,
        sessionID calibrationSessionID: String
    ) {
        guard streaming, epoch == calibrationEpoch else { return }

        var report = IphoneRerun_V1_CalibrationReport()
        report.nodeID = identity.nodeID
        report.sessionID = calibrationSessionID
        report.streamEpoch = calibrationEpoch
        report.cameras = cameras
        var message = IphoneRerun_V1_NodeMessage()
        message.calibration = report
        controlContinuation?.yield(message)

        for camera in cameras {
            guard camera.streamID.hasPrefix(NodeRuntimeStream.videoPrefix)
                    || camera.streamID.hasPrefix(NodeRuntimeStream.depthPrefix)
            else { continue }
            var recordedReport = report
            recordedReport.cameras = [camera]
            guard let data = try? recordedReport.serializedData() else { continue }
            recorderIngress?.submit(RecordedSample(
                streamID: NodeRuntimeStream.calibrationStreamID(for: camera.streamID),
                protoName: IphoneRerun_V1_CalibrationReport.protoMessageName,
                sessionID: calibrationSessionID,
                epoch: calibrationEpoch,
                sequence: 1,
                data: data,
                ingestTimeNs: UInt64(max(0, NodeClock.nowNanoseconds()))
            ))
        }
    }
}
