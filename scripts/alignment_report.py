"""Pretty-print one persisted iPhone alignment artifact."""

from dataclasses import dataclass
from pathlib import Path

import tyro

from iphone_rerun.alignment import load_alignment
from iphone_rerun.alignment_report import format_alignment_report


@dataclass(frozen=True, slots=True)
class ReportConfig:
    """Alignment report command-line arguments."""

    path: Path
    """Path to a capture's alignment.json artifact."""


def main(config: ReportConfig) -> None:
    """Load and print one artifact."""
    print(format_alignment_report(load_alignment(config.path)))


if __name__ == "__main__":
    main(tyro.cli(ReportConfig))
