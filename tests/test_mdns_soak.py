"""Opt-in regression soak for production OS-daemon mDNS longevity."""

import os
import socket
import subprocess
import sys
import time

import pytest

from iphone_rerun.discovery import SERVICE_NAME, SERVICE_TYPE, ServiceAdvertiser

pytestmark = [
    pytest.mark.mdns_soak,
    pytest.mark.skipif(
        os.environ.get("IPHONE_RERUN_MDNS_SOAK") != "1",
        reason="set IPHONE_RERUN_MDNS_SOAK=1 to run the 150-second real mDNS soak",
    ),
]


def resolves_service() -> bool:
    """Ask the platform daemon whether the registered service resolves."""
    if sys.platform == "darwin":
        command: list[str] = ["dns-sd", "-L", SERVICE_NAME, SERVICE_TYPE, "local"]
    elif sys.platform.startswith("linux"):
        command = ["avahi-browse", "-rt", SERVICE_TYPE]
    else:
        pytest.skip(f"unsupported mDNS soak platform {sys.platform}")
    try:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        # `dns-sd -L` browses until killed, so the timeout is the normal
        # macOS path. TimeoutExpired captures raw bytes regardless of text=.
        stdout: str = _as_text(error.stdout)
        stderr: str = _as_text(error.stderr)
        return SERVICE_NAME in stdout + stderr
    return result.returncode == 0 and SERVICE_NAME in result.stdout + result.stderr


def _as_text(captured: bytes | str | None) -> str:
    """Normalize captured subprocess output to text.

    Args:
        captured: Raw captured stream, if any.

    Returns:
        Decoded text, empty when nothing was captured.
    """
    if captured is None:
        return ""
    if isinstance(captured, bytes):
        return captured.decode("utf-8", errors="replace")
    return captured


def test_advertisement_still_resolves_after_ttl_failure_window() -> None:
    listener: socket.socket = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port: int = listener.getsockname()[1]
    advertiser: ServiceAdvertiser = ServiceAdvertiser(port=port)
    advertiser.register()
    try:
        deadline: float = time.monotonic() + 150.0
        successes: list[bool] = []
        while time.monotonic() < deadline:
            successes.append(resolves_service())
            time.sleep(min(15.0, max(0.0, deadline - time.monotonic())))
        successes.append(resolves_service())
        assert successes[-1]
        assert any(successes)
    finally:
        advertiser.unregister()
        listener.close()
