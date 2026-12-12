"""Small control plane for phone-local RRD recordings.

Sensor data goes directly from each phone to Rerun's proxy. This service owns
capture membership, clock probes and verified archive uploads only.
"""

import asyncio
from base64 import b64encode
import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TypeAlias, cast
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from starlette.types import Message as AsgiMessage
from serde import serde
from serde.json import from_json

from iphone_rerun.atomic_json import write_json_atomic

from iphone_rerun.clock_map import ClockSync
from iphone_rerun.time_sync import TimeSyncEngine
from iphone_rerun.rrd_blueprint import save_layout

Scalar: TypeAlias = str | int | float | bool | None
JsonField: TypeAlias = Scalar | list[Scalar] | dict[str, Scalar]
JsonRecord: TypeAlias = JsonField | list[JsonField] | dict[str, JsonField]
Json: TypeAlias = JsonRecord | list[JsonRecord] | dict[str, JsonRecord]
Message: TypeAlias = dict[str, Json]


async def receive_message(socket: WebSocket) -> Message:
    """Accept JSON in URLSession binary messages or browser text messages."""
    incoming: AsgiMessage = await socket.receive()
    if incoming["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(incoming.get("code", 1000))
    payload: str | bytes = incoming.get("text") or incoming.get("bytes") or b""
    value: Json = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError("Control messages must be JSON objects")
    return cast(Message, value)


@dataclass(frozen=True, slots=True)
class ClockProbe:
    """One pending probe and its estimator refresh burst."""

    sent_ns: int
    """Coordinator monotonic send time."""
    refresh_id: int
    """Burst shared by its eight probes."""


@dataclass(slots=True)
class Phone:
    """One discovered phone and its current control connection."""

    node_id: str
    """Stable device identifier."""
    name: str
    """Human-readable device name."""
    camera: str = "arkit-rgb"
    """Capture layout reported during hello."""
    relay_port: int | None = None
    """Local forwarding port for browsers without LAN access."""
    socket: WebSocket | None = None
    """Current control connection, absent while offline."""
    state: str = "ready"
    """Last state reported by the phone."""
    session_id: str | None = None
    """Recording currently owned by this phone."""
    engine: TimeSyncEngine = field(default_factory=TimeSyncEngine)
    """Bounded affine clock estimator reused from the original pipeline."""
    sync: ClockSync | None = None
    """Most recent mapping from phone time to coordinator time."""
    sync_updated: float = 0.0
    """Monotonic time of the last accepted clock exchange."""
    probes: dict[str, ClockProbe] = field(default_factory=dict)
    """Outstanding probe IDs and their coordinator send timestamps."""
    refresh_id: int = 0
    """Monotonically increasing sync burst identifier."""
    burst_remaining: int = 0
    """Probes still to send in the current eight-probe burst."""
    probe_count: int = 0
    """Number of accepted probes in this connection."""
    archive_bytes: int = 0
    """Current local recording size reported by the phone."""
    error: str = ""
    """Latest phone error, displayed without masking failed captures."""


    @property
    def synchronized(self) -> bool:
        """Whether the current connection has a recent, precise clock mapping."""
        return (
            self.probe_count >= 8
            and self.sync is not None
            and self.sync.uncertainty_ns <= 10_000_000
            and time.monotonic() - self.sync_updated <= 45
        )

    @property
    def ready(self) -> bool:
        """Whether this phone can join a new capture."""
        return self.socket is not None and self.state in ("ready", "stopped") and self.synchronized


@serde
@dataclass(slots=True)
class Session:
    """Frozen capture membership and options."""

    session_id: str
    """Shared Rerun recording ID."""
    node_ids: list[str]
    """One to four selected devices."""
    preview_enabled: bool
    """Whether this capture sends a best-effort live preview."""
    confidence_enabled: bool
    """Whether confidence is included in this capture."""
    cameras: dict[str, str] = field(default_factory=dict)
    """Frozen camera modes used by the portable blueprint."""
    stopping: bool = False
    """Whether Stop must be delivered to every selected phone."""
    finalized: dict[str, tuple[str, int]] = field(default_factory=dict)
    """Declared SHA256 and byte length for each sealed phone archive."""
    files: dict[str, str] = field(default_factory=dict)
    """Verified local archive paths keyed by phone."""
    failures: dict[str, str] = field(default_factory=dict)
    """Capture or archive failures, retained even if a partial file arrives."""
    transfer_errors: dict[str, str] = field(default_factory=dict)
    """Nonfatal upload failures awaiting an explicit retry."""
    phone_deleted: list[str] = field(default_factory=list)
    """Phone copies explicitly deleted and acknowledged by the device."""


    @property
    def finished(self) -> bool:
        """Whether Stop resolved every selected phone to a file or failure."""
        return self.stopping and all(node in self.files or node in self.failures for node in self.node_ids)


@serde
@dataclass(slots=True)
class SessionCatalog:
    """Durable capture intent and verified archive index."""

    sessions: list[Session]
    """Captures retained for recovery and downloads."""
    active_session_id: str | None
    """Capture that still needs Stop or archive transfer."""


async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str) -> None:
    """Forward a viewer connection without interpreting or buffering the recording."""
    async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        while data := await source.read(65536):
            target.write(data)
            await target.drain()

    try:
        upstream, remote = await asyncio.open_connection(host, 9877)
        try:
            tasks = [asyncio.create_task(copy(reader, remote)), asyncio.create_task(copy(upstream, writer))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            remote.close()
    except OSError:
        pass
    finally:
        writer.close()


class CaptureControl:
    """Coordinate selected phones without receiving or translating sensors."""

    def __init__(self, recording_dir: Path, *, relay_lan: bool = False, sync_refresh_seconds: float = 30.0) -> None:
        self.relay_lan: bool = relay_lan
        self.recording_dir: Path = recording_dir.resolve()
        self.sync_refresh_seconds: float = sync_refresh_seconds
        self.phones: dict[str, Phone] = {}
        self.sessions: dict[str, Session] = {}
        self.active: Session | None = None
        catalog_path: Path = self.recording_dir / "catalog.json"
        if catalog_path.exists():
            catalog: SessionCatalog = from_json(SessionCatalog, catalog_path.read_text())
            self.sessions = {session.session_id: session for session in catalog.sessions}
            self.active = self.sessions.get(catalog.active_session_id or "")
            for session in catalog.sessions:
                for node_id in session.node_ids:
                    self.phones.setdefault(node_id, Phone(node_id, node_id))

    def persist(self) -> None:
        """Commit capture intent before issuing commands or confirming uploads."""
        write_json_atomic(self.recording_dir / "catalog.json", SessionCatalog(list(self.sessions.values()), self.active.session_id if self.active else None))

    def finish_if_resolved(self, session: Session) -> None:
        """Release a stopped capture after every phone has a file or failure."""
        if not session.finished:
            return
        if self.active is session:
            self.active = None
        for node_id in session.node_ids:
            phone: Phone = self.phones[node_id]
            if phone.session_id == session.session_id:
                phone.session_id = None
                if node_id not in session.failures:
                    phone.state = "ready"

    async def send(self, phone: Phone, message: Message) -> bool:
        """Send a command only to the current live connection."""
        if phone.socket is not None:
            try:
                await phone.socket.send_json(message)
                return True
            except (WebSocketDisconnect, RuntimeError, OSError):
                phone.socket = None
        return False

    async def ping(self, phone: Phone) -> None:
        """Send one clock probe, bounding unanswered probes."""
        if len(phone.probes) >= 8:
            phone.probes.clear()
        probe_id: str = uuid4().hex
        timestamp: int = time.monotonic_ns()
        phone.probes[probe_id] = ClockProbe(timestamp, phone.refresh_id)
        phone.burst_remaining -= 1
        await self.send(phone, {"type": "ping", "ping_id": probe_id, "t0_ns": timestamp})

    async def start_burst(self, phone: Phone) -> None:
        """Use eight samples for initial sync and every periodic refresh."""
        phone.refresh_id += 1
        phone.burst_remaining = 8
        phone.probes.clear()
        await self.ping(phone)

    async def refresh(self, phone: Phone) -> None:
        """Refresh clock mapping while a phone remains connected."""
        while True:
            await asyncio.sleep(self.sync_refresh_seconds)
            await self.start_burst(phone)

    async def connection(self, socket: WebSocket) -> None:
        """Handle one phone-initiated WebSocket connection."""
        await socket.accept()
        phone: Phone | None = None
        listener: asyncio.Server | None = None
        refresh_task: asyncio.Task[None] | None = None
        try:
            hello: Message = await receive_message(socket)
            if hello.get("type") != "hello" or hello.get("protocol") != 1:
                await socket.close(code=1008, reason="Expected protocol 1 hello")
                return
            node_id: str = str(hello.get("node_id", ""))
            if not node_id or len(node_id) > 128 or not all(c.isalnum() or c in "-_" for c in node_id):
                await socket.close(code=1008, reason="Invalid node_id")
                return
            phone = self.phones.setdefault(node_id, Phone(node_id, str(hello.get("name", node_id))))
            if phone.socket is not None:
                await phone.socket.close(code=1012, reason="New connection")
            phone.socket = socket
            if self.relay_lan and socket.client:
                host: str = socket.client.host
                listener = await asyncio.start_server(lambda r, w: relay(r, w, host), "127.0.0.1", 0)
                phone.relay_port = listener.sockets[0].getsockname()[1]
            phone.name = str(hello.get("name", phone.name))
            phone.camera = str(hello.get("camera", "arkit-rgb"))
            if hello.get("has_depth") is False:
                phone.camera += "-rgb-only"
            phone.state = str(hello.get("state", "ready"))
            phone.session_id = cast(str | None, hello.get("session_id"))
            phone.engine = TimeSyncEngine()
            phone.sync = None
            phone.probe_count = 0
            phone.probes.clear()
            await self.send(phone, {"type": "welcome", "protocol": 1})
            pending: Session | None = self.sessions.get(phone.session_id or "") or self.active
            if pending is not None and pending.stopping and node_id in pending.node_ids:
                await self.stop_phone(phone, pending)
            await self.start_burst(phone)
            refresh_task = asyncio.create_task(self.refresh(phone))
            while True:
                message: Message = await receive_message(socket)
                await self.receive(phone, message)
        except WebSocketDisconnect:
            pass
        except (ValueError, TypeError):
            await socket.close(code=1008, reason="Invalid control message")
        finally:
            if listener:
                listener.close()
            if refresh_task is not None:
                refresh_task.cancel()
                await asyncio.gather(refresh_task, return_exceptions=True)
            if phone is not None and phone.socket is socket:
                phone.socket = None

    async def receive(self, phone: Phone, message: Message) -> None:
        """Apply clock replies, status reports and archive declarations."""
        kind: Json = message.get("type")
        if kind == "pong":
            probe: ClockProbe | None = phone.probes.pop(str(message.get("ping_id")), None)
            if probe is None:
                return
            try:
                phone.sync = phone.engine.observe(probe.sent_ns, int(cast(int, message["t1_ns"])), int(cast(int, message["t2_ns"])), time.monotonic_ns(), refresh_id=probe.refresh_id)
            except (KeyError, TypeError, ValueError):
                return
            phone.sync_updated = time.monotonic()
            phone.probe_count += 1
            if phone.burst_remaining > 0:
                await self.ping(phone)
            else:
                await self.send(phone, {"type": "sync", **cast(Message, asdict(phone.sync))})
        elif kind == "status":
            phone.archive_bytes = int(cast(int, message.get("archive_bytes", 0)))
            phone.state = str(message.get("state", phone.state))
            phone.session_id = cast(str | None, message.get("session_id", phone.session_id))
            phone.error = str(message.get("error") or "")
            session: Session | None = self.sessions.get(phone.session_id or "")
            if session is not None and phone.node_id in session.node_ids and (phone.error or phone.state == "error"):
                failure: str = phone.error or "Capture failed"
                if session.failures.get(phone.node_id) != failure:
                    session.failures[phone.node_id] = failure
                    self.finish_if_resolved(session)
                    self.persist()
        elif kind == "transfer_failed":
            session: Session | None = self.sessions.get(str(message.get("session_id")))
            if session is not None and phone.node_id in session.finalized and phone.node_id not in session.files:
                session.transfer_errors[phone.node_id] = str(message.get("error") or "Archive transfer failed")
                self.persist()
        elif kind == "archive_deleted":
            session: Session | None = self.sessions.get(str(message.get("session_id")))
            if session is not None and phone.node_id in session.files and phone.node_id not in session.phone_deleted:
                session.phone_deleted.append(phone.node_id)
                self.persist()
        elif kind == "finalized":
            session: Session | None = self.sessions.get(str(message.get("session_id")))
            if session is None or phone.node_id not in session.node_ids:
                return
            digest: str = str(message.get("sha256", ""))
            size: int = int(cast(int, message.get("byte_count", 0)))
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest) or size <= 0:
                return
            if phone.node_id in session.files:
                return
            session.finalized[phone.node_id] = (digest, size)
            self.persist()
            if phone.session_id == session.session_id:
                phone.state = "stopped"
            await self.send(phone, {"type": "upload", "session_id": session.session_id, "url": f"/recordings/{session.session_id}/{phone.node_id}"})

    async def start(self, options: Message) -> Message:
        """Start only when every selected phone is connected, ready and synced."""
        if self.active is not None:
            raise HTTPException(409, "Finish the current capture and downloads first")
        node_ids: Json = options.get("node_ids")
        if not isinstance(node_ids, list) or not 1 <= len(node_ids) <= 4 or any(not isinstance(node, str) for node in node_ids):
            raise HTTPException(422, "Select one to four phones")
        selected: list[str] = cast(list[str], node_ids)
        if len(set(selected)) != len(selected):
            raise HTTPException(422, "Phone selection contains duplicates")
        for node_id in selected:
            phone: Phone | None = self.phones.get(node_id)
            if phone is None or not phone.ready:
                raise HTTPException(409, f"{node_id} is not ready and synchronized")
        accepted_sync: dict[str, Message] = {node: cast(Message, asdict(self.phones[node].sync)) for node in selected}
        session: Session = Session(uuid4().hex, selected, options.get("preview_enabled", True) is True, options.get("confidence_enabled", False) is True)
        session.cameras = {node: self.phones[node].camera for node in selected}
        directory: Path = self.recording_dir / session.session_id
        directory.mkdir(parents=True, exist_ok=True)
        self.sessions[session.session_id] = session
        self.active = session
        self.persist()
        try:
            await asyncio.to_thread(save_layout, directory, session.session_id, session.cameras, session.confidence_enabled)
        except (OSError, RuntimeError, ValueError):
            self.active = None
            del self.sessions[session.session_id]
            self.persist()
            raise
        origin_ns: int = time.monotonic_ns()
        for node_id in selected:
            phone = self.phones[node_id]
            phone.state = "starting"
            phone.session_id = session.session_id
            phone.error = ""
            delivered: bool = await self.send(phone, {
                "type": "start",
                "command_id": uuid4().hex,
                "session_id": session.session_id,
                "recording_id": session.session_id,
                "preview_enabled": session.preview_enabled,
                "confidence_enabled": session.confidence_enabled,
                "phone_name": node_id,
                "origin_ns": origin_ns,
                "layout": b64encode((directory / f"{node_id}.rbl").read_bytes()).decode("ascii"),
                "sync": accepted_sync[node_id],
            })
            if not delivered:
                phone.error = "Start command could not be delivered; capture may be incomplete"
                phone.state = "error"
                session.failures[node_id] = phone.error
            if session.stopping:
                await self.stop_phone(phone, session)
        self.finish_if_resolved(session)
        self.persist()
        return {"session_id": session.session_id}

    async def stop_phone(self, phone: Phone, session: Session) -> None:
        """Request Stop; offline phones retain the session's pending intent."""
        await self.send(phone, {"type": "stop", "command_id": uuid4().hex, "session_id": session.session_id})

    async def stop(self) -> Message:
        """Stop all selected phones and wait for their verified archives."""
        if self.active is None:
            raise HTTPException(409, "No active capture")
        session: Session = self.active
        session.stopping = True
        self.persist()
        for node_id in session.node_ids:
            await self.stop_phone(self.phones[node_id], session)
        self.finish_if_resolved(session)
        self.persist()
        return {"session_id": session.session_id, "state": "stopping"}

    async def retry_download(self, session_id: str, node_id: str) -> Message:
        """Resend a pending finalized archive over the current phone connection."""
        session: Session | None = self.sessions.get(session_id)
        if session is None or node_id not in session.finalized or node_id in session.files:
            raise HTTPException(409, "No pending finalized archive to retry")
        phone: Phone | None = self.phones.get(node_id)
        if phone is None or not await self.send(phone, {"type": "upload", "session_id": session_id, "url": f"/recordings/{session_id}/{node_id}"}):
            raise HTTPException(409, "Connect the phone to retry its download")
        return {"requested": True}

    async def delete_phone_copy(self, session_id: str, node_id: str) -> Message:
        """Request phone deletion only after its Mac archive is verified."""
        session: Session | None = self.sessions.get(session_id)
        if session is None or node_id not in session.files or not Path(session.files[node_id]).is_file():
            raise HTTPException(409, "Download and verify the archive before deleting the phone copy")
        phone: Phone | None = self.phones.get(node_id)
        if phone is None or not await self.send(phone, {"type": "delete_archive", "command_id": uuid4().hex, "session_id": session_id}):
            raise HTTPException(409, "Connect the phone to delete its local copy")
        return {"requested": True}

    def health(self) -> Message:
        """Return GUI state and phone-reported payload counters."""
        nodes: list[Json] = []
        for phone in self.phones.values():
            peer = phone.socket.client if phone.socket else None
            nodes.append({
                "node_id": phone.node_id, "name": phone.name, "connected": phone.socket is not None,
                "state": phone.state, "ready": phone.ready, "synchronized": phone.synchronized,
                "sync_uncertainty_ms": phone.sync.uncertainty_ns / 1_000_000 if phone.sync else None,
                "sync_age_seconds": time.monotonic() - phone.sync_updated if phone.sync else None,
                "offset_ns": phone.sync.offset_ns if phone.sync else None,
                "proxy": (f"rerun+http://127.0.0.1:{phone.relay_port}/proxy" if phone.relay_port
                          else f"rerun+http://{peer.host}:9877/proxy") if peer else None,
                "archive_bytes": phone.archive_bytes, "error": phone.error,
            })
        sessions: list[Json] = [{"session_id": session.session_id, "node_ids": cast(list[Json], session.node_ids), "stopping": session.stopping, "preview_enabled": session.preview_enabled, "confidence_enabled": session.confidence_enabled, "files": {node: f"/sessions/{session.session_id}/files/{node}.rrd" for node in session.files}, "complete": len(session.files) == len(session.node_ids) and not session.failures, "failures": cast(Json, session.failures), "phone_deleted": cast(Json, session.phone_deleted), "transfer_errors": cast(Json, session.transfer_errors), "finished": session.finished} for session in self.sessions.values()]
        return {"nodes": nodes, "sessions": sessions, "active_session_id": self.active.session_id if self.active else None}


def create_app(recording_dir: Path, *, control: CaptureControl | None = None, control_only: bool = False) -> FastAPI:
    """Build the HTTP/WebSocket API; LAN hosts may omit capture controls."""
    app: FastAPI = FastAPI()
    coordinator: CaptureControl = control if control is not None else CaptureControl(recording_dir)

    @app.websocket("/control")
    async def phone_control(socket: WebSocket) -> None:
        await coordinator.connection(socket)

    @app.get("/health", response_model=None)
    async def health() -> Message:
        return coordinator.health()

    if not control_only:
        @app.get("/sessions/{session_id}/blueprint.rbl")
        async def blueprint(session_id: str) -> FileResponse:
            session: Session | None = coordinator.sessions.get(session_id)
            if session is None:
                raise HTTPException(404, "Capture not found")
            path: Path = coordinator.recording_dir / session_id / "blueprint.rbl"
            if not path.is_file():
                cameras: dict[str, str] = session.cameras or {node: "arkit-rgb" for node in session.node_ids}
                await asyncio.to_thread(save_layout, path.parent, session.session_id, cameras, session.confidence_enabled)
            return FileResponse(path, media_type="application/octet-stream", filename=f"{session_id}.rbl")

        @app.get("/sessions/{session_id}/layout.rrd")
        @app.get("/sessions/{session_id}/live-layout.rrd")
        async def browser_layout(session_id: str, request: Request) -> FileResponse:
            session: Session | None = coordinator.sessions.get(session_id)
            if session is None:
                raise HTTPException(404, "Capture not found")
            path: Path = coordinator.recording_dir / session_id / ("live-layout.rrd" if request.url.path.endswith("/live-layout.rrd") else "layout.rrd")
            if not path.is_file():
                cameras: dict[str, str] = session.cameras or {node: "arkit-rgb" for node in session.node_ids}
                await asyncio.to_thread(save_layout, path.parent, session.session_id, cameras, session.confidence_enabled)
            return FileResponse(path, media_type="application/octet-stream", filename=f"{session_id}-layout.rrd")

        @app.post("/sessions/start", response_model=None)
        async def start(request: Request) -> Message:
            return await coordinator.start(cast(Message, await request.json()))

        @app.post("/sessions/stop", response_model=None)
        async def stop() -> Message:
            return await coordinator.stop()

    if not control_only:
        @app.post("/recordings/{session_id}/{node_id}/retry", response_model=None)
        async def retry_download(session_id: str, node_id: str) -> Message:
            return await coordinator.retry_download(session_id, node_id)

        @app.post("/recordings/{session_id}/{node_id}/delete-phone", response_model=None)
        async def delete_phone_copy(session_id: str, node_id: str) -> Message:
            return await coordinator.delete_phone_copy(session_id, node_id)

    @app.post("/recordings/{session_id}/{node_id}", response_model=None)
    async def upload(session_id: str, node_id: str, request: Request) -> Message:
        session: Session | None = coordinator.sessions.get(session_id)
        if session is None or node_id not in session.finalized:
            raise HTTPException(409, "Phone must declare a finalized archive first")
        expected: tuple[str, int] = session.finalized[node_id]
        if request.headers.get("X-Content-SHA256") != expected[0]:
            raise HTTPException(422, "Archive hash differs from phone declaration")
        directory: Path = coordinator.recording_dir / session_id
        directory.mkdir(parents=True, exist_ok=True)
        temporary: Path = directory / f".{node_id}-{uuid4().hex}.partial"
        destination: Path = directory / f"{node_id}.rrd"
        digest = hashlib.sha256()
        size: int = 0
        try:
            with temporary.open("wb") as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > expected[1]:
                        raise HTTPException(422, "Archive exceeds declared size")
                    digest.update(chunk)
                    await asyncio.to_thread(output.write, chunk)
            if size != expected[1] or digest.hexdigest() != expected[0]:
                raise HTTPException(422, "Archive length or SHA256 verification failed")
            temporary.replace(destination)
            session.files[node_id] = str(destination)
            session.transfer_errors.pop(node_id, None)
            coordinator.finish_if_resolved(session)
            coordinator.persist()
            return {"verified": True, "sha256": expected[0], "byte_count": size}
        finally:
            temporary.unlink(missing_ok=True)

    @app.get("/sessions/{session_id}/files/{node_id}.rrd", include_in_schema=not control_only)
    @app.get("/recordings/{session_id}/{node_id}", include_in_schema=not control_only)
    async def download(session_id: str, node_id: str) -> FileResponse:
        if control_only:
            raise HTTPException(404, "Archive downloads are available through the local GUI")
        session: Session | None = coordinator.sessions.get(session_id)
        if session is None or node_id not in session.files:
            raise HTTPException(404, "Verified archive not available")
        return FileResponse(session.files[node_id], media_type="application/octet-stream", filename=f"{session_id}-{node_id}.rrd")

    return app
