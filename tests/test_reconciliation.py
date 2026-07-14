"""Behavioral tests for authoritative MCAP reconciliation."""

from pathlib import Path

from mcap_protobuf.writer import Writer

from iphone_rerun.observations import LiveObservationSidecar, ObservedIdentity, write_live_observations
from iphone_rerun.reconciliation import reconcile_recording
from iphone_rerun.v1 import common_pb2, video_pb2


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
    assert stream.master == 5
    assert stream.live_observed == 2
    assert stream.missing_live == 2
    assert stream.duplicates == 1
    assert stream.conflicts == 1
    assert stream.sequence_range.first == 1
    assert stream.sequence_range.last == 3
    assert (tmp_path / "accepted" / "recording" / "reconciliation.json").is_file()
