"""NTP-style affine mapping from phone source clocks to coordinator monotonic time."""

from dataclasses import dataclass, field
from typing import Final

from iphone_rerun.clock_map import ClockSync, TIME_SYNC_ASSUMED_DRIFT_PPM

TIME_SYNC_MAX_SAMPLE_AGE: Final[int] = 150_000_000_000
TIME_SYNC_STEP_NS: Final[int] = 5_000_000
TIME_SYNC_WINDOW_SIZE: Final[int] = 64


@dataclass(frozen=True, slots=True)
class _Sample:
    midpoint_ns: int
    offset_ns: int
    rtt_ns: int
    refresh_id: int


@dataclass(slots=True)
class TimeSyncEngine:
    """Bounded minimum-RTT clock estimator with step reset and drift regression."""

    window_size: int = TIME_SYNC_WINDOW_SIZE
    _samples: list[_Sample] = field(default_factory=list)
    _step_candidate: _Sample | None = None
    _step_ref_ns: int = 0

    def __post_init__(self) -> None:
        if self.window_size <= 0:
            raise ValueError("window_size must be positive")

    def observe(
        self,
        coordinator_send_ns: int,
        node_receive_ns: int,
        node_send_ns: int,
        coordinator_receive_ns: int,
        *,
        refresh_id: int,
    ) -> ClockSync:
        elapsed: int = coordinator_receive_ns - coordinator_send_ns
        proc: int = node_send_ns - node_receive_ns
        rtt: int = elapsed - proc
        if elapsed < 0 or proc < 0 or rtt < 0:
            raise ValueError("time-sync timestamps imply a negative duration")
        # Negate standard NTP theta so coordinator = node + offset_ns.
        offset: int = -((node_receive_ns - coordinator_send_ns + node_send_ns - coordinator_receive_ns) // 2)
        sample: _Sample = _Sample((coordinator_send_ns + coordinator_receive_ns) // 2, offset, rtt, refresh_id)
        if self._step_candidate is not None:
            if (
                abs(sample.offset_ns - self._step_ref_ns) > TIME_SYNC_STEP_NS
                and abs(sample.offset_ns - self._step_candidate.offset_ns) <= TIME_SYNC_STEP_NS
            ):
                self._samples = [self._step_candidate, sample]
                self._step_candidate = None
                return self.estimate(coordinator_now_ns=sample.midpoint_ns)
            self._step_candidate = None
        if self._samples:
            pub: ClockSync = self.estimate(coordinator_now_ns=sample.midpoint_ns)
            if abs(sample.offset_ns - pub.offset_ns) > TIME_SYNC_STEP_NS:
                self._step_candidate = sample
                self._step_ref_ns = pub.offset_ns
        self._samples.append(sample)
        if len(self._samples) > self.window_size:
            del self._samples[: len(self._samples) - self.window_size]
        return self.estimate(coordinator_now_ns=sample.midpoint_ns)

    def estimate(self, coordinator_now_ns: int | None = None) -> ClockSync:
        if not self._samples:
            raise RuntimeError("time synchronization has no samples")
        now: int = self._samples[-1].midpoint_ns if coordinator_now_ns is None else coordinator_now_ns
        fresh: list[_Sample] = [s for s in self._samples if now - s.midpoint_ns <= TIME_SYNC_MAX_SAMPLE_AGE]
        win: _Sample = min(fresh or self._samples, key=lambda s: s.rtt_ns)
        unc: int = win.rtt_ns // 2 + (0 if fresh else round(max(0, now - win.midpoint_ns) * TIME_SYNC_ASSUMED_DRIFT_PPM / 1e6))
        return ClockSync(
            offset_ns=win.offset_ns, uncertainty_ns=unc, drift_ppm=self._drift_ppm(),
            rtt_min_ms=win.rtt_ns / 1e6, samples=len(self._samples), synchronized=True,
            anchor_coordinator_ns=win.midpoint_ns, rtt_ns=win.rtt_ns,
        )

    def _drift_ppm(self) -> float:
        by_ref: dict[int, _Sample] = {}
        for s in self._samples:
            if s.refresh_id not in by_ref or s.rtt_ns < by_ref[s.refresh_id].rtt_ns:
                by_ref[s.refresh_id] = s
        pts: list[_Sample] = sorted(by_ref.values(), key=lambda s: s.midpoint_ns)
        if len(pts) < 2:
            return 0.0
        t0: int = pts[0].midpoint_ns
        ts: list[float] = [float(p.midpoint_ns - t0) for p in pts]
        ys: list[float] = [float(p.offset_ns) for p in pts]
        mt: float = sum(ts) / len(ts)
        my: float = sum(ys) / len(ys)
        denom: float = sum((t - mt) ** 2 for t in ts)
        return 0.0 if denom == 0.0 else sum((t - mt) * (y - my) for t, y in zip(ts, ys, strict=True)) / denom * 1e6
