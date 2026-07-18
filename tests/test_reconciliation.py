"""Behavioral tests for authoritative MCAP reconciliation."""

import json
from pathlib import Path
from typing import Any

from mcap.writer import Writer as RawWriter
from mcap_protobuf.writer import Writer

from iphone_rerun.observations import LiveObservationSidecar, ObservedIdentity, write_live_observations
from iphone_rerun.reconciliation import reconcile_recording
from iphone_rerun.v1 import calibration_pb2, common_pb2, pose_pb2, video_pb2


def _video(sequence: int, capture_id: int | None = None) -> video_pb2.VideoSample:
    return video_pb2.VideoSample(
        identity=common_pb2.SampleIdentity(
            node_id="phone", stream_id="video/ultrawide", session_id="session",
            stream_epoch=2, sequence=sequence,
            capture_id=sequence if capture_id is None else capture_id,
            source_timestamp_ns=sequence * 10, clock_domain_id="clock",
        ),
        keyframe=True,
        payload=b"frame",
    )


def test_reconciliation_reports_live_gap_duplicate_and_conflict(tmp_path: Path) -> None:
    """Master identities remain authoritative over disposable live observations."""
    accepted: Path = tmp_path / "accepted" / "recording"
    accepted.mkdir(parents=True)
    with (accepted / "segment-000001.mcap").open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        for offset, sample in enumerate((_video(1), _video(2), _video(2), _video(2, 99), _video(3))):
            writer.write_message("/video", sample, log_time=offset + 1, sequence=sample.identity.sequence)
        writer.finish()
    observations: Path = tmp_path / "observations" / "session.json"
    write_live_observations(
        observations,
        LiveObservationSidecar(
            session_id="session", recording_id="recording",
            identities=[
                ObservedIdentity("phone", "video/ultrawide", 2, 1, 1, 10),
                ObservedIdentity("phone", "video/ultrawide", 2, 3, 3, 30),
            ],
        ),
    )

    report = reconcile_recording(tmp_path, "recording")

    stream = report.streams[0]
    assert stream.kind == "samples"
    assert stream.master == 5
    assert stream.live_observed == 2
    assert stream.missing_live == 2
    assert stream.missing_master == 0
    assert stream.duplicates == 1
    assert stream.conflicts == 1
    assert stream.sequence_range.first == 1
    assert stream.sequence_range.last == 3
    reconciliation_path: Path = tmp_path / "accepted" / "recording" / "reconciliation.json"
    assert reconciliation_path.is_file()
    payload: dict[str, Any] = json.loads(reconciliation_path.read_text())
    assert payload["streams"][0]["kind"] == "samples"


def test_reconciliation_surfaces_stream_with_only_corrupt_payloads(tmp_path: Path) -> None:
    """A stream remains visible when none of its protobuf payloads decode."""
    accepted: Path = tmp_path / "accepted" / "recording"
    accepted.mkdir(parents=True)
    with (accepted / "segment-000001.mcap").open("wb") as output:
        writer = RawWriter(output, compression=None)
        writer.start(profile="protobuf")
        schema_id: int = writer.register_schema(
            video_pb2.VideoSample.DESCRIPTOR.full_name, "protobuf", b"",
        )
        channel_id: int = writer.register_channel("video/wide", "protobuf", schema_id)
        writer.add_message(channel_id, log_time=1, data=b"\x80", publish_time=1)
        writer.finish()

    report = reconcile_recording(tmp_path, "recording")

    stream = report.streams[0]
    assert stream.kind == "corrupt"
    assert stream.node_id == ""
    assert stream.stream_id == "video/wide"
    assert stream.epoch == 0
    assert stream.master == 0
    assert stream.corrupt == 1
    assert stream.time_range.first == stream.time_range.last == 0
    assert stream.sequence_range.first == stream.sequence_range.last == 0


def test_reconciliation_preserves_calibration_report_identity(tmp_path: Path) -> None:
    """Calibration reconciliation retains its node and epoch envelope."""
    accepted: Path = tmp_path / "accepted" / "recording"
    accepted.mkdir(parents=True)
    with (accepted / "segment-000001.mcap").open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        writer.write_message("calibration/wide", calibration_pb2.CalibrationReport(
            node_id="phone", session_id="session", stream_epoch=7,
            cameras=[calibration_pb2.CameraCalibration(
                stream_id="video/wide",
                intrinsics=pose_pb2.CameraIntrinsics(
                    fx=918.7, fy=918.0, cx=640.0, cy=360.0, width=1280, height=720,
                ),
                calibration_id=3,
            )],
        ), log_time=1)
        writer.finish()

    report = reconcile_recording(tmp_path, "recording")

    stream = report.streams[0]
    assert stream.kind == "calibration"
    assert stream.stream_id == "calibration/wide"
    assert stream.node_id == "phone"
    assert stream.epoch == 7
    assert stream.master == 1
    assert stream.live_observed == 0
    assert stream.missing_live == 0
    assert stream.sequence_range.first == stream.sequence_range.last == 3


def test_reconciliation_reports_live_samples_missing_from_master(tmp_path: Path) -> None:
    """Keyframe-gated live samples absent from MCAP become missing-master debt."""
    (tmp_path / "accepted" / "recording").mkdir(parents=True)
    observations: Path = tmp_path / "observations" / "session.json"
    write_live_observations(
        observations,
        LiveObservationSidecar(
            session_id="session", recording_id="recording",
            identities=[ObservedIdentity("phone", "video/ultrawide", 2, 4, 4, 40)],
        ),
    )

    report = reconcile_recording(tmp_path, "recording")

    stream = report.streams[0]
    assert stream.kind == "samples"
    assert stream.master == 0
    assert stream.live_observed == 1
    assert stream.missing_master == 1
