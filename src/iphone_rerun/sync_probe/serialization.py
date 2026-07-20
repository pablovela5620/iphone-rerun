"""Stable synchronization-probe evidence serialization."""

from pathlib import Path

import orjson
import serde
from serde import json as serde_json

from iphone_rerun.sync_probe.analyze import CaptureProbeAnalysis


def analysis_json(analysis: CaptureProbeAnalysis) -> dict[str, object]:
    """Convert a capture analysis into stable PR-evidence JSON."""
    as_dict: dict[str, object] = serde.to_dict(analysis)
    return as_dict


def write_analysis_json(path: Path, analysis: CaptureProbeAnalysis) -> None:
    """Write stable, human-readable sync-probe evidence JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized: str = serde_json.to_json(
        analysis,
        option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS,
    )
    path.write_text(serialized + "\n")
