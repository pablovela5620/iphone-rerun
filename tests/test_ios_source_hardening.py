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
