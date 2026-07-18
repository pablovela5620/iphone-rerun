"""CLI for deriving a fresh RRD from authoritative accepted MCAP segments."""

from dataclasses import dataclass
from pathlib import Path

import tyro

from iphone_rerun.replay import replay_recording


@dataclass(frozen=True, slots=True)
class ReplayArguments:
    """Authoritative recording replay arguments."""

    recording_id: str
    """Node-owned recording identifier below the accepted root."""
    output: Path
    """Fresh derived RRD destination."""
    root: Path = Path("coordinator-recordings")
    """Coordinator transfer storage root."""


def main() -> None:
    """Replay one recording and print the authoritative message count."""
    arguments: ReplayArguments = tyro.cli(ReplayArguments)
    count: int = replay_recording(
        arguments.root,
        arguments.recording_id,
        arguments.output,
    )
    print(f"replayed {count} authoritative messages to {arguments.output}")


if __name__ == "__main__":
    main()
