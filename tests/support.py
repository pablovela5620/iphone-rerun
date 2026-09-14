"""Process fake used by Bonjour lifecycle tests."""

import subprocess
import threading
from typing import Any


class FakePopen(subprocess.Popen[bytes]):
    """Small inspectable stand-in for the subprocess contract used in tests."""

    _next_pid: int = 10_000

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.returncode: int | None = None
        self.terminated: bool = False
        self.exited: threading.Event = threading.Event()
        self.pid: int = FakePopen._next_pid
        FakePopen._next_pid += 1

    def poll(self) -> int | None:
        """Return the synthetic process status."""
        return self.returncode

    def terminate(self) -> None:
        """Terminate the synthetic process."""
        self.terminated = True
        self.returncode = -15
        self.exited.set()

    def kill(self) -> None:
        """Kill the synthetic process."""
        self.returncode = -9
        self.exited.set()

    def wait(self, timeout: float | None = None) -> int:
        """Wait for termination using the production timeout contract."""
        if timeout is not None:
            assert timeout == 5.0
        if self.returncode is None:
            self.exited.wait(timeout=timeout)
        return self.returncode or 0

    def crash(self) -> None:
        """Simulate an unexpected child exit."""
        self.returncode = 1
        self.exited.set()
