"""Flash-synchronization probe: luma decoding, monotonic onset alignment, and reporting."""

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from statistics import median
from typing import Final

import av
import numpy as np
import orjson
import serde
from PIL import Image, ImageStat
from serde import json as serde_json

from iphone_rerun.clock_map import ClockSync, MappedTime, NodeClockMapper
from iphone_rerun.sync_probe.capture_load import EncodedVideoSample, load_capture, select_stream

DEFAULT_THRESHOLD_NS: Final[int] = 33_000_000
DEFAULT_TARGET_NS: Final[int] = 10_000_000
_REFINED_RESIDUAL: Final[Fraction] = Fraction(1, 4)


@dataclass(frozen=True, slots=True)
class LumaFrame:
    midpoint_ns: int
    mean_luma: float


@dataclass(frozen=True, slots=True)
class FlashOnset:
    time_ns: int
    frame_midpoint_ns: int
    luma_fraction: float
    uncertainty_ns: int


@serde.serde
@dataclass(frozen=True, slots=True)
class FlashComparison:
    flash_index: int
    onset_ns_by_node: dict[str, int]
    delta_ns: int
    combined_uncertainty_ns: int
    adjusted_delta_ns: int


@dataclass(frozen=True, slots=True)
class _MappedOnset:
    coordinator_ns: int
    uncertainty_ns: int
    onset_uncertainty_ns: int = 0
    luma_fraction: float | None = None


@dataclass(frozen=True, slots=True)
class NodeFlashTrack:
    node_id: str
    onsets: tuple[_MappedOnset, ...]
    clock_history: tuple[ClockSync, ...]

    @property
    def onset_times_ns(self) -> tuple[int, ...]:
        return tuple(o.coordinator_ns for o in self.onsets)


@serde.serde
@dataclass(frozen=True, slots=True)
class ProbeResult:
    flashes: tuple[FlashComparison, ...]
    mean_delta_ns: float
    max_delta_ns: int
    mean_adjusted_delta_ns: float
    max_adjusted_delta_ns: int
    threshold_ns: int
    target_ns: int
    pairing_window_ns: int
    matched_counts_by_node: dict[str, int]
    unmatched_counts_by_node: dict[str, int]
    required_matches: int
    coverage_passed: bool
    failure_reasons: tuple[str, ...]
    passed: bool
    target_met: bool


@serde.serde
@dataclass(frozen=True, slots=True)
class NodeProbeEvidence:
    stream_id: str
    frame_count: int
    onsets_ns: tuple[int, ...]
    onset_uncertainties_ns: tuple[int, ...]
    region: tuple[float, float, float, float] | None


@serde.serde
@dataclass(frozen=True, slots=True)
class CaptureProbeAnalysis:
    recordings: tuple[str, ...]
    timeline: str
    nodes: dict[str, NodeProbeEvidence]
    comparison: ProbeResult


def detect_flash_onsets(frames: Sequence[LumaFrame], *, threshold_fraction: float = 0.5) -> list[FlashOnset]:
    if not 0.0 < threshold_fraction < 1.0:
        raise ValueError("threshold_fraction must be between zero and one")
    if len(frames) < 2:
        return []
    lumas: list[float] = [f.mean_luma for f in frames]
    dark: float = median(lumas)
    span: float = float(np.percentile(lumas, 99.0, method="nearest")) - dark
    if span < 15.0:
        raise ValueError(f"no usable flash contrast: {span:.1f} luma units (minimum 15.0)")
    intervals: list[int] = [r.midpoint_ns - l.midpoint_ns for l, r in zip(frames, frames[1:]) if r.midpoint_ns > l.midpoint_ns]
    if not intervals:
        return []
    period: int = round(median(intervals))
    fracs: list[float] = [min(1.0, max(0.0, (f.mean_luma - dark) / span)) for f in frames]
    onsets: list[FlashOnset] = []
    ready: bool = fracs[0] < threshold_fraction
    for i in range(1, len(frames)):
        if fracs[i] < threshold_fraction:
            ready = True
            continue
        if not ready:
            continue
        ready = False
        f: LumaFrame = frames[i]
        onsets.append(FlashOnset(f.midpoint_ns + round((0.5 - fracs[i]) * period), f.midpoint_ns, fracs[i], period // 2))
    return onsets


def decode_luma_frames(events: Sequence[EncodedVideoSample], *, region: tuple[float, float, float, float] | None = None) -> list[LumaFrame]:
    frames: list[LumaFrame] = []
    dec: av.CodecContext = av.CodecContext.create("h264", "r")

    def consume(decoded: Sequence[av.VideoFrame]) -> None:
        for frame in decoded:
            if frame.pts is None or frame.time_base is None:
                raise ValueError("decoded frame has no timestamp")
            img: Image.Image = frame.to_image().convert("L")
            if region is not None:
                l, t, r, b = region
                if not 0.0 <= l < r <= 1.0 or not 0.0 <= t < b <= 1.0:
                    raise ValueError("region must be normalized left,top,right,bottom within the image")
                img = img.crop((round(l * img.width), round(t * img.height), round(r * img.width), round(b * img.height)))
            frames.append(LumaFrame(round(frame.pts * frame.time_base * 1_000_000_000), float(ImageStat.Stat(img).mean[0])))

    for ev in sorted(events, key=lambda e: e.timestamp_ns):
        pkt: av.Packet = av.Packet(ev.payload)
        pkt.pts = pkt.dts = ev.timestamp_ns
        pkt.time_base = Fraction(1, 1_000_000_000)
        consume(dec.decode(pkt))
    consume(dec.decode(None))
    return sorted(frames, key=lambda f: f.midpoint_ns)


def _align(ref: Sequence[int], cand: Sequence[int], *, max_dist: int) -> tuple[tuple[int, int], ...]:
    empty: tuple[int, int, tuple[tuple[int, int], ...]] = (0, 0, ())
    dp: list[list[tuple[int, int, tuple[tuple[int, int], ...]]]] = [[empty] * (len(cand) + 1) for _ in range(len(ref) + 1)]
    for i in range(1, len(ref) + 1):
        for j in range(1, len(cand) + 1):
            opts: list[tuple[int, int, tuple[tuple[int, int], ...]]] = [dp[i - 1][j], dp[i][j - 1]]
            d: int = abs(ref[i - 1] - cand[j - 1])
            if d <= max_dist:
                p: tuple[int, int, tuple[tuple[int, int], ...]] = dp[i - 1][j - 1]
                opts.append((p[0] + 1, p[1] + d, p[2] + ((i - 1, j - 1),)))
            dp[i][j] = min(opts, key=lambda o: (-o[0], o[1], o[2]))
    return dp[-1][-1][2]


def compare_flash_onsets(
    onsets_by_node: dict[str, Sequence[int]],
    offsets_by_node: dict[str, int],
    *,
    histories_by_node: dict[str, Sequence[ClockSync]] | None = None,
    uncertainties_by_node: dict[str, int] | None = None,
    onset_uncertainties_by_node: dict[str, Sequence[int]] | None = None,
    onset_luma_fractions_by_node: dict[str, Sequence[float | None]] | None = None,
    threshold_ns: int = DEFAULT_THRESHOLD_NS,
    target_ns: int = DEFAULT_TARGET_NS,
) -> ProbeResult:
    nids: list[str] = sorted(onsets_by_node)
    if len(nids) < 2:
        raise ValueError("sync probe requires at least two nodes")
    if missing := [n for n in nids if n not in offsets_by_node]:
        raise ValueError(f"missing sync offsets for: {', '.join(missing)}")
    histories, fb_uncs = histories_by_node or {}, uncertainties_by_node or {}
    onset_uncs, onset_fracs = onset_uncertainties_by_node or {}, onset_luma_fractions_by_node or {}
    tracks: dict[str, NodeFlashTrack] = {}
    for nid in nids:
        raw: Sequence[int] = onsets_by_node[nid]
        uncs: Sequence[int] = onset_uncs.get(nid, [0] * len(raw))
        fracs: Sequence[float | None] = onset_fracs.get(nid, [None] * len(raw))
        if len(uncs) != len(raw):
            raise ValueError(f"onset uncertainty count does not match {nid}")
        if len(fracs) != len(raw):
            raise ValueError(f"onset luma fraction count does not match {nid}")
        hist: tuple[ClockSync, ...] = tuple(histories.get(nid, ()))
        fb: ClockSync = ClockSync(offset_ns=offsets_by_node[nid], uncertainty_ns=fb_uncs.get(nid, 0), synchronized=True)
        mapped: list[_MappedOnset] = []
        for t_ns, u_ns, frac in zip(raw, uncs, fracs, strict=True):
            m: MappedTime = NodeClockMapper.map_history_sample(t_ns, fallback_sync=fb, history=hist)
            mapped.append(_MappedOnset(m.coordinator_ns, m.uncertainty_ns, u_ns, frac))
        tracks[nid] = NodeFlashTrack(nid, tuple(sorted(mapped, key=lambda o: o.coordinator_ns)), hist)

    cadence: list[int] = [r - l for tr in tracks.values() for l, r in zip(tr.onset_times_ns, tr.onset_times_ns[1:]) if r > l]
    window: int = round(median(cadence)) // 2 if cadence else threshold_ns
    ref_id: str = min(nids, key=lambda n: (-len(tracks[n].onsets), n))
    ref_tr: NodeFlashTrack = tracks[ref_id]
    aligned: dict[str, dict[int, int]] = {n: dict(_align(ref_tr.onset_times_ns, tracks[n].onset_times_ns, max_dist=window)) for n in nids if n != ref_id}

    flashes: list[FlashComparison] = []
    for ri, ro in enumerate(ref_tr.onsets):
        sel: dict[str, _MappedOnset] = {ref_id: ro}
        for n in nids:
            if n != ref_id and (idx := aligned[n].get(ri)) is not None:
                sel[n] = tracks[n].onsets[idx]
        if len(sel) != len(nids):
            continue
        by_node: dict[str, int] = {n: o.coordinator_ns for n, o in sel.items()}
        map_unc: int = sum(sorted((o.uncertainty_ns for o in sel.values()), reverse=True)[:2])
        if all(o.luma_fraction is not None for o in sel.values()):
            residual: int = round(max(o.onset_uncertainty_ns for o in sel.values()) * 2 * _REFINED_RESIDUAL)
        else:
            residual = sum(sorted((o.onset_uncertainty_ns for o in sel.values() if o.luma_fraction is None), reverse=True)[:2])
        delta: int = max(by_node.values()) - min(by_node.values())
        flashes.append(FlashComparison(len(flashes) + 1, by_node, delta, map_unc + residual, delta + map_unc + residual))

    deltas: list[int] = [f.delta_ns for f in flashes]
    adj: list[int] = [f.adjusted_delta_ns for f in flashes]
    max_adj: int = max(adj, default=0)
    max_cnt: int = max(len(t.onsets) for t in tracks.values())
    req: int = (4 * max_cnt + 4) // 5
    pair_cnts: dict[str, int] = {n: len(a) for n, a in aligned.items()}
    matched: dict[str, int] = {n: (min(pair_cnts.values(), default=len(ref_tr.onsets)) if n == ref_id else pair_cnts[n]) for n in nids}
    unmatched: dict[str, int] = {n: len(tracks[n].onsets) - matched[n] for n in nids}
    cov_ok: bool = bool(flashes) and all(c >= req for c in matched.values())
    reasons: list[str] = []
    if not cov_ok:
        reasons.append("coverage below 80%: " + "; ".join(f"{n} matched {matched[n]}/{max_cnt}" for n in nids))
    if flashes and max_adj > threshold_ns:
        reasons.append(f"timing plus uncertainty {max_adj / 1e6:.2f} ms exceeds {threshold_ns / 1e6:.2f} ms gate")
    return ProbeResult(
        tuple(flashes), sum(deltas) / len(deltas) if deltas else 0.0, max(deltas, default=0),
        sum(adj) / len(adj) if adj else 0.0, max_adj, threshold_ns, target_ns, window,
        matched, unmatched, req, cov_ok, tuple(reasons), cov_ok and max_adj <= threshold_ns, cov_ok and max_adj <= target_ns,
    )


def analyze_capture(
    paths: Sequence[Path], *, timeline: str = "video", stream_id: str | None = None,
    threshold_fraction: float = 0.5, start_seconds: float = 0.0, duration_seconds: float | None = None,
    regions_by_node: dict[str, tuple[float, float, float, float]] | None = None,
) -> CaptureProbeAnalysis:
    loaded: dict[str, dict[str, list[EncodedVideoSample]]] = load_capture(paths, timeline=timeline)
    if len(loaded) < 2:
        raise ValueError("synchronization comparison requires at least two camera nodes")
    sel: dict[str, str] = {n: select_stream(s, stream_id) for n, s in loaded.items()}
    regs: dict[str, tuple[float, float, float, float]] = regions_by_node or {}
    decoded: dict[str, list[LumaFrame]] = {n: decode_luma_frames(s[sel[n]], region=regs.get(n)) for n, s in loaded.items()}
    if any(not fs for fs in decoded.values()):
        raise ValueError("a camera has no decodable video frames")
    start: int = min(fs[0].midpoint_ns for fs in decoded.values()) + round(start_seconds * 1e9)
    end: int | None = None if duration_seconds is None else start + round(duration_seconds * 1e9)
    nodes: dict[str, NodeProbeEvidence] = {}
    fracs: dict[str, list[float]] = {}
    for n, fs in decoded.items():
        win: list[LumaFrame] = [f for f in fs if f.midpoint_ns >= start and (end is None or f.midpoint_ns <= end)]
        onsets: list[FlashOnset] = detect_flash_onsets(win, threshold_fraction=threshold_fraction)
        if not onsets:
            raise ValueError(f"no flash onsets detected for node {n}")
        nodes[n] = NodeProbeEvidence(sel[n], len(win), tuple(o.time_ns for o in onsets), tuple(o.uncertainty_ns for o in onsets), regs.get(n))
        fracs[n] = [o.luma_fraction for o in onsets]
    comp: ProbeResult = compare_flash_onsets(
        {n: e.onsets_ns for n, e in nodes.items()}, {n: 0 for n in nodes},
        onset_uncertainties_by_node={n: e.onset_uncertainties_ns for n, e in nodes.items()},
        onset_luma_fractions_by_node=fracs,
    )
    return CaptureProbeAnalysis(tuple(str(p) for p in paths), timeline, nodes, comp)


def analysis_json(analysis: CaptureProbeAnalysis) -> dict[str, object]:
    return serde.to_dict(analysis)


def write_analysis_json(path: Path, analysis: CaptureProbeAnalysis) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(serde_json.to_json(analysis, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS) + "\n")
