"""Supervised OS-daemon mDNS advertisement for the coordinator."""

import os, re, shutil, socket, subprocess, sys, threading, time
from _thread import LockType
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final
from uuid import uuid4

SERVICE_TYPE: Final[str] = "_iphone-rerun._tcp"
SERVICE_NAME: Final[str] = "coordinator"
RESPAWN_DELAY_SECONDS: Final[float] = 1.0
BROWSE_SECONDS: Final[float] = 2.0
NO_ADVERTISE_ENV: Final[str] = "IPHONE_RERUN_NO_ADVERTISE"
ALLOW_MULTIPLE_COORDINATORS_ENV: Final[str] = "IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS"
_SRV_RE: Final[re.Pattern[str]] = re.compile(r"^(?P<owner>\S+)\s+(?:\d+\s+)?(?:IN\s+)?SRV\s+\d+\s+\d+\s+(?P<port>\d+)\s+(?P<host>\S+)")


@dataclass(frozen=True, slots=True)
class DiscoveredCoordinator:
    service_name: str
    host: str
    port: int
    owner_id: str = ""


class CoordinatorAlreadyAdvertisingError(RuntimeError):
    """Raised when another coordinator owns LAN discovery."""


def enforce_single_coordinator(discovered: Sequence[DiscoveredCoordinator], *, own: DiscoveredCoordinator) -> None:
    other: DiscoveredCoordinator | None = next((c for c in discovered if not (own.owner_id and c.owner_id == own.owner_id) and not (not own.owner_id and c == own)), None)
    if other is None:
        return
    msg: str = f"another coordinator is already advertising at {other.host}:{other.port}; stop it first or set {ALLOW_MULTIPLE_COORDINATORS_ENV}=1"
    if os.environ.get(ALLOW_MULTIPLE_COORDINATORS_ENV) == "1":
        print(f"WARNING: {msg}", flush=True)
        return
    raise CoordinatorAlreadyAdvertisingError(msg)


def elect_single_coordinator(converged: Sequence[DiscoveredCoordinator], own_owner_id: str) -> DiscoveredCoordinator | None:
    contenders: list[DiscoveredCoordinator] = [c for c in converged if c.owner_id != own_owner_id]
    if not contenders:
        return None
    owners: list[str] = [own_owner_id, *(c.owner_id or f"legacy:{c.host}:{c.port}" for c in contenders)]
    return None if min(owners) == own_owner_id else min(contenders, key=lambda c: c.owner_id or "")


def _decode(s: str) -> str:
    return re.sub(r"\\(\d{3})", lambda m: chr(int(m.group(1))), s)


def _owner(fields: Sequence[str]) -> str:
    return next((m.group(1) for f in fields if (m := re.search(r"owner=([0-9a-fA-F-]+)", f))), "")


def _platform() -> str:
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("linux"):
        if shutil.which("avahi-browse") is None or shutil.which("avahi-publish") is None:
            raise RuntimeError("avahi-browse or avahi-publish not found; run through pixi or install avahi-utils (requires avahi-daemon; set IPHONE_RERUN_NO_ADVERTISE=1 only for CI)")
        return "linux"
    raise RuntimeError(f"no supported mDNS backend for platform {sys.platform!r}")


def _env() -> dict[str, str]:
    env: dict[str, str] = dict(os.environ)
    if sys.platform.startswith("linux"):
        env.setdefault("DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/run/dbus/system_bus_socket")
    return env


def registration_command(port: int, owner_id: str = "") -> list[str]:
    base: list[str] = ["dns-sd", "-R", SERVICE_NAME, SERVICE_TYPE, "local", str(port)] if _platform() == "darwin" else ["avahi-publish", "-s", SERVICE_NAME, SERVICE_TYPE, str(port)]
    return base + ([f"owner={owner_id}"] if owner_id else [])


def browse_coordinators() -> list[DiscoveredCoordinator]:
    plat: str = _platform()
    cmd: list[str] = ["dns-sd", "-Z", SERVICE_TYPE, "local"] if plat == "darwin" else ["avahi-browse", "-rp", SERVICE_TYPE]
    try:
        res: subprocess.CompletedProcess[str] = subprocess.run(cmd, capture_output=True, text=True, timeout=BROWSE_SECONDS, check=False, env=_env())
        output: str = res.stdout + res.stderr
        if res.returncode != 0:
            raise RuntimeError(f"mDNS coordinator browse failed: {output.strip() or f'exit code {res.returncode}'}")
    except subprocess.TimeoutExpired as err:
        output = "".join(s.decode("utf-8", errors="replace") if isinstance(s, bytes) else (s or "") for s in (err.stdout, err.stderr))
    except OSError as err:
        raise RuntimeError(f"mDNS coordinator browse failed: {err}") from err
    found: list[DiscoveredCoordinator] = []
    if plat == "darwin":
        lines, suffix = output.splitlines(), f".{SERVICE_TYPE}"
        owners: dict[str, str] = {l.strip().partition(" TXT ")[0].removesuffix(".local.").rstrip("."): _owner([l.strip().partition(" TXT ")[2]]) for l in lines if " TXT " in l}
        for l in lines:
            if (m := _SRV_RE.match(l.strip())) and (owner := m.group("owner").removesuffix(".local.").rstrip(".")).endswith(suffix):
                item: DiscoveredCoordinator = DiscoveredCoordinator(_decode(owner[:-len(suffix)]), _decode(m.group("host")).rstrip("."), int(m.group("port")), owners.get(owner, ""))
                if item not in found:
                    found.append(item)
    else:
        for l in output.splitlines():
            p: list[str] = l.split(";")
            if len(p) >= 9 and p[0] == "=" and p[8].isdigit():
                item = DiscoveredCoordinator(_decode(p[3]), _decode(p[6]).rstrip("."), int(p[8]), _owner(p[9:]))
                if item not in found:
                    found.append(item)
    return found


def local_ip_address() -> str:
    s: socket.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.255.255", 1))
        return str(s.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


@dataclass(slots=True)
class ServiceAdvertiser:
    port: int
    owner_id: str = field(default_factory=lambda: uuid4().hex)
    _process: subprocess.Popen[bytes] | None = None
    _stopped: bool = False
    _monitor: threading.Thread | None = None
    _lock: LockType = field(default_factory=threading.Lock, init=False, repr=False)

    def register(self) -> str:
        if os.environ.get(NO_ADVERTISE_ENV) == "1":
            print("mDNS advertising DISABLED (synthetic/CI mode)", flush=True)
            return local_ip_address()
        h: str = socket.gethostname().rstrip(".")
        enforce_single_coordinator(browse_coordinators(), own=DiscoveredCoordinator(SERVICE_NAME, h if "." in h else f"{h}.local", self.port, self.owner_id))
        with self._lock:
            self._stopped = False
        self._spawn()
        time.sleep(0.2)
        with self._lock:
            proc: subprocess.Popen[bytes] | None = self._process
        if proc is not None and proc.poll() is not None:
            with self._lock:
                if self._process is proc:
                    self._process = None
            raise RuntimeError(f"mDNS registration exited immediately with code {proc.returncode}")
        if os.environ.get(ALLOW_MULTIPLE_COORDINATORS_ENV) != "1":
            if loser := elect_single_coordinator(browse_coordinators(), self.owner_id):
                self.unregister()
                raise CoordinatorAlreadyAdvertisingError(f"mDNS convergence elected another coordinator at {loser.host}:{loser.port}")
        mon: threading.Thread = threading.Thread(target=self._monitor_forever, name="iphone-rerun-mdns", daemon=True)
        with self._lock:
            self._monitor = mon
        mon.start()
        return local_ip_address()

    def _spawn(self) -> None:
        proc: subprocess.Popen[bytes] = subprocess.Popen(registration_command(self.port, self.owner_id), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_env())
        with self._lock:
            stopped: bool = self._stopped
            if not stopped:
                self._process = proc
        if stopped:
            proc.terminate()
            proc.wait(timeout=5.0)

    def _monitor_forever(self) -> None:
        while True:
            with self._lock:
                proc, stopped = self._process, self._stopped
            if proc is None or stopped:
                return
            code: int = proc.wait()
            with self._lock:
                if self._stopped:
                    return
            print(f"mDNS registration exited with code {code}; re-registering", flush=True)
            time.sleep(RESPAWN_DELAY_SECONDS)
            with self._lock:
                if self._stopped:
                    return
            try:
                self._spawn()
            except OSError as err:
                print(f"mDNS re-registration failed: {err}", flush=True)

    def unregister(self) -> None:
        with self._lock:
            self._stopped = True
            proc, self._process, mon = self._process, None, self._monitor
        if proc is not None:
            proc.terminate()
            proc.wait(timeout=5.0)
        if mon is not None and mon is not threading.current_thread():
            mon.join()
