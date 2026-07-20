"""Public flash-synchronization probe analysis surface."""

from iphone_rerun.sync_probe.alignment import (
    DEFAULT_TARGET_NS,
    DEFAULT_THRESHOLD_NS,
    FlashComparison,
    NodeFlashTrack,
    ProbeResult,
    compare_flash_onsets,
)
from iphone_rerun.sync_probe.analyze import (
    CaptureProbeAnalysis,
    NodeProbeEvidence,
    analyze_capture,
)
from iphone_rerun.sync_probe.luma import (
    FlashOnset,
    LumaFrame,
    decode_luma_frames,
    detect_flash_onsets,
)
from iphone_rerun.sync_probe.serialization import analysis_json, write_analysis_json

__all__: list[str] = [
    "DEFAULT_TARGET_NS",
    "DEFAULT_THRESHOLD_NS",
    "CaptureProbeAnalysis",
    "FlashComparison",
    "FlashOnset",
    "LumaFrame",
    "NodeFlashTrack",
    "NodeProbeEvidence",
    "ProbeResult",
    "analysis_json",
    "analyze_capture",
    "compare_flash_onsets",
    "decode_luma_frames",
    "detect_flash_onsets",
    "write_analysis_json",
]
