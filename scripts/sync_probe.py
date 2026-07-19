"""Serve or analyze the hybrid clock-and-flash synchronization probe.

Usage:
    pixi run sync-probe serve --port 8765
    pixi run sync-probe analyze --accepted coordinator-recordings/accepted
    pixi run sync-probe analyze --accepted coordinator-recordings/accepted --json sync-probe.json

Open the URL printed by ``serve`` in kiosk/fullscreen mode on the TV. Record
the page with at least two nodes, stop the capture, wait for accepted MCAP
segments and ``sync_report.json`` sidecars, then run ``analyze`` on that
capture store's ``accepted`` directory. The command exits nonzero when the
coverage falls below 80 percent or the worst observed delta plus mapping and
exposure-timing uncertainty exceeds 33 ms. It reports the 10 ms target with
the same uncertainty arithmetic.
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import gethostname
from typing import Annotated, TypeAlias

import tyro

from iphone_rerun.sync_probe import (
    CaptureProbeAnalysis,
    analyze_capture,
    write_analysis_json,
)

PAGE_PATH: Path = Path(__file__).with_name("sync_probe_page.html")


@dataclass(frozen=True, slots=True)
class Serve:
    """Serve the self-contained probe page for a kiosk display."""

    port: int = 8765
    """Local HTTP port."""
    host: str = "0.0.0.0"
    """Bind address; the printed URL uses the machine hostname for wildcards."""


@dataclass(frozen=True, slots=True)
class Analyze:
    """Analyze accepted per-node MCAP recordings for flash alignment."""

    accepted: Path
    """Capture store's accepted directory containing recording subdirectories."""
    capture_id: str | None = None
    """Capture id to select if accepted contains reports from several captures."""
    stream_id: str | None = None
    """Video stream override; defaults to wide, then ultrawide."""
    threshold_fraction: float = 0.5
    """Normalized dark-to-bright luma crossing threshold."""
    start_seconds: float = 0.0
    """Seconds after the first coordinator-mapped frame to begin analysis."""
    duration_seconds: float | None = None
    """Optional probe-window duration in seconds."""
    json: Path | None = None
    """Optional JSON evidence output path."""


Command: TypeAlias = (
    Annotated[Serve, tyro.conf.subcommand("serve")]
    | Annotated[Analyze, tyro.conf.subcommand("analyze")]
)


def serve(arguments: Serve) -> None:
    """Serve the vendored probe page until interrupted."""
    handler: Callable[..., SimpleHTTPRequestHandler] = partial(
        SimpleHTTPRequestHandler,
        directory=str(PAGE_PATH.parent),
    )
    server: ThreadingHTTPServer = ThreadingHTTPServer(
        (arguments.host, arguments.port),
        handler,
    )
    display_host: str = arguments.host
    if display_host in {"0.0.0.0", "::"}:
        display_host = gethostname() or "localhost"
    actual_port: int = int(server.server_address[1])
    print(
        f"Open http://{display_host}:{actual_port}/{PAGE_PATH.name} in kiosk mode",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def analyze(arguments: Analyze) -> bool:
    """Analyze one accepted capture and print gate evidence."""
    result: CaptureProbeAnalysis = analyze_capture(
        arguments.accepted,
        capture_id=arguments.capture_id,
        stream_id=arguments.stream_id,
        threshold_fraction=arguments.threshold_fraction,
        start_seconds=arguments.start_seconds,
        duration_seconds=arguments.duration_seconds,
    )
    if arguments.json is not None:
        write_analysis_json(arguments.json, result)
    flash_delta_ms: float
    for flash in result.comparison.flashes:
        flash_delta_ms = flash.delta_ns / 1_000_000.0
        uncertainty_ms: float = flash.combined_uncertainty_ns / 1_000_000.0
        adjusted_delta_ms: float = flash.adjusted_delta_ns / 1_000_000.0
        print(
            f"flash {flash.flash_index}: observed {flash_delta_ms:.2f} ms + "
            f"uncertainty {uncertainty_ms:.2f} ms = {adjusted_delta_ms:.2f} ms"
        )
    verdict: str = "PASS" if result.comparison.passed else "FAIL"
    target: str = "met" if result.comparison.target_met else "missed"
    print(
        f"{verdict}: observed mean {result.comparison.mean_delta_ns / 1_000_000.0:.2f} ms, "
        f"observed max {result.comparison.max_delta_ns / 1_000_000.0:.2f} ms, "
        f"uncertainty-adjusted max "
        f"{result.comparison.max_adjusted_delta_ns / 1_000_000.0:.2f} ms "
        f"(gate {result.comparison.threshold_ns / 1_000_000.0:.2f} ms; "
        f"target {result.comparison.target_ns / 1_000_000.0:.2f} ms {target}; "
        f"coverage {'met' if result.comparison.coverage_passed else 'missed'})",
        flush=True,
    )
    reason: str
    for reason in result.comparison.failure_reasons:
        print(f"reason: {reason}", flush=True)
    if arguments.json is not None:
        print(f"JSON evidence: {arguments.json}", flush=True)
    return result.comparison.passed


def main() -> None:
    """Dispatch the selected sync-probe mode."""
    command: Command = tyro.cli(Command)
    if isinstance(command, Serve):
        serve(command)
        return
    try:
        passed: bool = analyze(command)
    except (OSError, ValueError) as error:
        print(f"sync-probe: {error}", flush=True)
        raise SystemExit(2) from None
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
