"""Public network tests for phone-local RRD capture control."""

import hashlib
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from websockets.sync.client import ClientConnection, connect

from iphone_rerun.rrd_control import CaptureControl, create_app


@contextmanager
def live_service(path: Path, *, sync_refresh_seconds: float = 30.0, application: FastAPI | None = None) -> Iterator[str]:
    """Run the actual ASGI service on an ephemeral loopback socket."""
    listener: socket.socket = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port: int = listener.getsockname()[1]
    server: uvicorn.Server = uvicorn.Server(uvicorn.Config(application if application is not None else create_app(path, control=CaptureControl(path, sync_refresh_seconds=sync_refresh_seconds)), log_level="error"))
    worker: threading.Thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    worker.start()
    deadline: float = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        worker.join(timeout=5)
        listener.close()
        assert not worker.is_alive()


def send(connection: ClientConnection, message: dict) -> None:
    """Send one protocol message over the real WebSocket."""
    import json
    connection.send(json.dumps(message))


def receive(connection: ClientConnection, kind: str) -> dict:
    """Answer sync probes until the requested command arrives."""
    import json
    while True:
        message: dict = json.loads(connection.recv(timeout=5))
        if message["type"] == "ping":
            now: int = time.monotonic_ns()
            send(connection, {"type": "pong", "ping_id": message["ping_id"], "t0_ns": message["t0_ns"], "t1_ns": now, "t2_ns": now})
        elif message["type"] == kind:
            return message


def test_ready_sync_gate_and_frozen_capture_settings(tmp_path: Path) -> None:
    """Only synced ready phones start; capture settings travel in Start."""
    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        assert client.post("/sessions/start", json={"node_ids": ["phone"]}).status_code == 409
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "name": "Phone", "state": "ready"})
            receive(phone, "sync")
            response: httpx.Response = client.post("/sessions/start", json={"node_ids": ["phone"], "preview_enabled": True})
            assert response.status_code == 200
            command: dict = receive(phone, "start")
            assert command["confidence_enabled"] is False
            assert command["preview_enabled"] is True
            assert command["recording_id"] == response.json()["session_id"]
            assert "drift_ppm" in command["sync"]
            assert client.post("/sessions/start", json={"node_ids": ["phone"]}).status_code == 409


def test_stop_survives_disconnect_and_upload_requires_exact_archive(tmp_path: Path) -> None:
    """Reconnect delivers pending Stop; corrupt uploads cannot complete capture."""
    archive: bytes = b"RRF2" + b"a test archive" * 100
    digest: str = hashlib.sha256(archive).hexdigest()
    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
            receive(phone, "sync")
            session_id: str = client.post("/sessions/start", json={"node_ids": ["phone"], "preview_enabled": False}).json()["session_id"]
            assert receive(phone, "start")["preview_enabled"] is False
        assert client.post("/sessions/stop").status_code == 200
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "recording", "session_id": session_id})
            assert receive(phone, "stop")["session_id"] == session_id
            send(phone, {"type": "finalized", "session_id": session_id, "sha256": digest, "byte_count": len(archive)})
            upload: dict = receive(phone, "upload")
            assert client.post(upload["url"], content=b"corrupt", headers={"X-Content-SHA256": digest}).status_code == 422
            assert client.get("/health").json()["active_session_id"] == session_id
            assert client.post(upload["url"], content=archive, headers={"X-Content-SHA256": digest}).status_code == 200
            assert client.get(upload["url"]).content == archive
            status: dict = client.get("/health").json()
            assert status["active_session_id"] is None
            assert status["sessions"][0]["complete"] is True
            assert client.post(upload["url"], content=archive, headers={"X-Content-SHA256": digest}).status_code == 200


def test_four_selected_phones_share_recording_and_publish_payload_counters(tmp_path: Path) -> None:
    """Selection is capped at four; all selected nodes get the same recording."""
    from contextlib import ExitStack

    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client, ExitStack() as stack:
        phones: list[ClientConnection] = []
        for index in range(4):
            phone: ClientConnection = stack.enter_context(connect(url.replace("http", "ws") + "/control"))
            send(phone, {"type": "hello", "protocol": 1, "node_id": f"phone{index}", "state": "ready"})
            receive(phone, "sync")
            phones.append(phone)
        assert client.post("/sessions/start", json={"node_ids": [f"phone{i}" for i in range(5)]}).status_code == 422
        session_id: str = client.post("/sessions/start", json={"node_ids": [f"phone{i}" for i in range(4)], "confidence_enabled": True}).json()["session_id"]
        for phone in phones:
            command: dict = receive(phone, "start")
            assert command["recording_id"] == session_id
            assert command["confidence_enabled"] is True
        send(phones[0], {"type": "status", "state": "recording", "preview_bytes_sent": 1000})
        time.sleep(0.05)
        send(phones[0], {"type": "status", "state": "recording", "preview_bytes_sent": 101000, "preview_frames_dropped": 2, "preview_bytes_dropped": 500, "archive_bytes": 900000})
        deadline: float = time.monotonic() + 2
        while time.monotonic() < deadline:
            node: dict = client.get("/health").json()["nodes"][0]
            if node["preview_bytes_sent"] == 101000:
                break
            time.sleep(0.01)
        assert node["mbps"] > 0
        assert node["preview_frames_dropped"] == 2
        assert node["preview_bytes_dropped"] == 500
        assert node["archive_bytes"] == 900000


def test_coordinator_restart_recovers_pending_stop(tmp_path: Path) -> None:
    """An offline phone still receives Stop after coordinator restart."""
    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
            receive(phone, "sync")
            session_id: str = client.post("/sessions/start", json={"node_ids": ["phone"]}).json()["session_id"]
            receive(phone, "start")
        client.post("/sessions/stop").raise_for_status()
    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        assert client.get("/health").json()["active_session_id"] == session_id
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "recording", "session_id": session_id})
            assert receive(phone, "stop")["session_id"] == session_id


def test_high_clock_uncertainty_prevents_capture(tmp_path: Path) -> None:
    """A delayed control path must not claim usable synchronization."""
    import json

    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
            while True:
                message: dict = json.loads(phone.recv(timeout=5))
                if message["type"] == "sync":
                    break
                if message["type"] == "ping":
                    now: int = time.monotonic_ns()
                    time.sleep(0.035)
                    send(phone, {"type": "pong", "ping_id": message["ping_id"], "t1_ns": now, "t2_ns": now})
            assert client.post("/sessions/start", json={"node_ids": ["phone"]}).status_code == 409
            node: dict = client.get("/health").json()["nodes"][0]
            assert node["sync_uncertainty_ms"] > 10.0
            assert node["synchronized"] is False


def test_phone_can_send_binary_json_websocket_messages(tmp_path: Path) -> None:
    """URLSession's data messages use the same JSON protocol as text messages."""
    import json

    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        with connect(url.replace("http", "ws") + "/control") as phone:
            phone.send(json.dumps({"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"}).encode())
            receive(phone, "sync")
            phone.send(json.dumps({"type": "status", "state": "ready", "preview_bytes_sent": 1234}).encode())
            deadline: float = time.monotonic() + 2
            while time.monotonic() < deadline:
                node: dict = client.get("/health").json()["nodes"][0]
                if node["preview_bytes_sent"] == 1234:
                    break
                time.sleep(0.01)
            assert node["preview_bytes_sent"] == 1234


def test_failed_phone_does_not_stop_other_phone_or_block_next_capture(tmp_path: Path) -> None:
    """A failed archive stays explicit while successful phones finish normally."""
    archive: bytes = b"RRF2" + b"healthy recording" * 10
    digest: str = hashlib.sha256(archive).hexdigest()
    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        with connect(url.replace("http", "ws") + "/control") as failed, connect(url.replace("http", "ws") + "/control") as healthy:
            for phone, node_id in ((failed, "failed"), (healthy, "healthy")):
                send(phone, {"type": "hello", "protocol": 1, "node_id": node_id, "state": "ready"})
                receive(phone, "sync")
            session_id: str = client.post("/sessions/start", json={"node_ids": ["failed", "healthy"]}).json()["session_id"]
            receive(failed, "start")
            receive(healthy, "start")
            send(healthy, {"type": "status", "state": "recording", "session_id": session_id, "preview_error": "preview disconnected"})
            send(failed, {"type": "status", "state": "error", "session_id": session_id, "error": "disk full"})
            deadline: float = time.monotonic() + 2
            status: dict = {}
            while time.monotonic() < deadline:
                status = client.get("/health").json()
                if status["sessions"][0].get("failures"):
                    break
                time.sleep(0.01)
            assert status["sessions"][0]["failures"] == {"failed": "disk full"}
            assert status["active_session_id"] == session_id
            assert next(node for node in status["nodes"] if node["node_id"] == "healthy")["state"] == "recording"
            client.post("/sessions/stop").raise_for_status()
            receive(failed, "stop")
            receive(healthy, "stop")
            send(healthy, {"type": "finalized", "session_id": session_id, "sha256": digest, "byte_count": len(archive)})
            upload: dict = receive(healthy, "upload")
            client.post(upload["url"], content=archive, headers={"X-Content-SHA256": digest}).raise_for_status()
            status = client.get("/health").json()
            assert status["active_session_id"] is None
            assert status["sessions"][0]["complete"] is False
            assert status["sessions"][0]["finished"] is True
            assert client.get(upload["url"]).content == archive
            assert client.post("/sessions/start", json={"node_ids": ["healthy"]}).status_code == 200


def test_phone_copy_deletion_requires_verified_download_and_phone_ack(tmp_path: Path) -> None:
    """The GUI never deletes the only archive or claims an unconfirmed deletion."""
    archive: bytes = b"RRF2" + b"saved archive" * 10
    digest: str = hashlib.sha256(archive).hexdigest()
    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
            receive(phone, "sync")
            session_id: str = client.post("/sessions/start", json={"node_ids": ["phone"]}).json()["session_id"]
            receive(phone, "start")
            endpoint: str = f"/recordings/{session_id}/phone/delete-phone"
            assert client.post(endpoint).status_code == 409
            client.post("/sessions/stop").raise_for_status()
            receive(phone, "stop")
            send(phone, {"type": "finalized", "session_id": session_id, "sha256": digest, "byte_count": len(archive)})
            upload: dict = receive(phone, "upload")
            client.post(upload["url"], content=archive, headers={"X-Content-SHA256": digest}).raise_for_status()
            client.post(endpoint).raise_for_status()
            assert receive(phone, "delete_archive")["session_id"] == session_id
            assert client.get("/health").json()["sessions"][0]["phone_deleted"] == []
            send(phone, {"type": "archive_deleted", "session_id": session_id})
            deadline: float = time.monotonic() + 2
            while time.monotonic() < deadline:
                session: dict = client.get("/health").json()["sessions"][0]
                if session["phone_deleted"]:
                    break
                time.sleep(0.01)
            assert session["phone_deleted"] == ["phone"]
            assert client.get(upload["url"]).content == archive


def test_capture_publishes_portable_explicit_blueprint(tmp_path: Path) -> None:
    """Live and saved playback can fetch the composed Rerun layout."""
    import rerun.experimental as rrx

    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "camera": "arkit-rgb", "state": "ready"})
            receive(phone, "sync")
            session_id: str = client.post("/sessions/start", json={"node_ids": ["phone"]}).json()["session_id"]
            response: httpx.Response = client.get(f"/sessions/{session_id}/blueprint.rbl")
            response.raise_for_status()
            blueprint: Path = tmp_path / "downloaded.rbl"
            blueprint.write_bytes(response.content)
            reader: rrx.RrdReader = rrx.RrdReader(blueprint)
            assert len(reader.blueprints()) == 1
            description: str = "\n".join(str(chunk.to_record_batch().to_pydict()) for chunk in reader.stream(store=reader.blueprints()[0]).to_chunks())
            assert "phone/world/camera" in description
            assert "phone/world/imu/gyro_x" in description
            assert "phone/recording_statistics/preview_mbps" in description
            assert "phone/recording_statistics/errors" in description
            assert "Recording statistics" in description
            assert "world" in description
            assert "confidence" not in description


def test_browser_layout_includes_shared_recording_identity(tmp_path: Path) -> None:
    """The HTTP viewer receives a data store, not only a standalone RBL."""
    import rerun.experimental as rrx

    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client:
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
            receive(phone, "sync")
            session_id: str = client.post("/sessions/start", json={"node_ids": ["phone"]}).json()["session_id"]
            response: httpx.Response = client.get(f"/sessions/{session_id}/layout.rrd")
            response.raise_for_status()
            path: Path = tmp_path / "browser-layout.rrd"
            path.write_bytes(response.content)
            reader: rrx.RrdReader = rrx.RrdReader(path)
            assert len(reader.recordings()) == 1
            assert reader.recordings()[0].recording_id == session_id
            assert reader.recordings()[0].application_id == "iphone-rerun"
            assert len(reader.blueprints()) == 1


def test_periodic_clock_refresh_collects_eight_fresh_probes(tmp_path: Path) -> None:
    """A refresh can reject delayed exchanges using the rest of its burst."""
    import json

    with live_service(tmp_path, sync_refresh_seconds=0.2) as url, httpx.Client(base_url=url) as client:
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
            receive(phone, "sync")
            count: int = 0
            while True:
                message: dict = json.loads(phone.recv(timeout=5))
                if message["type"] == "sync":
                    break
                if message["type"] == "ping":
                    count += 1
                    now: int = time.monotonic_ns()
                    send(phone, {"type": "pong", "ping_id": message["ping_id"], "t1_ns": now, "t2_ns": now})
            assert count == 8
            node: dict = client.get("/health").json()["nodes"][0]
            assert node["synchronized"] is True
            assert node["sync_age_seconds"] < 0.2


def test_stop_during_start_preparation_is_sent_after_start(tmp_path: Path) -> None:
    """Stop during proxy preparation cannot leave a phone recording."""
    import asyncio
    entered: threading.Event = threading.Event()
    release: threading.Event = threading.Event()

    async def prepare() -> None:
        entered.set()
        await asyncio.to_thread(release.wait, 5)

    control: CaptureControl = CaptureControl(tmp_path, prepare_preview=prepare)
    with live_service(tmp_path, application=create_app(tmp_path, control=control)) as url, httpx.Client(base_url=url) as client, connect(url.replace("http", "ws") + "/control") as phone:
        send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
        receive(phone, "sync")
        worker: threading.Thread = threading.Thread(target=lambda: client.post("/sessions/start", json={"node_ids": ["phone"]}))
        worker.start()
        assert entered.wait(5)
        assert client.post("/sessions/stop").status_code == 200
        receive(phone, "stop")
        release.set()
        receive(phone, "start")
        receive(phone, "stop")
        worker.join(5)
        assert not worker.is_alive()


def test_failed_start_resolves_and_reconnect_still_receives_stop(tmp_path: Path) -> None:
    """An uncertain Start is visible, releases after Stop, and retains Stop intent."""
    import asyncio
    entered: threading.Event = threading.Event()
    release: threading.Event = threading.Event()

    async def prepare() -> None:
        entered.set()
        await asyncio.to_thread(release.wait, 5)

    control: CaptureControl = CaptureControl(tmp_path, prepare_preview=prepare)
    with live_service(tmp_path, application=create_app(tmp_path, control=control)) as url, httpx.Client(base_url=url) as client:
        phone: ClientConnection = connect(url.replace("http", "ws") + "/control", legacy=True)
        send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
        receive(phone, "sync")
        worker: threading.Thread = threading.Thread(target=lambda: client.post("/sessions/start", json={"node_ids": ["phone"]}))
        worker.start()
        assert entered.wait(5)
        phone.close()
        release.set()
        worker.join(5)
        session: dict = client.get("/health").json()["sessions"][-1]
        assert "phone" in session["failures"]
        assert client.post("/sessions/stop").status_code == 200
        assert client.get("/health").json()["active_session_id"] is None
        with connect(url.replace("http", "ws") + "/control") as reconnected:
            send(reconnected, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "recording", "session_id": session["session_id"]})
            assert receive(reconnected, "stop")["session_id"] == session["session_id"]


def test_reconnect_during_start_keeps_validated_clock_mapping(tmp_path: Path) -> None:
    """Reconnection while the proxy starts cannot replace the accepted sync with None."""
    import asyncio
    entered: threading.Event = threading.Event()
    release: threading.Event = threading.Event()

    async def prepare() -> None:
        entered.set()
        await asyncio.to_thread(release.wait, 5)

    control: CaptureControl = CaptureControl(tmp_path, prepare_preview=prepare)
    with live_service(tmp_path, application=create_app(tmp_path, control=control)) as url, httpx.Client(base_url=url) as client:
        phone: ClientConnection = connect(url.replace("http", "ws") + "/control", legacy=True)
        send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
        accepted: dict = receive(phone, "sync")
        worker: threading.Thread = threading.Thread(target=lambda: client.post("/sessions/start", json={"node_ids": ["phone"]}))
        worker.start()
        assert entered.wait(5)
        phone.close()
        with connect(url.replace("http", "ws") + "/control") as replacement:
            send(replacement, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
            receive(replacement, "welcome")
            release.set()
            command: dict = receive(replacement, "start")
            assert command["sync"]["offset_ns"] == accepted["offset_ns"]
        worker.join(5)
        assert not worker.is_alive()


def test_stock_preview_proxy_restart_releases_owned_listener() -> None:
    """Stopping the CLI launcher must also stop its native server child."""
    import asyncio
    from iphone_rerun.rrd_app import PreviewProxy

    async def exercise() -> None:
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port: int = available.getsockname()[1]
        proxy: PreviewProxy = PreviewProxy(port)
        try:
            await proxy.restart()
            await proxy.stop()
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.1", port)) != 0
            await proxy.restart()
        finally:
            await proxy.stop()

    asyncio.run(exercise())


def test_transfer_failure_is_visible_and_retry_preserves_archive(tmp_path: Path) -> None:
    """A failed upload on a healthy socket remains retryable without failing capture."""
    archive: bytes = b"RRF2 retryable canonical recording"
    digest: str = hashlib.sha256(archive).hexdigest()
    with live_service(tmp_path) as url, httpx.Client(base_url=url) as client, connect(url.replace("http", "ws") + "/control") as phone:
        send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
        receive(phone, "sync")
        session_id: str = client.post("/sessions/start", json={"node_ids": ["phone"], "preview_enabled": False}).json()["session_id"]
        receive(phone, "start")
        client.post("/sessions/stop")
        receive(phone, "stop")
        send(phone, {"type": "finalized", "session_id": session_id, "sha256": digest, "byte_count": len(archive)})
        upload: dict = receive(phone, "upload")
        assert client.post(upload["url"], content=b"corrupt", headers={"X-Content-SHA256": digest}).status_code == 422
        send(phone, {"type": "transfer_failed", "session_id": session_id, "error": "HTTP upload rejected"})
        for _ in range(50):
            session: dict = client.get("/health").json()["sessions"][-1]
            if session.get("transfer_errors"):
                break
            time.sleep(0.01)
        assert session["transfer_errors"] == {"phone": "HTTP upload rejected"}
        assert not session["failures"]
        send(phone, {"type": "status", "state": "ready", "session_id": session_id, "error": ""})
        assert client.get("/health").json()["sessions"][-1]["transfer_errors"] == session["transfer_errors"]
        assert not session["finished"]
        assert client.post(f"/recordings/{session_id}/phone/retry").status_code == 200
        assert receive(phone, "upload")["url"] == upload["url"]
        response: httpx.Response = client.post(upload["url"], content=archive, headers={"X-Content-SHA256": digest})
        assert response.status_code == 200
        state: dict = client.get("/health").json()
        assert state["active_session_id"] is None
        assert state["sessions"][-1]["complete"]
        assert not state["sessions"][-1]["transfer_errors"]
        assert client.get(state["sessions"][-1]["files"]["phone"]).content == archive


def test_gradio_ui_mounts_one_official_rerun_component(tmp_path: Path) -> None:
    """The public Gradio config exposes one stable Rerun output and capture controls."""
    from iphone_rerun.rrd_app import build_ui
    with live_service(tmp_path, application=build_ui(CaptureControl(tmp_path))) as url, httpx.Client(base_url=url) as client:
        response: httpx.Response = client.get('/config')
        assert response.status_code == 200
        config: dict = response.json()
        viewers: list[dict] = [c for c in config['components'] if c['type'] == 'rerun']
        assert len(viewers) == 1
        assert viewers[0]['props']['elem_id'] == 'capture-viewer'
        assert {'start_capture', 'stop_capture', 'refresh_capture'} <= {d['api_name'] for d in config['dependencies']}


def gradio_call(client: httpx.Client, name: str, values: list, browser: str = "browser") -> list:
    """Call a public Gradio event and wait for its complete SSE result."""
    import json
    response: httpx.Response = client.post(f"/gradio_api/call/{name}", json={"data": values, "session_hash": browser})
    response.raise_for_status()
    result: str = client.get(f"/gradio_api/call/{name}/{response.json()['event_id']}").text
    assert "event: complete" in result, result
    return json.loads(result.split("event: complete\ndata: ", 1)[1].split("\n", 1)[0])


@pytest.mark.parametrize("origin", ["http://localhost:7860", "https://capture.example.test"])
def test_gradio_sources_persist_across_capture_cycles(tmp_path: Path, origin: str) -> None:
    """One component attaches the proxy once; Stop leaves replay selection to the user."""
    from iphone_rerun.rrd_app import build_ui
    archive: bytes = b"RRF2 canonical test recording"
    digest: str = hashlib.sha256(archive).hexdigest()
    with live_service(tmp_path, application=build_ui(CaptureControl(tmp_path))) as url, httpx.Client(base_url=url, timeout=20) as client, connect(url.replace('http', 'ws') + '/control') as phone:
        send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "state": "ready"})
        receive(phone, "sync")
        config: dict = client.get('/config').json()
        viewer_id: int = next(c['id'] for c in config['components'] if c['type'] == 'rerun')
        refresh_outputs: list[int] = next(d['outputs'] for d in config['dependencies'] if d['api_name'] == 'refresh_capture')
        viewer_index: int = refresh_outputs.index(viewer_id)
        initial: list = gradio_call(client, 'refresh_capture', [[], None, None, None, None])
        assert initial[viewer_index] == {'__type__': 'update'}
        gradio_call(client, 'refresh_capture', [[], None, None, None, origin])
        refresh_values: list = [['phone'], None, None, None, origin]
        for cycle in range(2):
            session_id: str = gradio_call(client, 'start_capture', [['phone'], True, False])[0]
            receive(phone, 'start')
            live: list = gradio_call(client, 'refresh_capture', refresh_values)
            expected: list[str] = [f'{origin}/sessions/{session_id}/live-layout.rrd']
            if cycle == 0:
                expected.append(f'rerun+{origin}/proxy')
            assert live[viewer_index] == expected
            assert gradio_call(client, 'refresh_capture', refresh_values)[viewer_index] == {'__type__': 'update'}
            gradio_call(client, 'stop_capture', [])
            receive(phone, 'stop')
            assert gradio_call(client, 'refresh_capture', refresh_values)[viewer_index] == {'__type__': 'update'}
            send(phone, {'type': 'finalized', 'session_id': session_id, 'sha256': digest, 'byte_count': len(archive)})
            upload: dict = receive(phone, 'upload')
            assert client.post(upload['url'], content=archive, headers={'X-Content-SHA256': digest}).status_code == 200
            final: list = gradio_call(client, 'refresh_capture', refresh_values)
            assert final[viewer_index] == {'__type__': 'update'}
            assert gradio_call(client, 'refresh_capture', refresh_values)[viewer_index] == {'__type__': 'update'}
        phone_id: int = next(c['id'] for c in config['components'] if c['props'].get('label') == 'Phones (select one to four)')
        assert 'value' not in final[refresh_outputs.index(phone_id)]
        delete_id: int = next(c['id'] for c in config['components'] if c['props'].get('label') == 'Phone copy')
        assert 'value' not in final[refresh_outputs.index(delete_id)]
        failed_id: str = gradio_call(client, 'start_capture', [['phone'], False, False])[0]
        receive(phone, 'start')
        assert gradio_call(client, 'refresh_capture', refresh_values)[viewer_index] == {'__type__': 'update'}
        send(phone, {'type': 'status', 'session_id': failed_id, 'state': 'error', 'error': 'Archive disk failed'})
        for _ in range(50):
            if client.get('/health').json()['sessions'][-1]['failures']:
                break
            time.sleep(0.01)
        gradio_call(client, 'stop_capture', [])
        receive(phone, 'stop')
        send(phone, {'type': 'status', 'state': 'ready', 'session_id': None, 'error': ''})
        for _ in range(50):
            if not client.get('/health').json()['nodes'][0]['error']:
                break
            time.sleep(0.01)
        failed: list = gradio_call(client, 'refresh_capture', refresh_values)
        assert 'Incomplete capture' in failed[0] and 'Archive disk failed' in failed[0]
        assert next(c['id'] for c in client.get('/config').json()['components'] if c['type'] == 'rerun') == viewer_id


@pytest.mark.asyncio
async def test_delete_reports_command_transport_failure(tmp_path: Path) -> None:
    """A broken phone connection cannot produce a successful deletion request."""
    from fastapi import WebSocket
    from starlette.types import Message
    from iphone_rerun.rrd_control import Phone, Session

    async def receive_frame() -> Message:
        return {"type": "websocket.connect"}

    async def send_frame(message: Message) -> None:
        if message["type"] == "websocket.send":
            raise OSError("phone connection lost")

    phone_socket: WebSocket = WebSocket({"type": "websocket"}, receive_frame, send_frame)
    await phone_socket.accept()
    archive: Path = tmp_path / "phone.rrd"
    archive.write_bytes(b"verified fixture")
    control: CaptureControl = CaptureControl(tmp_path)
    control.phones["phone"] = Phone("phone", "Phone", socket=phone_socket)
    control.sessions["capture"] = Session("capture", ["phone"], True, False, files={"phone": str(archive)})
    transport: httpx.ASGITransport = httpx.ASGITransport(app=create_app(tmp_path, control=control))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response: httpx.Response = await client.post("/recordings/capture/phone/delete-phone")
        assert response.status_code == 409
        assert archive.read_bytes() == b"verified fixture"


def test_start_explains_offline_phone_and_clears_after_reconnect(tmp_path: Path) -> None:
    """Selected disconnected phones have actionable feedback beside Start."""
    from iphone_rerun.rrd_app import build_ui
    with live_service(tmp_path, application=build_ui(CaptureControl(tmp_path))) as url, httpx.Client(base_url=url, timeout=20) as client:
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "name": "Test phone", "state": "ready"})
            receive(phone, "sync")
        for _ in range(50):
            if not client.get("/health").json()["nodes"][0]["connected"]:
                break
            time.sleep(0.01)
        config: dict = client.get("/config").json()
        hint_id: int = next(c["id"] for c in config["components"] if c["props"].get("elem_id") == "capture-readiness")
        outputs: list[int] = next(d["outputs"] for d in config["dependencies"] if d["api_name"] == "refresh_capture")
        gradio_call(client, "refresh_capture", [[], None, None, None, "http://localhost:7860"])
        response: list = gradio_call(client, "refresh_capture", [["phone"], None, None, None, "http://localhost:7860"])
        assert "offline" in response[outputs.index(hint_id)].lower()
        assert "Test phone" in response[outputs.index(hint_id)]
        assert "open" in response[outputs.index(hint_id)].lower()
        with connect(url.replace("http", "ws") + "/control") as phone:
            send(phone, {"type": "hello", "protocol": 1, "node_id": "phone", "name": "Test phone", "state": "ready"})
            receive(phone, "sync")
            response = gradio_call(client, "refresh_capture", [["phone"], None, None, None, "http://localhost:7860"])
            assert "ready" in response[outputs.index(hint_id)].lower()
            assert "offline" not in response[outputs.index(hint_id)].lower()
