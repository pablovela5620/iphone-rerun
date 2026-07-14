"""Lifecycle contract checks for iOS capture sources outside SwiftPM."""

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
    capture: str = Path("ios/iPhoneRerun/CaptureEncoder.swift").read_text()
    arkit: str = Path("ios/iPhoneRerun/ARKitSource.swift").read_text()

    assert "let codecConfigIDs = CodecConfigIDAllocator()" in model
    assert "CaptureEncoder(codecConfigIDs: codecConfigIDs)" in model
    assert "ARKitSource(codecConfigIDs: codecConfigIDs)" in model
    assert "codecConfigIDs.allocate()" in capture
    assert "codecConfigIDs.allocate()" in arkit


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
