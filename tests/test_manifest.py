"""Tests for the typed V4 device-manifest mirror."""

from serde.json import from_json, to_json

from iphone_rerun.manifest import (
    ManifestChannel,
    ManifestRange,
    ManifestSegment,
    ManifestTimeRange,
    RecordingManifest,
)


def test_manifest_pyserde_round_trip() -> None:
    """The coordinator mirror preserves the authoritative segment schema."""
    manifest = RecordingManifest(
        manifest_schema_version=4,
        recording_id="recording",
        node_id="phone",
        segments=[ManifestSegment(
            index=1,
            segment_id="segment-1",
            state="sealed",
            byte_size=42,
            sha256="a" * 64,
            time_range=ManifestTimeRange(10, 20),
            channels=[ManifestChannel(
                stream_id="video/ultrawide",
                epoch=2,
                sequence_range=ManifestRange(1, 3),
                count=3,
            )],
        )],
    )

    assert from_json(RecordingManifest, to_json(manifest)) == manifest


def test_manifest_parses_and_round_trips_swift_shape() -> None:
    """The typed mirror consumes the JSON shape emitted by RecorderModels.swift."""
    swift_json = """{
      "manifest_schema_version": 1,
      "recording_id": "recording",
      "node_id": "phone",
      "sessions": [{"session_id": "session", "epochs": [7]}],
      "applied_configuration": "{\\"streams\\":[]}",
      "capabilities": "{}",
      "clock_id": "mach_absolute",
      "time_basis": "recorder_monotonic_ns",
      "segments": [{
        "index": 1,
        "segment_id": "segment-000001",
        "state": "sealed",
        "byte_size": 42,
        "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "time_range": {"start": 10, "end": 20},
        "channels": [{
          "stream_id": "video/ultrawide",
          "epoch": 7,
          "sequence_range": {"first": 1, "last": 2},
          "count": 2
        }],
        "calibration_versions": [],
        "config_versions": ["config-1"]
      }],
      "errors": [{
        "kind": "post_failure_drop",
        "detail": "disk full",
        "gap": {
          "stream_id": "video/ultrawide",
          "epoch": 7,
          "first_sequence": 3,
          "last_sequence": 5,
          "count": 3
        }
      }],
      "complete": false
    }"""

    manifest = from_json(RecordingManifest, swift_json)

    assert manifest.applied_configuration == '{"streams":[]}'
    assert manifest.segments[0].time_range == ManifestTimeRange(10, 20)
    assert manifest.segments[0].config_versions == ["config-1"]
    assert manifest.errors[0].gap is not None
    assert manifest.errors[0].gap.first_sequence == 3
    assert from_json(RecordingManifest, to_json(manifest)) == manifest
