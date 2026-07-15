"""Lifecycle contract checks for iOS capture sources outside SwiftPM."""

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
    source: str = Path("ios/iPhoneRerun/MultiCamSource.swift").read_text()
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
    source: str = Path("ios/iPhoneRerun/StreamModel.swift").read_text()
    callback: str = source.split("multiCamSource.onEncodedSample =", maxsplit=1)[1]
    callback = callback.split("let onError:", maxsplit=1)[0]
    assert "Task { @MainActor" not in callback
    assert "if mode == .dual { samplesEncoded = Int(snapshot.lastSequence) }" in source


def test_imu_callbacks_reject_samples_queued_by_a_previous_capture() -> None:
    """A stopped CoreMotion callback cannot enter the next capture's epoch."""
    source: str = Path("ios/iPhoneRerun/ImuSource.swift").read_text()
    start: str = source.split("func start(includeAttitude: Bool = false)", maxsplit=1)[1]
    start = start.split("func stop()", maxsplit=1)[0]
    stop: str = source.split("func stop()", maxsplit=1)[1]

    assert "state.generation &+= 1" in start
    assert "let generation = state.generation" in start
    assert start.count("CaptureLifecycleGuard.isCurrent(") >= 2
    callback_index: int = start.index("callback(")
    lock_index: int = start.rindex("self.state.withLock", 0, callback_index)
    assert lock_index < callback_index
    assert "let values:" not in start
    assert "state.active = false" in stop
    assert "state.generation &+= 1" in stop


def test_motion_attitude_uses_guarded_generation_and_in_flight_barrier() -> None:
    """CoreMotion attitude cannot escape stop or a superseding capture."""
    source: str = Path("ios/iPhoneRerun/ImuSource.swift").read_text()
    motion: str = source.split("manager.startDeviceMotionUpdates", maxsplit=1)[1]
    motion = motion.split("func stop()", maxsplit=1)[0]

    assert "using: .xArbitraryZVertical" in motion
    assert "CaptureLifecycleGuard.isCurrent(" in motion
    assert "callbackGeneration: generation" in motion
    callback_index: int = motion.index("callback(")
    lock_index: int = motion.rindex("self.state.withLock", 0, callback_index)
    assert lock_index < callback_index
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
    source: str = Path("ios/StreamCore/Sources/StreamCore/NodeRuntime.swift").read_text()
    submit: str = source.split("public nonisolated func submitVideoSample", maxsplit=1)[1]
    submit = submit.split("public nonisolated func submitImuSample", maxsplit=1)[0]
    locked: str = submit.split("captureState.withLock", maxsplit=1)[1]
    locked = locked.split("guard let accepted", maxsplit=1)[0]
    assert "serializedData" not in locked
    assert submit.index("guard let accepted") < submit.index("sample.serializedData()")
    assert "captureSubmissionBarrier.stopAndWait()" in source


def test_replacement_runtime_applies_full_depth_configuration_before_start() -> None:
    """A reused capture source is reset from each new runtime before it can start."""
    source: str = Path("ios/iPhoneRerun/StreamModel.swift").read_text()
    connect: str = source.split("private func connect(host: String, port: Int) async", maxsplit=1)[1]
    connect = connect.split("private func configureCaptureCallbacks", maxsplit=1)[0]
    snapshot_index: int = connect.index("await runtime.appliedConfigurationSnapshot()")
    reset_index: int = connect.index("await multiCamSource.setDepthEnabled(initialDepthEnabled)")
    start_index: int = connect.index("await runtime.start()")
    assert snapshot_index < reset_index < start_index
