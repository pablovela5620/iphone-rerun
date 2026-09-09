import Foundation
import LocalRecorder
import SensorProto

extension NodeRuntime {
    /// Accepts a captured access unit synchronously; capture never waits on I/O.
    public nonisolated func submitVideoSample(
        streamID: String,
        sourceTimestampNs: Int64,
        keyframe: Bool,
        codecConfigId: UInt32,
        payload: Data
    ) {
        guard captureSubmissionBarrier.begin() else { return }
        defer { captureSubmissionBarrier.end() }
        let accepted = captureState.withLock { state -> (
            nodeID: String, sessionID: String, epoch: UInt64, sequence: UInt64,
            captureID: UInt64, queue: BoundedSampleQueue<IphoneRerun_V1_VideoSample>
        )? in
            guard state.active, let channel = state.videoChannels[streamID],
                  let queue = channel.queue else { return nil }
            let sequence = channel.nextSequence
            let captureID = state.nextCaptureID
            channel.nextSequence += 1
            state.nextCaptureID += 1
            return (state.nodeID, state.sessionID, state.epoch, sequence, captureID, queue)
        }
        guard let accepted else { return }
        let sample = Self.makeVideoSample(
            nodeID: accepted.nodeID,
            sessionID: accepted.sessionID,
            epoch: accepted.epoch,
            streamID: streamID,
            sequence: accepted.sequence,
            captureID: accepted.captureID,
            sourceTimestampNs: sourceTimestampNs,
            keyframe: keyframe,
            codecConfigID: codecConfigId,
            payload: payload
        )
        if let data = try? sample.serializedData() {
            submitRecorded(
                sample.identity, protoName: IphoneRerun_V1_VideoSample.protoMessageName,
                data: data, isVideo: true, keyframe: keyframe
            )
        }
        accepted.queue.enqueue(sample)
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    /// Accepts one CoreMotion accelerometer/gyroscope reading without awaiting I/O.
    public nonisolated func submitImuSample(
        sourceTimestampNs: Int64,
        accel: (x: Double, y: Double, z: Double),
        gyro: (x: Double, y: Double, z: Double)
    ) {
        captureState.withLock { state in
            guard state.active, state.imuEnabled else { return }
            let sequence = state.imuChannel.nextSequence
            let captureID = state.nextImuCaptureID
            state.imuChannel.nextSequence += 1
            state.nextImuCaptureID += 1
            var sample = IphoneRerun_V1_ImuSample()
            sample.identity = Self.sampleIdentity(
                state: state,
                streamID: Self.imuStreamID,
                sequence: sequence,
                captureID: captureID,
                sourceTimestampNs: sourceTimestampNs
            )
            sample.accelX = accel.x
            sample.accelY = accel.y
            sample.accelZ = accel.z
            sample.gyroX = gyro.x
            sample.gyroY = gyro.y
            sample.gyroZ = gyro.z
            if let data = try? sample.serializedData() {
                self.submitRecorded(
                    sample.identity, protoName: IphoneRerun_V1_ImuSample.protoMessageName, data: data
                )
            }
            state.imuChannel.queue?.enqueue(sample)
        }
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    /// Enqueues one orientation-only CoreMotion attitude on the pose RPC.
    public nonisolated func submitMotionPose(
        sourceTimestampNs: Int64,
        attitude: IphoneRerun_V1_DeviceAttitude
    ) {
        captureState.withLock { state in
            guard state.active, state.poseEnabled,
                  activePoseStreamID == NodeRuntimeStream.poseMotion
            else { return }
            let sequence = state.poseChannel.nextSequence
            let captureID = state.nextPoseCaptureID
            state.poseChannel.nextSequence += 1
            state.nextPoseCaptureID += 1
            var sample = IphoneRerun_V1_PoseSample()
            sample.identity = Self.sampleIdentity(
                state: state,
                streamID: activePoseStreamID,
                sequence: sequence,
                captureID: captureID,
                sourceTimestampNs: sourceTimestampNs
            )
            sample.attitude = attitude
            if let data = try? sample.serializedData() {
                self.submitRecorded(
                    sample.identity,
                    protoName: IphoneRerun_V1_PoseSample.protoMessageName,
                    data: data
                )
            }
            state.poseChannel.queue?.enqueue(sample)
        }
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    /// Enqueues one independently delivered AVFoundation LiDAR depth frame.
    public nonisolated func submitDepthSample(
        sourceTimestampNs: Int64,
        packed: PackedDepthBuffer
    ) {
        guard captureSubmissionBarrier.begin() else { return }
        defer { captureSubmissionBarrier.end() }
        captureState.withLock { state in
            guard state.active, state.depthEnabled, let depthQueue = state.depthChannel.queue else { return }
            let sequence = state.depthChannel.nextSequence
            let captureID = state.nextCaptureID
            state.depthChannel.nextSequence += 1
            state.nextCaptureID += 1
            let sample = Self.makeDepthSample(
                state: state,
                sequence: sequence,
                captureID: captureID,
                sourceTimestampNs: sourceTimestampNs,
                width: UInt32(packed.width),
                height: UInt32(packed.height),
                rowStrideBytes: UInt32(packed.rowStrideBytes),
                data: packed.data,
                streamID: activeDepthStreamID
            )
            if let data = try? sample.serializedData() {
                self.submitRecorded(
                    sample.identity,
                    protoName: IphoneRerun_V1_DepthSample.protoMessageName,
                    data: data
                )
            }
            depthQueue.enqueue(sample)
        }
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    /// Enqueues video and pose from one ARFrame with one shared capture id.
    /// Each logical stream advances and drops independently.
    public nonisolated func submitArkitFrame(
        sourceTimestampNs: Int64,
        keyframe: Bool,
        codecConfigId: UInt32,
        payload: Data,
        world: IphoneRerun_V1_WorldPose,
        depth: ArkitDepthFrame? = nil
    ) {
        captureState.withLock { state in
            guard state.active, let videoChannel = state.videoChannels[primaryVideoStreamID],
                  let videoQueue = videoChannel.queue else { return }
            let captureID = state.nextCaptureID
            let videoSequence = videoChannel.nextSequence
            let poseSequence = state.poseChannel.nextSequence
            state.nextCaptureID += 1
            videoChannel.nextSequence += 1
            state.poseChannel.nextSequence += 1

            let video = Self.makeVideoSample(
                state: state,
                streamID: primaryVideoStreamID,
                sequence: videoSequence,
                captureID: captureID,
                sourceTimestampNs: sourceTimestampNs,
                keyframe: keyframe,
                codecConfigID: codecConfigId,
                payload: payload
            )

            var poseIdentity = video.identity
            poseIdentity.streamID = activePoseStreamID
            poseIdentity.sequence = poseSequence
            var poseSample = IphoneRerun_V1_PoseSample()
            poseSample.identity = poseIdentity
            poseSample.world = world

            if state.depthEnabled, let depth, let depthQueue = state.depthChannel.queue {
                let depthSample = Self.makeDepthSample(
                    state: state,
                    sequence: state.depthChannel.nextSequence,
                    captureID: captureID,
                    sourceTimestampNs: sourceTimestampNs,
                    width: depth.width,
                    height: depth.height,
                    rowStrideBytes: depth.width * 2,
                    data: depth.depthMillimetersLE,
                    streamID: activeDepthStreamID
                )
                state.depthChannel.nextSequence += 1
                if let data = try? depthSample.serializedData() {
                    self.submitRecorded(depthSample.identity, protoName: IphoneRerun_V1_DepthSample.protoMessageName,
                                        data: data)
                }
                depthQueue.enqueue(depthSample)

                if state.confidenceEnabled, let confidence = depth.confidence,
                   let confidenceQueue = state.confidenceChannel.queue {
                    let confidenceSample = Self.makeConfidenceSample(
                        state: state,
                        sequence: state.confidenceChannel.nextSequence,
                        captureID: captureID,
                        sourceTimestampNs: sourceTimestampNs,
                        width: depth.width,
                        height: depth.height,
                        data: confidence
                    )
                    state.confidenceChannel.nextSequence += 1
                    if let data = try? confidenceSample.serializedData() {
                        self.submitRecorded(confidenceSample.identity,
                                            protoName: IphoneRerun_V1_ConfidenceSample.protoMessageName, data: data)
                    }
                    confidenceQueue.enqueue(confidenceSample)
                }
            }

            if let data = try? video.serializedData() {
                self.submitRecorded(video.identity, protoName: IphoneRerun_V1_VideoSample.protoMessageName,
                                    data: data, isVideo: true, keyframe: keyframe)
            }
            if let data = try? poseSample.serializedData() {
                self.submitRecorded(poseSample.identity, protoName: IphoneRerun_V1_PoseSample.protoMessageName,
                                    data: data)
            }
            videoQueue.enqueue(video)
            state.poseChannel.queue?.enqueue(poseSample)
        }
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    private nonisolated func submitRecorded(
        _ identity: IphoneRerun_V1_SampleIdentity, protoName: String, data: Data,
        isVideo: Bool = false, keyframe: Bool = false
    ) {
        recorderIngress?.submit(RecordedSample(
            streamID: identity.streamID, protoName: protoName, sessionID: identity.sessionID,
            epoch: identity.streamEpoch, sequence: identity.sequence, isVideo: isVideo,
            keyframe: keyframe, data: data,
            ingestTimeNs: UInt64(max(0, NodeClock.nowNanoseconds()))
        ))
    }

    private nonisolated static func makeVideoSample(
        state: borrowing CaptureState<Transport>,
        streamID: String,
        sequence: UInt64,
        captureID: UInt64,
        sourceTimestampNs: Int64,
        keyframe: Bool,
        codecConfigID: UInt32,
        payload: Data
    ) -> IphoneRerun_V1_VideoSample {
        makeVideoSample(
            nodeID: state.nodeID,
            sessionID: state.sessionID,
            epoch: state.epoch,
            streamID: streamID,
            sequence: sequence,
            captureID: captureID,
            sourceTimestampNs: sourceTimestampNs,
            keyframe: keyframe,
            codecConfigID: codecConfigID,
            payload: payload
        )
    }

    private nonisolated static func makeVideoSample(
        nodeID: String,
        sessionID: String,
        epoch: UInt64,
        streamID: String,
        sequence: UInt64,
        captureID: UInt64,
        sourceTimestampNs: Int64,
        keyframe: Bool,
        codecConfigID: UInt32,
        payload: Data
    ) -> IphoneRerun_V1_VideoSample {
        var sample = IphoneRerun_V1_VideoSample()
        var identity = IphoneRerun_V1_SampleIdentity()
        identity.nodeID = nodeID
        identity.streamID = streamID
        identity.sessionID = sessionID
        identity.streamEpoch = epoch
        identity.sequence = sequence
        identity.captureID = captureID
        identity.sourceTimestampNs = sourceTimestampNs
        identity.clockDomainID = NodeClock.clockDomainID
        sample.identity = identity
        sample.keyframe = keyframe
        sample.codecConfigID = codecConfigID
        sample.payload = payload
        return sample
    }

    private nonisolated static func makeDepthSample(
        state: borrowing CaptureState<Transport>,
        sequence: UInt64,
        captureID: UInt64,
        sourceTimestampNs: Int64,
        width: UInt32,
        height: UInt32,
        rowStrideBytes: UInt32,
        data: Data,
        streamID: String
    ) -> IphoneRerun_V1_DepthSample {
        var sample = IphoneRerun_V1_DepthSample()
        sample.identity = sampleIdentity(
            state: state,
            streamID: streamID,
            sequence: sequence,
            captureID: captureID,
            sourceTimestampNs: sourceTimestampNs
        )
        sample.width = width
        sample.height = height
        sample.rowStrideBytes = rowStrideBytes
        sample.encoding = .uint16MillimetersLe
        sample.unitScale = 0.001
        sample.invalidValue = 0
        if let png = DepthPNG.encode(width: Int(width), height: Int(height), rowStrideBytes: Int(rowStrideBytes), data: data) {
            sample.encoding = .pngUint16Millimeters
            sample.rowStrideBytes = width * 2
            sample.data = png
        } else {
            // Preserve capture on an encoder failure; raw depth remains supported.
            sample.data = data
        }
        return sample
    }

    private nonisolated static func makeConfidenceSample(
        state: borrowing CaptureState<Transport>,
        sequence: UInt64,
        captureID: UInt64,
        sourceTimestampNs: Int64,
        width: UInt32,
        height: UInt32,
        data: Data
    ) -> IphoneRerun_V1_ConfidenceSample {
        var sample = IphoneRerun_V1_ConfidenceSample()
        sample.identity = sampleIdentity(
            state: state,
            streamID: confidenceStreamID,
            sequence: sequence,
            captureID: captureID,
            sourceTimestampNs: sourceTimestampNs
        )
        sample.width = width
        sample.height = height
        sample.rowStrideBytes = width
        sample.data = data
        return sample
    }

    private nonisolated static func sampleIdentity(
        state: borrowing CaptureState<Transport>,
        streamID: String,
        sequence: UInt64,
        captureID: UInt64,
        sourceTimestampNs: Int64
    ) -> IphoneRerun_V1_SampleIdentity {
        var identity = IphoneRerun_V1_SampleIdentity()
        identity.nodeID = state.nodeID
        identity.streamID = streamID
        identity.sessionID = state.sessionID
        identity.streamEpoch = state.epoch
        identity.sequence = sequence
        identity.captureID = captureID
        identity.sourceTimestampNs = sourceTimestampNs
        identity.clockDomainID = NodeClock.clockDomainID
        return identity
    }
}
