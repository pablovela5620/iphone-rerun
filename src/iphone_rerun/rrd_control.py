"""Control plane for phone-local RRD capture: membership, clock sync, verified uploads."""

import asyncio
import hashlib
import json
import os
import time
from base64 import b64encode
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from serde import serde
from serde.json import from_json, to_json
from starlette.types import Message as AsgiMessage

from iphone_rerun.clock_map import ClockSync
from iphone_rerun.rrd_blueprint import save_layout
from iphone_rerun.time_sync import TimeSyncEngine

Message = dict[str, Any]


def _write_json_atomic(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as out:
            out.write(to_json(value))
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)
        dfd: int = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        tmp.unlink(missing_ok=True)


async def _recv(socket: WebSocket) -> Message:
    incoming: AsgiMessage = await socket.receive()
    if incoming["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(incoming.get("code", 1000))
    val: Any = json.loads(incoming.get("text") or incoming.get("bytes") or b"")
    if not isinstance(val, dict):
        raise ValueError("Control messages must be JSON objects")
    return cast(Message, val)


@dataclass(slots=True)
class Phone:
    node_id: str
    name: str
    camera: str = "arkit-rgb"
    relay_port: int | None = None
    socket: WebSocket | None = None
    state: str = "ready"
    session_id: str | None = None
    engine: TimeSyncEngine = field(default_factory=TimeSyncEngine)
    sync: ClockSync | None = None
    sync_updated: float = 0.0
    probes: dict[str, tuple[int, int]] = field(default_factory=dict)
    refresh_id: int = 0
    burst_remaining: int = 0
    probe_count: int = 0
    archive_bytes: int = 0
    error: str = ""

    @property
    def synchronized(self) -> bool:
        return self.probe_count >= 8 and self.sync is not None and self.sync.uncertainty_ns <= 10_000_000 and time.monotonic() - self.sync_updated <= 45

    @property
    def ready(self) -> bool:
        return self.socket is not None and self.state in ("ready", "stopped") and self.synchronized


@serde
@dataclass(slots=True)
class Session:
    session_id: str
    node_ids: list[str]
    preview_enabled: bool
    confidence_enabled: bool
    cameras: dict[str, str] = field(default_factory=dict)
    stopping: bool = False
    finalized: dict[str, tuple[str, int]] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)
    transfer_errors: dict[str, str] = field(default_factory=dict)
    phone_deleted: list[str] = field(default_factory=list)

    @property
    def finished(self) -> bool:
        return self.stopping and all(n in self.files or n in self.failures for n in self.node_ids)


@serde
@dataclass(slots=True)
class SessionCatalog:
    sessions: list[Session]
    active_session_id: str | None


async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str) -> None:
    async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        while data := await src.read(65536):
            dst.write(data)
            await dst.drain()
    try:
        up_r, up_w = await asyncio.open_connection(host, 9877)
        try:
            tasks: list[asyncio.Task[None]] = [asyncio.create_task(pipe(reader, up_w)), asyncio.create_task(pipe(up_r, writer))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            up_w.close()
    except OSError:
        pass
    finally:
        writer.close()


class CaptureControl:
    def __init__(self, recording_dir: Path, *, relay_lan: bool = False, sync_refresh_seconds: float = 30.0) -> None:
        self.relay_lan, self.recording_dir, self.sync_refresh_seconds = relay_lan, recording_dir.resolve(), sync_refresh_seconds
        self.phones: dict[str, Phone] = {}
        self.sessions: dict[str, Session] = {}
        self.active: Session | None = None
        if (cat_path := self.recording_dir / "catalog.json").exists():
            cat: SessionCatalog = from_json(SessionCatalog, cat_path.read_text())
            self.sessions = {s.session_id: s for s in cat.sessions}
            self.active = self.sessions.get(cat.active_session_id or "")
            for s in cat.sessions:
                for nid in s.node_ids:
                    self.phones.setdefault(nid, Phone(nid, nid))

    def persist(self) -> None:
        _write_json_atomic(self.recording_dir / "catalog.json", SessionCatalog(list(self.sessions.values()), self.active.session_id if self.active else None))

    def finish_if_resolved(self, session: Session) -> None:
        if not session.finished:
            return
        if self.active is session:
            self.active = None
        for nid in session.node_ids:
            if (p := self.phones[nid]).session_id == session.session_id:
                p.session_id = None
                if nid not in session.failures:
                    p.state = "ready"

    async def send(self, phone: Phone, message: Message) -> bool:
        if phone.socket is None:
            return False
        try:
            await phone.socket.send_json(message)
            return True
        except (WebSocketDisconnect, RuntimeError, OSError):
            phone.socket = None
            return False

    async def ping(self, phone: Phone) -> None:
        if len(phone.probes) >= 8:
            phone.probes.clear()
        pid, ts = uuid4().hex, time.monotonic_ns()
        phone.probes[pid], phone.burst_remaining = (ts, phone.refresh_id), phone.burst_remaining - 1
        await self.send(phone, {"type": "ping", "ping_id": pid, "t0_ns": ts})

    async def start_burst(self, phone: Phone) -> None:
        phone.refresh_id += 1
        phone.burst_remaining = 8
        phone.probes.clear()
        await self.ping(phone)

    async def connection(self, socket: WebSocket) -> None:
        await socket.accept()
        phone: Phone | None = None
        listener: asyncio.Server | None = None
        refresh_task: asyncio.Task[None] | None = None
        try:
            hello: Message = await _recv(socket)
            nid: str = str(hello.get("node_id", ""))
            if hello.get("type") != "hello" or hello.get("protocol") != 1:
                await socket.close(code=1008, reason="Expected protocol 1 hello")
                return
            if not nid or len(nid) > 128 or not all(c.isalnum() or c in "-_" for c in nid):
                await socket.close(code=1008, reason="Invalid node_id")
                return
            phone = self.phones.setdefault(nid, Phone(nid, str(hello.get("name", nid))))
            if phone.socket is not None:
                await phone.socket.close(code=1012, reason="New connection")
            phone.socket = socket
            if self.relay_lan and socket.client:
                host: str = socket.client.host
                listener = await asyncio.start_server(lambda r, w: _relay(r, w, host), "127.0.0.1", 0)
                phone.relay_port = listener.sockets[0].getsockname()[1]
            phone.name = str(hello.get("name", phone.name))
            phone.camera = str(hello.get("camera", "arkit-rgb")) + ("-rgb-only" if hello.get("has_depth") is False else "")
            phone.state, phone.session_id = str(hello.get("state", "ready")), cast(str | None, hello.get("session_id"))
            phone.engine, phone.sync, phone.probe_count = TimeSyncEngine(), None, 0
            phone.probes.clear()
            await self.send(phone, {"type": "welcome", "protocol": 1})
            pending: Session | None = self.sessions.get(phone.session_id or "") or self.active
            if pending is not None and pending.stopping and nid in pending.node_ids:
                await self.send(phone, {"type": "stop", "command_id": uuid4().hex, "session_id": pending.session_id})
            await self.start_burst(phone)
            async def _refresh() -> None:
                while True:
                    await asyncio.sleep(self.sync_refresh_seconds)
                    await self.start_burst(phone)
            refresh_task = asyncio.create_task(_refresh())
            while True:
                await self.receive(phone, await _recv(socket))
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

    async def receive(self, phone: Phone, msg: Message) -> None:
        kind: Any = msg.get("type")
        if kind == "pong":
            if (probe := phone.probes.pop(str(msg.get("ping_id")), None)) is None:
                return
            try:
                phone.sync = phone.engine.observe(probe[0], int(msg["t1_ns"]), int(msg["t2_ns"]), time.monotonic_ns(), refresh_id=probe[1])
            except (KeyError, TypeError, ValueError):
                return
            phone.sync_updated, phone.probe_count = time.monotonic(), phone.probe_count + 1
            await (self.ping(phone) if phone.burst_remaining > 0 else self.send(phone, {"type": "sync", **asdict(phone.sync)}))
        elif kind == "status":
            phone.archive_bytes = int(msg.get("archive_bytes", 0))
            phone.state = str(msg.get("state", phone.state))
            phone.session_id = cast(str | None, msg.get("session_id", phone.session_id))
            phone.error = str(msg.get("error") or "")
            s: Session | None = self.sessions.get(phone.session_id or "")
            if s is not None and phone.node_id in s.node_ids and (phone.error or phone.state == "error"):
                failure: str = phone.error or "Capture failed"
                if s.failures.get(phone.node_id) != failure:
                    s.failures[phone.node_id] = failure
                    self.finish_if_resolved(s)
                    self.persist()
        elif kind == "transfer_failed":
            if (s := self.sessions.get(str(msg.get("session_id")))) and phone.node_id in s.finalized and phone.node_id not in s.files:
                s.transfer_errors[phone.node_id] = str(msg.get("error") or "Archive transfer failed")
                self.persist()
        elif kind == "archive_deleted":
            if (s := self.sessions.get(str(msg.get("session_id")))) and phone.node_id in s.files and phone.node_id not in s.phone_deleted:
                s.phone_deleted.append(phone.node_id)
                self.persist()
        elif kind == "finalized":
            s = self.sessions.get(str(msg.get("session_id")))
            digest, size = str(msg.get("sha256", "")), int(msg.get("byte_count", 0))
            if s is None or phone.node_id not in s.node_ids or phone.node_id in s.files or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest) or size <= 0:
                return
            s.finalized[phone.node_id] = (digest, size)
            self.persist()
            if phone.session_id == s.session_id:
                phone.state = "stopped"
            await self.send(phone, {"type": "upload", "session_id": s.session_id, "url": f"/recordings/{s.session_id}/{phone.node_id}"})

    async def start(self, options: Message) -> Message:
        if self.active is not None:
            raise HTTPException(409, "Finish the current capture and downloads first")
        nids: Any = options.get("node_ids")
        if not isinstance(nids, list) or not 1 <= len(nids) <= 4 or any(not isinstance(n, str) for n in nids):
            raise HTTPException(422, "Select one to four phones")
        if len(set(nids)) != len(nids):
            raise HTTPException(422, "Phone selection contains duplicates")
        for nid in nids:
            if nid not in self.phones or not self.phones[nid].ready:
                raise HTTPException(409, f"{nid} is not ready and synchronized")
        accepted_sync: dict[str, Message] = {n: asdict(self.phones[n].sync) for n in nids if self.phones[n].sync is not None}
        session: Session = Session(uuid4().hex, list(nids), options.get("preview_enabled", True) is True, options.get("confidence_enabled", False) is True, {n: self.phones[n].camera for n in nids})
        directory: Path = self.recording_dir / session.session_id
        directory.mkdir(parents=True, exist_ok=True)
        self.sessions[session.session_id], self.active = session, session
        self.persist()
        try:
            await asyncio.to_thread(save_layout, directory, session.session_id, session.cameras, session.confidence_enabled)
        except (OSError, RuntimeError, ValueError):
            self.active = None
            del self.sessions[session.session_id]
            self.persist()
            raise
        origin_ns: int = time.monotonic_ns()
        for nid in nids:
            p: Phone = self.phones[nid]
            p.state, p.session_id, p.error = "starting", session.session_id, ""
            if not await self.send(p, {
                "type": "start", "command_id": uuid4().hex, "session_id": session.session_id, "recording_id": session.session_id,
                "preview_enabled": session.preview_enabled, "confidence_enabled": session.confidence_enabled, "phone_name": nid,
                "origin_ns": origin_ns, "layout": b64encode((directory / f"{nid}.rbl").read_bytes()).decode("ascii"), "sync": accepted_sync[nid],
            }):
                p.error = p.state = "error"
                p.error = session.failures[nid] = "Start command could not be delivered; capture may be incomplete"
            if session.stopping:
                await self.send(p, {"type": "stop", "command_id": uuid4().hex, "session_id": session.session_id})
        self.finish_if_resolved(session)
        self.persist()
        return {"session_id": session.session_id}

    async def stop(self) -> Message:
        if self.active is None:
            raise HTTPException(409, "No active capture")
        s: Session = self.active
        s.stopping = True
        self.persist()
        for nid in s.node_ids:
            await self.send(self.phones[nid], {"type": "stop", "command_id": uuid4().hex, "session_id": s.session_id})
        self.finish_if_resolved(s)
        self.persist()
        return {"session_id": s.session_id, "state": "stopping"}

    async def _send_node_cmd(self, node_id: str, msg: Message, offline_detail: str) -> Message:
        p: Phone | None = self.phones.get(node_id)
        if p is None or not await self.send(p, msg):
            raise HTTPException(409, offline_detail)
        return {"requested": True}

    def health(self) -> Message:
        nodes: list[Message] = [{
            "node_id": p.node_id, "name": p.name, "connected": p.socket is not None, "state": p.state, "ready": p.ready,
            "synchronized": p.synchronized, "sync_uncertainty_ms": p.sync.uncertainty_ns / 1e6 if p.sync else None,
            "sync_age_seconds": time.monotonic() - p.sync_updated if p.sync else None, "offset_ns": p.sync.offset_ns if p.sync else None,
            "proxy": (f"rerun+http://127.0.0.1:{p.relay_port}/proxy" if p.relay_port else f"rerun+http://{p.socket.client.host}:9877/proxy") if p.socket and p.socket.client else None,
            "archive_bytes": p.archive_bytes, "error": p.error,
        } for p in self.phones.values()]
        sessions: list[Message] = [{
            "session_id": s.session_id, "node_ids": s.node_ids, "stopping": s.stopping, "preview_enabled": s.preview_enabled,
            "confidence_enabled": s.confidence_enabled, "files": {n: f"/sessions/{s.session_id}/files/{n}.rrd" for n in s.files},
            "complete": len(s.files) == len(s.node_ids) and not s.failures, "failures": s.failures,
            "phone_deleted": s.phone_deleted, "transfer_errors": s.transfer_errors, "finished": s.finished,
        } for s in self.sessions.values()]
        return {"nodes": nodes, "sessions": sessions, "active_session_id": self.active.session_id if self.active else None}


def create_app(recording_dir: Path, *, control: CaptureControl | None = None, control_only: bool = False) -> FastAPI:
    app: FastAPI = FastAPI()
    coord: CaptureControl = control if control is not None else CaptureControl(recording_dir)

    @app.websocket("/control")
    async def phone_control(socket: WebSocket) -> None:
        await coord.connection(socket)

    @app.get("/health", response_model=None)
    async def health() -> Message:
        return coord.health()

    if not control_only:
        @app.get("/sessions/{session_id}/{asset}")
        async def layout_asset(session_id: str, asset: str) -> FileResponse:
            if asset not in ("blueprint.rbl", "layout.rrd", "live-layout.rrd") or (s := coord.sessions.get(session_id)) is None:
                raise HTTPException(404, "Capture or asset not found")
            path: Path = coord.recording_dir / session_id / asset
            if not path.is_file():
                await asyncio.to_thread(save_layout, path.parent, s.session_id, s.cameras or {n: "arkit-rgb" for n in s.node_ids}, s.confidence_enabled)
            return FileResponse(path, media_type="application/octet-stream", filename=f"{session_id}-{asset}")

        @app.post("/sessions/start", response_model=None)
        async def start(request: Request) -> Message:
            return await coord.start(cast(Message, await request.json()))

        @app.post("/sessions/stop", response_model=None)
        async def stop() -> Message:
            return await coord.stop()

        @app.post("/recordings/{session_id}/{node_id}/retry", response_model=None)
        async def retry_download(session_id: str, node_id: str) -> Message:
            s: Session | None = coord.sessions.get(session_id)
            if s is None or node_id not in s.finalized or node_id in s.files:
                raise HTTPException(409, "No pending finalized archive to retry")
            return await coord._send_node_cmd(node_id, {"type": "upload", "session_id": session_id, "url": f"/recordings/{session_id}/{node_id}"}, "Connect the phone to retry its download")

        @app.post("/recordings/{session_id}/{node_id}/delete-phone", response_model=None)
        async def delete_phone_copy(session_id: str, node_id: str) -> Message:
            s: Session | None = coord.sessions.get(session_id)
            if s is None or node_id not in s.files or not Path(s.files[node_id]).is_file():
                raise HTTPException(409, "Download and verify the archive before deleting the phone copy")
            return await coord._send_node_cmd(node_id, {"type": "delete_archive", "command_id": uuid4().hex, "session_id": session_id}, "Connect the phone to delete its local copy")

    @app.post("/recordings/{session_id}/{node_id}", response_model=None)
    async def upload(session_id: str, node_id: str, request: Request) -> Message:
        s: Session | None = coord.sessions.get(session_id)
        if s is None or node_id not in s.finalized:
            raise HTTPException(409, "Phone must declare a finalized archive first")
        expected_sha, expected_size = s.finalized[node_id]
        if request.headers.get("X-Content-SHA256") != expected_sha:
            raise HTTPException(422, "Archive hash differs from phone declaration")
        directory: Path = coord.recording_dir / session_id
        directory.mkdir(parents=True, exist_ok=True)
        tmp, dest, digest, size = directory / f".{node_id}-{uuid4().hex}.partial", directory / f"{node_id}.rrd", hashlib.sha256(), 0
        try:
            with tmp.open("wb") as out:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > expected_size:
                        raise HTTPException(422, "Archive exceeds declared size")
                    digest.update(chunk)
                    await asyncio.to_thread(out.write, chunk)
            if size != expected_size or digest.hexdigest() != expected_sha:
                raise HTTPException(422, "Archive length or SHA256 verification failed")
            tmp.replace(dest)
            s.files[node_id] = str(dest)
            s.transfer_errors.pop(node_id, None)
            coord.finish_if_resolved(s)
            coord.persist()
            return {"verified": True, "sha256": expected_sha, "byte_count": size}
        finally:
            tmp.unlink(missing_ok=True)

    @app.get("/sessions/{session_id}/files/{node_id}.rrd", include_in_schema=not control_only)
    @app.get("/recordings/{session_id}/{node_id}", include_in_schema=not control_only)
    async def download(session_id: str, node_id: str) -> FileResponse:
        s: Session | None = None if control_only else coord.sessions.get(session_id)
        if s is None or node_id not in s.files:
            raise HTTPException(404, "Verified archive not available")
        return FileResponse(s.files[node_id], media_type="application/octet-stream", filename=f"{session_id}-{node_id}.rrd")

    return app
