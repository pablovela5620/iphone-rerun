"""Pure NTP-style mapping from phone source clocks to coordinator time.

The protocol timestamps ``t0``/``t3`` in the coordinator's monotonic clock and
``t1``/``t2`` in the phone's NodeClock, which is also the source-timestamp
domain carried by sensor samples. The usual NTP theta calculation describes
``node - coordinator``. Viewer logging instead consumes an additive mapping,
so this module publishes its negation: ``coordinator = node + offset_ns``.
That is the exact contract consumed by :class:`iphone_rerun.clock_map.ClockRegistry`.
Before the first estimate, the viewer retains its existing arrival-anchored
fallback; afterward both clocks are monotonic domains and no Unix-epoch
conversion participates in sample placement.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class TimeSyncEstimate:
    """Latest bounded-window clock mapping for one node."""

    offset_ns: int
    """Nanoseconds added to node source time to obtain coordinator time."""
    uncertainty_ns: int
    """Half the winning round-trip time in nanoseconds."""
    drift_ppm: float
    """Least-squares additive-offset slope in parts per million."""
    rtt_min_ms: float
    """Winning minimum round-trip time in milliseconds."""
    rtt_ns: int
    """Winning minimum round-trip time in nanoseconds."""
    samples: int
    """Number of probe samples retained in the sliding window."""
    synchronized: bool
    """Whether at least one valid probe has established a mapping."""


@dataclass(frozen=True, slots=True)
class _TimeSyncSample:
    """One validated four-timestamp exchange."""

    coordinator_midpoint_ns: int
    """Midpoint of coordinator send and receive timestamps."""
    offset_ns: int
    """Additive node-to-coordinator offset estimated by this probe."""
    rtt_ns: int
    """Network round-trip duration with node processing removed."""
    refresh_id: int
    """Burst or periodic refresh point containing this probe."""


@dataclass(slots=True)
class TimeSyncEngine:
    """Retain a bounded sample window and derive one clock estimate."""

    window_size: int = 64
    """Maximum number of four-timestamp samples retained."""
    _samples: list[_TimeSyncSample] = field(default_factory=list)
    """Oldest-to-newest valid samples in the current window."""

    def __post_init__(self) -> None:
        """Validate the configured window bound."""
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
    ) -> TimeSyncEstimate:
        """Add one pong exchange and return the updated clock mapping.

        Args:
            coordinator_send_ns: Coordinator monotonic timestamp at ping send.
            node_receive_ns: NodeClock timestamp when the ping arrived.
            node_send_ns: NodeClock timestamp immediately before pong send.
            coordinator_receive_ns: Coordinator monotonic timestamp at pong receive.
            refresh_id: Shared identifier for probes in one burst or refresh.

        Returns:
            Updated minimum-RTT estimate over the bounded window.

        Raises:
            ValueError: If timestamps imply negative processing or network time.
        """
        coordinator_elapsed_ns: int = coordinator_receive_ns - coordinator_send_ns
        node_processing_ns: int = node_send_ns - node_receive_ns
        rtt_ns: int = coordinator_elapsed_ns - node_processing_ns
        if coordinator_elapsed_ns < 0 or node_processing_ns < 0 or rtt_ns < 0:
            raise ValueError("time-sync timestamps imply a negative duration")
        ntp_theta_twice_ns: int = (
            node_receive_ns
            - coordinator_send_ns
            + node_send_ns
            - coordinator_receive_ns
        )
        offset_ns: int = -(ntp_theta_twice_ns // 2)
        sample: _TimeSyncSample = _TimeSyncSample(
            coordinator_midpoint_ns=(coordinator_send_ns + coordinator_receive_ns) // 2,
            offset_ns=offset_ns,
            rtt_ns=rtt_ns,
            refresh_id=refresh_id,
        )
        self._samples.append(sample)
        if len(self._samples) > self.window_size:
            del self._samples[: len(self._samples) - self.window_size]
        return self.estimate()

    def estimate(self) -> TimeSyncEstimate:
        """Return the current estimate.

        Raises:
            RuntimeError: If no valid probe has been observed.
        """
        if not self._samples:
            raise RuntimeError("time synchronization has no samples")
        winning: _TimeSyncSample = min(self._samples, key=lambda sample: sample.rtt_ns)
        return TimeSyncEstimate(
            offset_ns=winning.offset_ns,
            uncertainty_ns=winning.rtt_ns // 2,
            drift_ppm=self._drift_ppm(),
            rtt_min_ms=winning.rtt_ns / 1_000_000.0,
            rtt_ns=winning.rtt_ns,
            samples=len(self._samples),
            synchronized=True,
        )

    def _drift_ppm(self) -> float:
        """Return offset slope across minimum-RTT refresh representatives."""
        by_refresh: dict[int, _TimeSyncSample] = {}
        for sample in self._samples:
            current: _TimeSyncSample | None = by_refresh.get(sample.refresh_id)
            if current is None or sample.rtt_ns < current.rtt_ns:
                by_refresh[sample.refresh_id] = sample
        points: list[_TimeSyncSample] = sorted(
            by_refresh.values(), key=lambda sample: sample.coordinator_midpoint_ns
        )
        if len(points) < 2:
            return 0.0
        origin_ns: int = points[0].coordinator_midpoint_ns
        times_ns: list[float] = [
            float(point.coordinator_midpoint_ns - origin_ns) for point in points
        ]
        offsets_ns: list[float] = [float(point.offset_ns) for point in points]
        mean_time_ns: float = sum(times_ns) / len(times_ns)
        mean_offset_ns: float = sum(offsets_ns) / len(offsets_ns)
        denominator: float = sum(
            (timestamp_ns - mean_time_ns) ** 2 for timestamp_ns in times_ns
        )
        if denominator == 0.0:
            return 0.0
        numerator: float = sum(
            (timestamp_ns - mean_time_ns) * (offset_ns - mean_offset_ns)
            for timestamp_ns, offset_ns in zip(times_ns, offsets_ns, strict=True)
        )
        return numerator / denominator * 1_000_000.0
