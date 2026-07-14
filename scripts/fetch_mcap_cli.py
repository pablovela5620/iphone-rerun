"""Fetch the official mcap CLI binary for this platform.

Downloads the pinned release into ``.tools/mcap`` (gitignored) and prints
the executable path. Used by recovery/validation tasks and tests; tests
skip gracefully when the binary is absent and the network is unavailable.
"""

import platform
import stat
import sys
import urllib.request
from pathlib import Path

MCAP_CLI_TAG: str = "releases/mcap-cli/v0.2.0"

ASSETS: dict[tuple[str, str], str] = {
    ("Darwin", "arm64"): "mcap-macos-arm64",
    ("Darwin", "x86_64"): "mcap-macos-amd64",
    ("Linux", "x86_64"): "mcap-linux-amd64",
    ("Linux", "aarch64"): "mcap-linux-arm64",
}

TOOLS_DIR: Path = Path(__file__).resolve().parent.parent / ".tools"


def binary_path() -> Path:
    """Return the expected local mcap CLI path."""
    return TOOLS_DIR / "mcap"


def fetch() -> Path:
    """Download the pinned mcap CLI if missing.

    Returns:
        Path to the executable binary.

    Raises:
        RuntimeError: If the platform is unsupported.
    """
    target: Path = binary_path()
    if target.exists():
        return target
    key: tuple[str, str] = (platform.system(), platform.machine())
    asset: str | None = ASSETS.get(key)
    if asset is None:
        raise RuntimeError(f"unsupported platform for mcap CLI: {key}")
    url: str = (
        "https://github.com/foxglove/mcap/releases/download/"
        f"{MCAP_CLI_TAG.replace('/', '%2F')}/{asset}"
    )
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    print(f"downloading {url}")
    urllib.request.urlretrieve(url, target)
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


def main() -> None:
    """Fetch and print the CLI path."""
    try:
        print(fetch())
    except (RuntimeError, OSError) as error:
        print(f"fetch_mcap_cli: {error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
