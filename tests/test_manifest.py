"""Tests for the typed V4 device-manifest mirror."""

from serde.json import from_json, to_json

from iphone_rerun.manifest import (
    ManifestChannel,
    ManifestRange,
    ManifestSegment,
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
            time_range=ManifestRange(10, 20),
            channels=[ManifestChannel(
                stream_id="video/ultrawide",
                epoch=2,
                sequence_range=ManifestRange(1, 3),
                count=3,
            )],
        )],
    )

    assert from_json(RecordingManifest, to_json(manifest)) == manifest
