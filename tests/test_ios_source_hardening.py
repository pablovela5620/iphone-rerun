"""Frozen app-target source checks with no practical StreamCore behavioral twin.

Do not add grep tests for new iOS logic here. Extract that logic into StreamCore
and cover it with behavioral Swift tests instead.
"""

import plistlib
from pathlib import Path


def test_every_arkit_delegate_callback_rejects_stale_sessions() -> None:
    """Queued callbacks from a stopped ARSession cannot mutate a new run."""
    source: str = Path("ios/iPhoneRerun/ARKitSource.swift").read_text()
    delegate_signatures: tuple[str, ...] = (
        "func session(_ session: ARSession, didUpdate frame: ARFrame)",
        "func session(_ session: ARSession, didFailWithError error: Error)",
        "func sessionWasInterrupted(_ session: ARSession)",
        "func sessionInterruptionEnded(_ session: ARSession)",
    )
    for signature in delegate_signatures:
        body_prefix: str = source.split(signature, maxsplit=1)[1][:180]
        assert "guard session === self.session else { return }" in body_prefix


def test_arkit_start_cannot_reuse_a_stopped_generation_encoder() -> None:
    """A fresh ARSession starts with no encoder left by a stale callback."""
    source: str = Path("ios/iPhoneRerun/ARKitSource.swift").read_text()
    start_body: str = source.split("private func startLocked() throws", maxsplit=1)[1]
    start_body = start_body.split("private func stopLocked()", maxsplit=1)[0]
    assert "encoder = nil" in start_body


def test_capture_sources_share_stream_models_codec_id_allocator() -> None:
    """Mode switches cannot reuse codec configuration identifiers."""
    model: str = Path("ios/iPhoneRerun/StreamModel.swift").read_text()
    arkit: str = Path("ios/iPhoneRerun/ARKitSource.swift").read_text()
    dual: str = Path("ios/iPhoneRerun/MultiCamSource.swift").read_text()

    assert "let codecConfigIDs = CodecConfigIDAllocator()" in model
    assert "ARKitSource(codecConfigIDs: codecConfigIDs)" in model
    assert "MultiCamSource(codecConfigIDs: codecConfigIDs)" in model
    assert "codecConfigIDs.allocate()" in arkit
    assert "codecConfigIDs.allocate()" in dual


def test_factory_calibration_claims_completion_before_queue_confined_teardown() -> None:
    """Photo completion and timeout cannot race AVCaptureSession teardown."""
    source: str = Path("ios/iPhoneRerun/FactoryCalibration.swift").read_text()
    finish: str = source.split("private func finish(_ extrinsic: [Float]?)", maxsplit=1)[1]
    finish = finish.split("private static func parentFromCamera", maxsplit=1)[0]
    claim_index: int = finish.index("state.withLock")
    winner_index: int = finish.index("guard let continuation")
    teardown_index: int = finish.index("queue.async")
    assert claim_index < winner_index < teardown_index
    assert "self.session?.stopRunning()" in finish[teardown_index:]
    assert "self.session = nil" in finish[teardown_index:]


def test_dual_calibration_revision_is_monotonic_and_shared_by_rig() -> None:
    """Every newly derived dual-camera rig receives one fresh revision."""
    source: str = Path("ios/iPhoneRerun/MultiCamSource.swift").read_text()
    assert "private let calibrationRevision = Mutex<UInt32>(0)" in source
    assert "value += 1" in source
    assert "wideCalibration.calibrationID = revision" in source
    assert "ultraWideCalibration.calibrationID = revision" in source


def test_dual_encoded_callback_does_not_spawn_one_main_actor_task_per_frame() -> None:
    """Dual UI counters update from runtime status instead of frame callbacks."""
    source: str = Path("ios/iPhoneRerun/MultiCamSource.swift").read_text()
    callback: str = source.split("extension MultiCamSource: CaptureSource", maxsplit=1)[1]
    callback = callback.split("func clearRuntimeCallbacks()", maxsplit=1)[0]
    assert "Task { @MainActor" not in callback
    assert "onEncodedSample = submissions.video" in callback
    assert "Int(snapshot.lastSequence)" in source
    model: str = Path("ios/iPhoneRerun/StreamModel.swift").read_text()
    assert "source.samplesEncoded(" in model


def test_imu_callbacks_reject_samples_queued_by_a_previous_capture() -> None:
    """A stopped CoreMotion callback cannot enter the next capture's epoch."""
    source: str = Path("ios/iPhoneRerun/ImuSource.swift").read_text()
    helper: str = source.split("private func ifCurrent", maxsplit=1)[1]
    helper = helper.split("func start(includeAttitude", maxsplit=1)[0]
    start: str = source.split("func start(includeAttitude: Bool = false)", maxsplit=1)[1]
    start = start.split("func stop()", maxsplit=1)[0]
    stop: str = source.split("func stop()", maxsplit=1)[1]

    assert "state.generation &+= 1" in start
    assert "let generation = state.generation" in start
    assert start.count("self.ifCurrent(generation)") >= 2
    assert "state.withLock" in helper
    assert "state.active && state.generation == generation" in helper
    assert "let values:" not in start
    assert "state.active = false" in stop
    assert "state.generation &+= 1" in stop


def test_motion_attitude_uses_guarded_generation_and_in_flight_barrier() -> None:
    """CoreMotion attitude cannot escape stop or a superseding capture."""
    source: str = Path("ios/iPhoneRerun/ImuSource.swift").read_text()
    motion: str = source.split("manager.startDeviceMotionUpdates", maxsplit=1)[1]
    motion = motion.split("func stop()", maxsplit=1)[0]

    assert "using: .xArbitraryZVertical" in motion
    assert "self.ifCurrent(generation)" in motion
    assert "manager.stopDeviceMotionUpdates()" in source


def test_core_motion_sources_have_a_truthful_bundle_usage_description() -> None:
    """Starting any CoreMotion service requires the app's motion disclosure."""
    source: str = Path("ios/iPhoneRerun/ImuSource.swift").read_text()
    core_motion_starts: tuple[str, ...] = (
        "startAccelerometerUpdates",
        "startGyroUpdates",
        "startDeviceMotionUpdates",
    )
    assert any(start in source for start in core_motion_starts)
    with Path("ios/iPhoneRerun/Info.plist").open("rb") as plist_file:
        info: dict[str, object] = plistlib.load(plist_file)
    description: object | None = info.get("NSMotionUsageDescription")
    assert isinstance(description, str)
    assert "orients the camera rig" in description


def test_video_payload_serialization_runs_outside_capture_mutex() -> None:
    """Dual video holds the global capture mutex only for admission identity."""
    source: str = Path(
        "ios/StreamCore/Sources/StreamCore/NodeRuntimeSubmission.swift"
    ).read_text()
    submit: str = source.split("public nonisolated func submitVideoSample", maxsplit=1)[1]
    submit = submit.split("public nonisolated func submitImuSample", maxsplit=1)[0]
    locked: str = submit.split("captureState.withLock", maxsplit=1)[1]
    locked = locked.split("guard let accepted", maxsplit=1)[0]
    assert "serializedData" not in locked
    assert submit.index("guard let accepted") < submit.index("sample.serializedData()")
    runtime: str = Path("ios/StreamCore/Sources/StreamCore/NodeRuntime.swift").read_text()
    assert "captureSubmissionBarrier.stopAndWait()" in runtime


def test_replacement_runtime_applies_full_depth_configuration_before_start() -> None:
    """A reused capture source is reset from each new runtime before it can start."""
    source: str = Path("ios/iPhoneRerun/StreamModel.swift").read_text()
    connect: str = source.split("private func connect(host: String, port: Int) async", maxsplit=1)[1]
    connect = connect.split("private func configureCaptureCallbacks", maxsplit=1)[0]
    snapshot_index: int = connect.index("await runtime.appliedConfigurationSnapshot()")
    reset_index: int = connect.index("await applyDepthConfiguration(initialApplied, to: source)")
    start_index: int = connect.index("await runtime.start()")
    assert snapshot_index < reset_index < start_index
    helper: str = source.split("private func applyDepthConfiguration(", maxsplit=1)[1]
    helper = helper.split("private func", maxsplit=1)[0]
    assert helper.index("applied.streamEnabled(source.depthStreamID)") < helper.index(
        "await source.setDepthEnabled(enabled)"
    )


def test_preview_handoff_is_bounded_off_queue_and_after_encoder_submission() -> None:
    """Capture callbacks only retain a latest frame after submitting encode."""
    for path, callback_start, callback_end in (
        (
            "ios/iPhoneRerun/ARKitSource.swift",
            "func session(_ session: ARSession, didUpdate frame: ARFrame)",
            "private static func extractDepth",
        ),
        (
            "ios/iPhoneRerun/MultiCamSource.swift",
            "func captureOutput(",
            "func depthDataOutput(",
        ),
    ):
        source = Path(path).read_text()
        callback = source.split(callback_start, maxsplit=1)[1].split(callback_end, maxsplit=1)[0]
        lookup = "callbacks.withLock({ $0.previewFrame })"
        assert lookup in callback
        assert "previewHandoff.submit(" in callback
        assert callback.index("encoder.encode(") < callback.index("previewHandoff.submit(")
        assert "makeSampleBuffer" not in callback
        assert "preview(sampleBuffer)" not in callback
        assert "CMSampleBufferGetSampleAttachmentsArray" not in callback

    generic = Path(
        "ios/StreamCore/Sources/StreamCore/LatestFrameHandoff.swift"
    ).read_text()
    assert "static func cameraPreview(" in generic
    assert 'label: "com.emve.iphonererun.preview-handoff' in generic
    assert "pending = Mutex<PendingFrame?>(nil)" in generic
    assert "slot = frame" in generic
    assert "guard shouldSchedule else { return }" in generic
    assert generic.index("queue.async") < generic.index("private func drain()")


def test_depth_preview_handoff_runs_after_stream_submit_and_off_capture_queue() -> None:
    """Depth capture delegates submit streaming data before bounded preview work."""
    arkit = Path("ios/iPhoneRerun/ARKitSource.swift").read_text()
    arkit_callback = arkit.split(
        "func session(_ session: ARSession, didUpdate frame: ARFrame)", maxsplit=1
    )[1].split("private static func extractDepth", maxsplit=1)[0]
    assert arkit_callback.index("$0.encodedSample") < arkit_callback.index(
        "depthPreviewHandoff.submit("
    )
    assert "DepthPreviewColorizer" not in arkit_callback

    multicam = Path("ios/iPhoneRerun/MultiCamSource.swift").read_text()
    depth_callback = multicam.split("func depthDataOutput(", maxsplit=1)[1].split(
        "private func encoder(", maxsplit=1
    )[0]
    assert depth_callback.index("$0.depthSample") < depth_callback.index(
        "depthPreviewHandoff.submit("
    )
    assert "DepthPreviewColorizer" not in depth_callback

    handoff = Path(
        "ios/StreamCore/Sources/StreamCore/LatestFrameHandoff.swift"
    ).read_text()
    assert "static func depthPreview(" in handoff
    assert 'label: "com.emve.iphonererun.depth-preview-handoff' in handoff
    assert "DepthPreviewColorizer()" in handoff


def test_preview_display_drops_frames_when_layer_is_not_ready() -> None:
    """Backpressure from display never reaches either capture/encode path."""
    source = Path("ios/iPhoneRerun/CameraPreviewView.swift").read_text()
    assert "displayLayer.sampleBufferRenderer" in source
    assert "guard renderer.isReadyForMoreMediaData else { return }" in source
    assert source.index("isReadyForMoreMediaData") < source.index("renderer.enqueue(sample.value)")


def test_preview_renderer_lifecycle_is_generation_ordered() -> None:
    """One executor orders renderer enqueue, recovery, flush, and teardown."""
    source = Path("ios/iPhoneRerun/CameraPreviewView.swift").read_text()
    assert "final class PreviewRendererExecutor" in source
    assert "private let queue = DispatchQueue" in source
    assert "flush(removingDisplayedImage:" in source
    assert "flushAndRemoveImage" not in source
    assert "layer.enqueue(" not in source
    assert "self.currentGeneration.withLock({ $0 == generation })" in source
    assert "static func dismantleUIView" in source
    assert "uninstallPreviewTargets" in source
    model = Path("ios/iPhoneRerun/StreamModel.swift").read_text()
    clear = model.split("private func clearPreviewCallbacksAndFlush(", maxsplit=1)[1]
    clear = clear.split("private func restartForModeChange", maxsplit=1)[0]
    assert clear.index("previewGeneration &+= 1") < clear.index("channel.flush(")
    assert clear.index("channel.flush(") < clear.index("sessionSource?.clearPreviewTargets()")


def test_depth_preview_has_independent_latch_and_paired_installation() -> None:
    source = Path("ios/iPhoneRerun/StreamModel.swift").read_text()
    assert "final class PreviewChannel" in source
    assert "private(set) var hasFrame = false" in source
    assert "var previewHasFrame: Bool { cameraPreviewChannel.hasFrame }" in source
    assert "var depthPreviewHasFrame: Bool { depthPreviewChannel.hasFrame }" in source
    assert "let cameraPreviewChannel = PreviewChannel()" in source
    assert "let depthPreviewChannel = PreviewChannel()" in source
    assert "camera: any PreviewRenderTarget" in source
    assert "depth: any PreviewRenderTarget" in source
    assert "zip(previewChannels, [camera, depth])" in source
    assert "func didDisplayFirstFrame(generation: UInt64)" in source
    assert "func didFlush(generation: UInt64)" in source
    assert "guard generation == activeGeneration" in source
    clear = source.split("private func clearPreviewCallbacksAndFlush(", maxsplit=1)[1]
    clear = clear.split("private func restartForModeChange", maxsplit=1)[0]
    assert "for channel in previewChannels" in clear
    assert "channel.flush(invalidatedBy: invalidatedGeneration)" in clear

    view = Path("ios/iPhoneRerun/CameraPreviewView.swift").read_text()
    assert view.count("PreviewRendererExecutor(") >= 2
    assert "enum PreviewPane" not in view
    assert "private weak var model: StreamModel?" not in view
    assert "didDisplayFirstFrame:" in view
    assert "didFlush:" in view
    assert 'accessibilityIdentifier = "depth-preview"' in view


def test_depth_toggle_restarts_both_preview_panes_on_the_new_generation() -> None:
    """A live depth toggle rejects stale work and only the new generation relatches."""
    source = Path("ios/iPhoneRerun/StreamModel.swift").read_text()
    handler = source.split(
        "private func applyDepthEnabledState(", maxsplit=1
    )[1].split("private func", maxsplit=1)[0]
    assert "guard depthPreviewEnabled != enabled else { return }" in handler
    assert handler.index("depthPreviewEnabled = enabled") < handler.index(
        "guard captureActive else { return }"
    )
    assert "restartPreviewCallbacksForDepthChange()" in handler

    restart = source.split(
        "private func restartPreviewCallbacksForDepthChange()", maxsplit=1
    )[1].split("private func", maxsplit=1)[0]
    assert restart.index("clearPreviewCallbacksAndFlush(reactivateDemo: false)") < restart.index(
        "activatePreviewCallbacks(for: sessionSource)"
    )

    pane = source.split("final class PreviewChannel", maxsplit=1)[1].split(
        "/// Wires Bonjour", maxsplit=1
    )[0]
    assert "hasFrame = false" in pane
    assert "guard generation == activeGeneration, target != nil else { return }" in pane


def test_preview_demo_is_simulator_only_and_replaceable() -> None:
    """The demo cannot run on devices and teardown releases its timer target."""
    source = Path("ios/iPhoneRerun/PreviewDemoSource.swift").read_text()
    assert "#if targetEnvironment(simulator)" in source
    assert "return false" in source
    assert "handler = enqueue" in source
    assert "depthHandler = depthEnqueue" in source
    assert "DepthPreviewDemoGenerator.makeFrame" in source
    assert "depthHandoff.submit(" in source
    stop = source.split("func stop()", maxsplit=1)[1]
    assert "timer?.setEventHandler {}" in stop
    assert "handler = nil" in stop


def test_stream_view_adapts_to_compact_height_without_losing_rows() -> None:
    """Landscape keeps a large preview and scroll-reachable diagnostics."""
    source = Path("ios/iPhoneRerun/iPhoneRerunApp.swift").read_text()
    stream_view = source.split("struct StreamView", maxsplit=1)[1]
    assert "@Environment(\\.verticalSizeClass)" in stream_view
    assert "ScrollView" in stream_view
    assert "verticalSizeClass == .compact" in stream_view
    assert "HStack" in stream_view
    assert 'accessibilityIdentifier("stream-active")' in stream_view
    assert 'accessibilityIdentifier("capture-mode")' in stream_view
