"""Sync-report selection and accepted-MCAP video fan-out."""

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from serde.json import from_json

from iphone_rerun.mcap_events import iter_segment_events, sorted_segment_paths
from iphone_rerun.samples import VideoSampleEvent
from iphone_rerun.streams import VIDEO_ULTRAWIDE, VIDEO_WIDE
from iphone_rerun.sync_report import SyncReport
from iphone_rerun.v1 import video_pb2


VIDEO_SCHEMA: Final[frozenset[str]] = frozenset((video_pb2.VideoSample.DESCRIPTOR.full_name,))


@dataclass(frozen=True, slots=True)
class CaptureLoad:
    """One selected sync report and its accepted video events."""

    report: SyncReport
    """Typed synchronization report duplicated beside each recording."""
    events_by_node_stream: dict[str, dict[str, list[VideoSampleEvent]]]
    """Accepted video events keyed by node and logical stream."""


def load_capture(
    accepted_root: Path,
    *,
    capture_id: str | None,
) -> CaptureLoad:
    """Select a report and fan its accepted MCAP video events out by node."""
    report: SyncReport
    recording_directories: list[Path]
    report, recording_directories = _load_capture_sync_report(
        accepted_root,
        capture_id=capture_id,
    )
    events_by_node_stream: dict[str, dict[str, list[VideoSampleEvent]]] = defaultdict(
        lambda: defaultdict(list)
    )
    recording_directory: Path
    for recording_directory in recording_directories:
        segment_path: Path
        for segment_path in sorted_segment_paths(recording_directory):
            event: object
            for event in iter_segment_events(segment_path, only=VIDEO_SCHEMA):
                if isinstance(event, VideoSampleEvent) and event.node_id in report.nodes:
                    events_by_node_stream[event.node_id][event.stream_id].append(event)
    return CaptureLoad(report=report, events_by_node_stream=events_by_node_stream)


def _load_capture_sync_report(
    accepted_root: Path,
    *,
    capture_id: str | None,
) -> tuple[SyncReport, list[Path]]:
    """Select one duplicated per-recording sync report from accepted data."""
    candidates: list[tuple[Path, SyncReport]] = []
    sync_report_path: Path
    for sync_report_path in sorted(accepted_root.glob("*/sync_report.json")):
        report: SyncReport = from_json(SyncReport, sync_report_path.read_text())
        if capture_id is None or report.capture_id == capture_id:
            candidates.append((sync_report_path, report))
    if not candidates:
        selection: str = "" if capture_id is None else f" for capture {capture_id}"
        raise ValueError(f"no sync reports found{selection} below {accepted_root}")
    capture_ids: set[str] = {report.capture_id for _path, report in candidates}
    if capture_id is None and len(capture_ids) != 1:
        raise ValueError("accepted tree contains several captures; pass --capture-id")
    selected_capture_id: str = capture_id or next(iter(capture_ids))
    selected: list[tuple[Path, SyncReport]] = [
        (path, report)
        for path, report in candidates
        if report.capture_id == selected_capture_id
    ]
    reference_report: SyncReport = selected[0][1]
    for path, report in selected[1:]:
        if report.session_id != reference_report.session_id or report.nodes != reference_report.nodes:
            raise ValueError(f"inconsistent duplicated sync report: {path}")
    return reference_report, [path.parent for path, _report in selected]


def select_stream(
    streams: dict[str, list[VideoSampleEvent]],
    requested_stream_id: str | None,
) -> str:
    """Choose the primary wide stream unless the operator overrides it."""
    if requested_stream_id is not None:
        if requested_stream_id not in streams:
            raise ValueError(f"requested stream {requested_stream_id!r} is unavailable")
        return requested_stream_id
    for preferred_stream_id in (VIDEO_WIDE, VIDEO_ULTRAWIDE):
        if preferred_stream_id in streams:
            return preferred_stream_id
    if not streams:
        raise ValueError("node has no accepted video stream")
    return min(streams, key=lambda candidate: (-len(streams[candidate]), candidate))
