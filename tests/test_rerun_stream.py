"""Tests for logging ingest samples into a Rerun binary stream."""

from iphone_rerun.protocol import ArkitPose, VideoSample
from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples


def _tiny_samples() -> list[SyntheticSample]:
    """Generate a minimal synthetic H.264 sequence for logger tests."""
    return generate_h264_samples(width=160, height=96, fps=4, duration_seconds=0.5)


def test_video_samples_produce_incremental_rrd_bytes() -> None:
    """The first normalized sample and later samples emit stream chunks."""
    encoded: list[SyntheticSample] = _tiny_samples()
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-test")
    first: SyntheticSample = encoded[0]
    logger.log_sample(
        VideoSample(
            device_id="synthetic-cam",
            pts_ns=first.pts_ns,
            keyframe=first.keyframe,
            payload=first.data,
        )
    )
    first_chunk: bytes = logger.drain()

    second: SyntheticSample = encoded[1]
    logger.log_sample(
        VideoSample(
            device_id="synthetic-cam",
            pts_ns=second.pts_ns,
            keyframe=second.keyframe,
            payload=second.data,
        )
    )
    second_chunk: bytes = logger.drain()

    assert first_chunk
    assert second_chunk
    assert len(first_chunk + second_chunk) > len(first_chunk)


def test_posed_video_sample_produces_rrd_bytes() -> None:
    """An ARKit video sample logs a world-space camera and video stream."""
    encoded: list[SyntheticSample] = _tiny_samples()
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-arkit-test")
    first: SyntheticSample = encoded[0]
    pose: ArkitPose = ArkitPose(
        translation=(1.0, 2.0, 3.0),
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
        intrinsics_fx_fy_cx_cy=(120.0, 121.0, 80.0, 48.0),
        resolution_wh=(160, 96),
    )

    logger.log_sample(
        VideoSample(
            device_id="synthetic-arkit-cam",
            pts_ns=first.pts_ns,
            keyframe=first.keyframe,
            payload=first.data,
            pose=pose,
        )
    )

    assert logger.drain()


def test_posed_and_unposed_samples_can_be_interleaved() -> None:
    """A logger accepts ARKit and plain video samples on one timeline."""
    encoded: list[SyntheticSample] = _tiny_samples()
    logger: VideoLogger = VideoLogger.create(
        application_id="iphone-rerun-interleaved-test"
    )
    pose: ArkitPose = ArkitPose(
        translation=(0.0, 0.0, 0.0),
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
        intrinsics_fx_fy_cx_cy=(120.0, 121.0, 80.0, 48.0),
        resolution_wh=(160, 96),
    )
    first: SyntheticSample = encoded[0]
    second: SyntheticSample = encoded[1]

    logger.log_sample(
        VideoSample(
            device_id="synthetic-cam",
            pts_ns=first.pts_ns,
            keyframe=first.keyframe,
            payload=first.data,
            pose=pose,
        )
    )
    posed_chunk: bytes = logger.drain()
    logger.log_sample(
        VideoSample(
            device_id="synthetic-cam",
            pts_ns=second.pts_ns,
            keyframe=second.keyframe,
            payload=second.data,
        )
    )
    unposed_chunk: bytes = logger.drain()

    assert posed_chunk
    assert unposed_chunk


def test_replay_static_state_serves_late_joiners() -> None:
    """After steady state, replay re-emits world coordinates and Pinhole."""
    encoded: list[SyntheticSample] = _tiny_samples()
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-replay-test")
    pose: ArkitPose = ArkitPose(
        translation=(0.0, 1.0, 0.0),
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
        intrinsics_fx_fy_cx_cy=(120.0, 121.0, 80.0, 48.0),
        resolution_wh=(160, 96),
    )
    first: SyntheticSample = encoded[0]
    logger.log_sample(
        VideoSample(
            device_id="synthetic-arkit-cam",
            pts_ns=first.pts_ns,
            keyframe=first.keyframe,
            payload=first.data,
            pose=pose,
        )
    )
    # A late joiner consumes from here on; drain everything logged so far.
    assert logger.drain()
    assert not logger.drain()

    logger.replay_static_state()
    replayed: bytes = logger.drain()
    assert replayed


def test_replay_static_state_is_noop_without_posed_samples() -> None:
    """Plain-video streams have no calibration to replay."""
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-noop-test")
    logger.drain()
    logger.replay_static_state()
    assert not logger.drain()

def test_begin_recording_starts_a_fresh_capture_session() -> None:
    """A new capture session rotates the recording id and resets state."""
    encoded: list[SyntheticSample] = _tiny_samples()
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-rotate-test")
    pose: ArkitPose = ArkitPose(
        translation=(0.0, 1.0, 0.0),
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
        intrinsics_fx_fy_cx_cy=(120.0, 121.0, 80.0, 48.0),
        resolution_wh=(160, 96),
    )
    first: SyntheticSample = encoded[0]
    logger.log_sample(
        VideoSample(
            device_id="synthetic-arkit-cam",
            pts_ns=first.pts_ns,
            keyframe=first.keyframe,
            payload=first.data,
            pose=pose,
        )
    )
    assert logger.drain()
    previous_recording_id: str | None = logger.recording.get_recording_id()

    logger.begin_recording()

    assert logger.recording.get_recording_id() != previous_recording_id
    # Drain the new recording's header; after that the late-join replay
    # has nothing to emit because the cached calibration is gone.
    assert logger.drain()
    logger.replay_static_state()
    assert not logger.drain()
    # The new recording still accepts samples end-to-end.
    second: SyntheticSample = encoded[1]
    logger.log_sample(
        VideoSample(
            device_id="synthetic-arkit-cam",
            pts_ns=second.pts_ns,
            keyframe=second.keyframe,
            payload=second.data,
            pose=pose,
        )
    )
    assert logger.drain()
