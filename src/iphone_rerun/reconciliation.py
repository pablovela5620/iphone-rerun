"""Reconcile authoritative accepted MCAP with disposable live observations."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeAlias

import serde

from iphone_rerun.atomic_json import write_json_atomic
from iphone_rerun.mcap_events import MasterEvent, accepted_segment_paths, iter_segment_records
from iphone_rerun.observations import ObservedIdentity, read_live_observations
from iphone_rerun.samples import CalibrationEvent

ReconciliationKind: TypeAlias = Literal["samples", "calibration", "corrupt"]
StreamKey: TypeAlias = tuple[str, str, int]


@serde.serde
@dataclass(frozen=True, slots=True)
class ReconciliationRange:
    """Inclusive range in one reconciliation stream."""

    first: int
    """Minimum value."""
    last: int
    """Maximum value."""


@serde.serde
@dataclass(frozen=True, slots=True)
class StreamReconciliation:
    """Strict reconciliation counts for one node/stream/epoch."""

    kind: ReconciliationKind
    """Row semantics for interpreting fields that are inapplicable and zero-filled."""
    node_id: str
    """Stable source node."""
    stream_id: str
    """Logical stream identifier."""
    epoch: int
    """Stream epoch."""
    master: int
    """Supported messages present in authoritative MCAP, including repeats."""
    live_observed: int
    """Distinct strict identities admitted to the live path."""
    missing_live: int
    """Distinct authoritative identities absent from live observations."""
    missing_master: int
    """Distinct live identities absent from authoritative MCAP."""
    duplicates: int
    """Repeated identical authoritative identity tuples."""
    conflicts: int
    """Sequences carrying more than one capture identifier."""
    corrupt: int
    """Payloads attributable to this stream that could not be decoded."""
    time_range: ReconciliationRange
    """Native source-timestamp range."""
    sequence_range: ReconciliationRange
    """Authoritative sequence range."""


@serde.serde
@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """Typed reconciliation report written beside accepted segments."""

    schema_version: int
    """Report schema version."""
    recording_id: str
    """Node-owned recording identifier."""
    streams: list[StreamReconciliation] = field(default_factory=list)
    """Per-node/stream/epoch authoritative comparisons."""


def _sample_row(
    key: StreamKey,
    master_identities: Sequence[ObservedIdentity],
    live_identities: set[ObservedIdentity],
    corrupt: int,
) -> StreamReconciliation:
    """Build one measured sample row from authoritative and live identities."""
    unique_master: set[ObservedIdentity] = set(master_identities)
    sequence_captures: dict[int, set[int]] = defaultdict(set)
    for identity in unique_master:
        sequence_captures[identity.sequence].add(identity.capture_id)
    ranged_identities: list[ObservedIdentity] = (
        list(master_identities) if master_identities else list(live_identities)
    )
    sequences: list[int] = [identity.sequence for identity in ranged_identities]
    timestamps: list[int] = [
        identity.source_timestamp_ns for identity in ranged_identities
    ]
    return StreamReconciliation(
        kind="samples",
        node_id=key[0],
        stream_id=key[1],
        epoch=key[2],
        master=len(master_identities),
        live_observed=len(live_identities),
        missing_live=len(unique_master - live_identities),
        missing_master=len(live_identities - unique_master),
        duplicates=len(master_identities) - len(unique_master),
        conflicts=sum(
            max(0, len(captures) - 1)
            for captures in sequence_captures.values()
        ),
        corrupt=corrupt,
        time_range=ReconciliationRange(min(timestamps), max(timestamps)),
        sequence_range=ReconciliationRange(min(sequences), max(sequences)),
    )


def _calibration_row(
    key: StreamKey,
    calibrations: Sequence[CalibrationEvent],
    corrupt: int,
) -> StreamReconciliation:
    """Build one calibration row with explicit inapplicable sample measures."""
    calibration_ids: list[int] = [
        calibration.calibration_id for calibration in calibrations
    ]
    unique_calibrations: set[CalibrationEvent] = set(calibrations)
    ids_to_values: dict[int, set[CalibrationEvent]] = defaultdict(set)
    for calibration in unique_calibrations:
        ids_to_values[calibration.calibration_id].add(calibration)
    return StreamReconciliation(
        kind="calibration",
        node_id=key[0],
        stream_id=key[1],
        epoch=key[2],
        master=len(calibrations),
        live_observed=0,
        missing_live=0,
        missing_master=0,
        duplicates=len(calibrations) - len(unique_calibrations),
        conflicts=sum(
            max(0, len(values) - 1) for values in ids_to_values.values()
        ),
        corrupt=corrupt,
        time_range=ReconciliationRange(0, 0),
        sequence_range=ReconciliationRange(
            min(calibration_ids), max(calibration_ids)
        ),
    )


def _corrupt_row(stream_id: str, corrupt: int) -> StreamReconciliation:
    """Build one corrupt-only row whose identity and measures are unavailable."""
    return StreamReconciliation(
        kind="corrupt",
        node_id="",
        stream_id=stream_id,
        epoch=0,
        master=0,
        live_observed=0,
        missing_live=0,
        missing_master=0,
        duplicates=0,
        conflicts=0,
        corrupt=corrupt,
        time_range=ReconciliationRange(0, 0),
        sequence_range=ReconciliationRange(0, 0),
    )


def reconcile_recording(root: Path, recording_id: str) -> ReconciliationReport:
    """Reconcile accepted segments against all matching live sidecars."""
    master_by_stream: dict[StreamKey, list[ObservedIdentity]] = defaultdict(list)
    calibration_by_stream: dict[StreamKey, list[CalibrationEvent]] = defaultdict(list)
    corrupt_by_stream_id: dict[str, int] = defaultdict(int)
    for segment in accepted_segment_paths(root, recording_id):
        for record in iter_segment_records(segment):
            if record.event is None:
                if record.corrupt_stream_id is not None:
                    corrupt_by_stream_id[record.corrupt_stream_id] += 1
                continue
            event: MasterEvent = record.event
            if isinstance(event, CalibrationEvent):
                calibration_by_stream[
                    (event.node_id, record.master_stream_id, event.stream_epoch)
                ].append(event)
                continue
            master_by_stream[(event.node_id, event.stream_id, event.stream_epoch)].append(
                ObservedIdentity(
                    event.node_id, event.stream_id, event.stream_epoch,
                    event.sequence, event.capture_id, event.source_timestamp_ns,
                )
            )
    live_by_stream: dict[StreamKey, set[ObservedIdentity]] = defaultdict(set)
    for sidecar_path in sorted((root / "observations").glob("*.json")):
        sidecar = read_live_observations(sidecar_path)
        if sidecar is None or sidecar.recording_id not in ("", recording_id):
            continue
        for identity in sidecar.identities:
            live_by_stream[(identity.node_id, identity.stream_id, identity.epoch)].add(identity)
    reports: list[StreamReconciliation] = []
    for key, identities in sorted(master_by_stream.items()):
        live: set[ObservedIdentity] = live_by_stream.get(key, set())
        reports.append(
            _sample_row(
                key,
                identities,
                live,
                corrupt_by_stream_id.pop(key[1], 0),
            )
        )
    for key, live in sorted(live_by_stream.items()):
        if key in master_by_stream or not live:
            continue
        reports.append(
            _sample_row(
                key,
                [],
                live,
                corrupt_by_stream_id.pop(key[1], 0),
            )
        )
    for key, calibrations in sorted(calibration_by_stream.items()):
        reports.append(
            _calibration_row(
                key,
                calibrations,
                corrupt_by_stream_id.pop(key[1], 0),
            )
        )
    for stream_id, corrupt in sorted(corrupt_by_stream_id.items()):
        reports.append(_corrupt_row(stream_id, corrupt))
    report: ReconciliationReport = ReconciliationReport(
        schema_version=2, recording_id=recording_id, streams=reports,
    )
    write_json_atomic(root / "accepted" / recording_id / "reconciliation.json", report)
    return report
