import LocalRecorder
import SensorProto

extension NodeRuntime {
    func emitStatus() async {
        guard welcomed else { return }
        let values = metrics.withLock { metrics in
            (metrics.lastCaptureToSendNs, metrics.lastError)
        }
        let channels = captureState.withLock { $0.channelSnapshots }
        var status = IphoneRerun_V1_NodeStatus()
        status.state = streaming ? .streaming : .ready
        status.streamEpoch = epoch
        status.lastSequence = channelSnapshot(for: primaryVideoStreamID)?.lastSequence ?? 0
        status.localDrops = channels.reduce(0) { $0 + $1.drops }
        status.lastCaptureToSendNs = values.0
        status.lastError = values.1
        let deviceHealth = health.withLock { ($0.thermalState, $0.batteryLevel) }
        status.thermalState = deviceHealth.0.protobuf
        status.batteryLevel = deviceHealth.1
        status.appliedConfiguration = appliedConfiguration
        status.recording = await recorder?.state().protobuf ?? IphoneRerun_V1_RecordingState()
        status.streams = makeStreamTelemetry()
        var message = IphoneRerun_V1_NodeMessage()
        message.status = status
        controlContinuation?.yield(message)
    }

    func transition(to newState: NodeRuntimeState) {
        state = newState
        callbacks.onStateChange(makeSnapshot())
    }

    func publishSnapshot() {
        callbacks.onStateChange(makeSnapshot())
    }

    nonisolated func channelSnapshot(for streamID: String) -> StreamChannelSnapshot? {
        captureState.withLock { $0.channelSnapshot(for: streamID) }
    }

    private func makeStreamTelemetry() -> [IphoneRerun_V1_StreamTelemetry] {
        guard streaming else { return [] }
        let started = metrics.withLock { $0.epochStartedNs }
        let elapsed = max(0, NodeClock.nowNanoseconds() - started)
        func make(_ channel: StreamChannelSnapshot) -> IphoneRerun_V1_StreamTelemetry {
            var telemetry = IphoneRerun_V1_StreamTelemetry()
            telemetry.streamID = channel.streamID
            telemetry.streamEpoch = epoch
            telemetry.lastSequence = channel.lastSequence
            telemetry.localDrops = channel.drops
            telemetry.queueDepth = UInt64(channel.queueDepth)
            telemetry.rateHz = elapsed > 0
                ? Double(channel.lastSequence) * 1_000_000_000 / Double(elapsed)
                : 0
            return telemetry
        }
        return appliedConfiguration.streams.compactMap { applied -> IphoneRerun_V1_StreamTelemetry? in
            guard applied.enabled, let channel = channelSnapshot(for: applied.streamID),
                  channel.senderActive else { return nil }
            return make(channel)
        }
    }

    func makeSnapshot() -> NodeRuntimeSnapshot {
        let samplesSent = metrics.withLock { $0.samplesSent }
        let video = channelSnapshot(for: primaryVideoStreamID)
        let pose = channelSnapshot(for: activePoseStreamID)
        let videoDrops = videoStreamIDs.reduce(0) {
            $0 + (channelSnapshot(for: $1)?.drops ?? 0)
        }
        return NodeRuntimeSnapshot(
            state: state,
            samplesSent: samplesSent,
            drops: videoDrops,
            epoch: epoch,
            lastSequence: video?.lastSequence ?? 0,
            poseDrops: pose?.drops ?? 0,
            poseLastSequence: pose?.lastSequence ?? 0
        )
    }
}
