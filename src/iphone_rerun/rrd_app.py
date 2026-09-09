"""Phone RRD control UI with one self-hosted Rerun viewer."""

import asyncio
import os
import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import rerun as rr
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from starlette.background import BackgroundTask

from iphone_rerun.discovery import ServiceAdvertiser
from iphone_rerun.rrd_control import CaptureControl, create_app

PAGE: str = r'''<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><title>iPhone Rerun</title>
<style>body{margin:0;background:#101318;color:#e9edf4;font:15px system-ui}main{padding:20px;max-width:1400px;margin:auto}h1{font-size:24px;margin:0 0 6px}p{color:#aeb9c9}.row{display:flex;gap:18px;align-items:center;flex-wrap:wrap;margin:16px 0}button{background:#f05a16;border:0;color:white;padding:12px 24px;border-radius:7px;font:inherit;cursor:pointer}button:disabled{opacity:.4;cursor:default}table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:10px;border-bottom:1px solid #313945}th{color:#aeb9c9;font-weight:500}.metric{font-size:23px}#error{color:#ff9990;white-space:pre-wrap}iframe{width:100%;height:68vh;min-height:430px;border:1px solid #313945;border-radius:8px}a{color:#9bc7ff}#downloads a{margin-right:20px}input{accent-color:#f05a16}</style></head><body><main>
<h1>iPhone Rerun</h1><p>One local RRD per phone. Optional live preview. The phone keeps its recording after download.</p>
<div class="row"><span id="phase">Waiting for phones</span></div>
<table><thead><tr><th>Use</th><th>Phone</th><th>State</th><th>Clock</th></tr></thead><tbody id="phones"></tbody></table>
<div class="row"><label><input id="preview" type="checkbox" checked> Live preview</label><label><input id="confidence" type="checkbox"> Include confidence</label><button id="start" disabled>Start capture</button><button id="stop" disabled>Stop capture</button></div>
<p>Bandwidth, drops, archive size, and errors are retained in the viewer’s Recording statistics tab. Settings are fixed for each capture.</p>
<div id="error"></div><div id="retries" class="row"></div><div id="downloads" class="row"></div><iframe id="viewer" title="Unified Rerun viewer" allow="clipboard-read; clipboard-write"></iframe>
</main><script>
const $=id=>document.getElementById(id); const selected=new Set(); let initialized=false,viewerKey='',busy=false,commandError='';
const escape=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function showViewer(key,urls){if(viewerKey===key)return;viewerKey=key;const q=new URLSearchParams({persist:'false'});urls.forEach(u=>q.append('url',u));$('viewer').src='/viewer/?'+q;}
function viewerSource(active,latest,origin){
if(active){
if(active.stopping||!active.preview_enabled)return null;
return {key:'live:'+active.session_id,urls:[origin+'/sessions/'+active.session_id+'/live-layout.rrd','rerun+'+origin+'/proxy']};
}
if(!latest)return null;
return {key:'archive:'+latest.session_id,urls:[origin+'/sessions/'+latest.session_id+'/layout.rrd',...Object.values(latest.files).map(path=>origin+path)]};
}
async function command(path,body){busy=true;try{const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});if(!r.ok)throw new Error((await r.json()).detail);commandError='';$('error').textContent='';}catch(e){commandError=e.message;$('error').textContent=e.message;}finally{busy=false;await refresh();}}
$('start').onclick=()=>command('/sessions/start',{node_ids:[...selected],preview_enabled:$('preview').checked,confidence_enabled:$('confidence').checked});$('stop').onclick=()=>command('/sessions/stop');
async function refresh(){try{const r=await fetch('/health');if(!r.ok)throw new Error('Coordinator unavailable');const s=await r.json();const active=s.sessions.find(x=>x.session_id===s.active_session_id);
if(active){initialized=true;$('preview').checked=active.preview_enabled;$('confidence').checked=active.confidence_enabled;selected.clear();active.node_ids.forEach(id=>selected.add(id));}if(!initialized&&s.nodes.length){s.nodes.slice(0,4).forEach(n=>selected.add(n.node_id));initialized=true;}
$('phones').innerHTML=s.nodes.map(n=>`<tr><td><input type="checkbox" data-node="${escape(n.node_id)}" ${selected.has(n.node_id)?'checked':''} ${active?'disabled':''}></td><td>${escape(n.name)} <small>${escape(n.node_id.slice(0,8))}</small></td><td>${!n.connected?'Offline':!n.synchronized?'Synchronizing':escape(n.state)}</td><td>${n.sync_uncertainty_ms===null?'—':'±'+n.sync_uncertainty_ms.toFixed(2)+' ms · '+Math.round(n.sync_age_seconds)+'s'}</td></tr>`).join('');
$('phones').querySelectorAll('input').forEach(i=>i.onchange=()=>{i.checked?selected.add(i.dataset.node):selected.delete(i.dataset.node);refresh();});

const ready=selected.size>=1&&selected.size<=4&&[...selected].every(id=>s.nodes.some(n=>n.node_id===id&&n.connected&&n.synchronized&&['ready','stopped'].includes(n.state)));
$('start').disabled=busy||!!active||!ready;$('stop').disabled=busy||!active||active.stopping;$('preview').disabled=!!active;$('confidence').disabled=!!active;
$('phase').textContent=active?(active.stopping?'Stopping / downloading verified archives':'Capturing '+active.node_ids.length+' phone(s)'):(ready?'Ready':'Select one to four ready phones');
const last=[...s.sessions].reverse().find(x=>x.finished);const problem=active||last;const errors=s.nodes.filter(n=>n.error).map(n=>n.name+': '+n.error);if(problem&&Object.keys(problem.failures).length)errors.unshift('INCOMPLETE CAPTURE '+problem.session_id+': '+Object.entries(problem.failures).map(([id,error])=>id+' — '+error).join('; '));if(problem)Object.entries(problem.transfer_errors).forEach(([id,error])=>errors.push('Download '+id+': '+error));if(commandError)errors.unshift(commandError);$('error').textContent=errors.join('\n');
$('retries').innerHTML=problem?Object.keys(problem.transfer_errors).map(id=>`<button data-retry="${escape(id)}">Retry download ${escape(id.slice(0,8))}</button>`).join(''):'';$('retries').querySelectorAll('[data-retry]').forEach(button=>button.onclick=()=>command('/recordings/'+problem.session_id+'/'+button.dataset.retry+'/retry'));
const latest=[...s.sessions].reverse().find(x=>x.finished&&Object.keys(x.files).length);$('downloads').innerHTML=latest?Object.entries(latest.files).map(([id,path])=>`<a href="${escape(path)}" download>Download ${escape(id)} RRD</a> ${latest.phone_deleted.includes(id)?'Phone copy deleted':`<button data-delete="${escape(id)}">Delete phone copy</button>`}`).join(''):'';
if(latest)$('downloads').insertAdjacentHTML('beforeend',`<a href="/sessions/${latest.session_id}/blueprint.rbl" download>Download viewer layout</a>`);
$('downloads').querySelectorAll('[data-delete]').forEach(button=>button.onclick=()=>{if(confirm('Delete this phone copy? The verified Mac recording will remain.'))command('/recordings/'+latest.session_id+'/'+button.dataset.delete+'/delete-phone');});
const source=viewerSource(active,latest,location.origin);if(source)showViewer(source.key,source.urls);
}catch(e){$('error').textContent=e.message;$('start').disabled=true;}}
setInterval(refresh,1000);refresh();
</script></body></html>'''


def build_ui(control: CaptureControl, *, viewer_port: int = 9091, grpc_port: int = 9876) -> FastAPI:
    """Serve controls and proxy local viewer resources through one browser origin."""
    app: FastAPI = create_app(control.recording_dir, control=control)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return PAGE

    async def forward(request: Request, port: int, path: str) -> StreamingResponse:
        client: httpx.AsyncClient = httpx.AsyncClient(timeout=None)
        upstream: httpx.Request = client.build_request(request.method, f"http://127.0.0.1:{port}/{path}", params=request.url.query, headers={key: value for key, value in request.headers.items() if key.lower() not in {"host", "connection", "content-length"}}, content=request.stream())
        try:
            response: httpx.Response = await client.send(upstream, stream=True)
        except BaseException:
            await client.aclose()
            raise

        async def close() -> None:
            await response.aclose()
            await client.aclose()

        return StreamingResponse(response.aiter_raw(), status_code=response.status_code, headers={key: value for key, value in response.headers.items() if key.lower() not in {"transfer-encoding", "connection"}}, background=BackgroundTask(close))

    @app.api_route("/viewer/{path:path}", methods=["GET"])
    async def viewer(request: Request, path: str) -> StreamingResponse:
        return await forward(request, viewer_port, path)

    @app.api_route("/rerun.sdk_comms.v1alpha1.MessageProxyService/{method}", methods=["POST", "OPTIONS"])
    async def proxy(request: Request, method: str) -> StreamingResponse:
        return await forward(request, grpc_port, f"rerun.sdk_comms.v1alpha1.MessageProxyService/{method}")

    return app


class PreviewProxy:
    """Own the SDK's standalone disposable proxy without an empty recording."""

    def __init__(self, port: int = 9876) -> None:
        self.port: int = port
        self.process: asyncio.subprocess.Process | None = None

    async def stop(self) -> None:
        """Close only this coordinator's child process."""
        if self.process is not None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.process.wait(), timeout=5.0)
            except TimeoutError:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await self.process.wait()
        self.process = None

    async def restart(self) -> None:
        """Start each live capture with an empty proxy history."""
        await self.stop()
        executable: Path = Path(sys.executable).parent / "rerun"
        self.process = await asyncio.create_subprocess_exec(str(executable), "--serve-grpc", "--port", str(self.port), "--bind", "0.0.0.0", "--server-memory-limit", "512MiB", start_new_session=True)
        deadline: float = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            if self.process.returncode is not None:
                raise RuntimeError("Rerun preview proxy failed to start")
            try:
                connection: tuple[asyncio.StreamReader, asyncio.StreamWriter] = await asyncio.open_connection("127.0.0.1", self.port)
                connection[1].close()
                await connection[1].wait_closed()
                return
            except OSError:
                await asyncio.sleep(0.05)
        raise RuntimeError("Rerun preview proxy did not become ready")


class CoordinatedServer(uvicorn.Server):
    """Leave process signals to the owner of both HTTP servers."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


async def run() -> None:
    """Host LAN control separately from the loopback-only operator UI."""
    shutdown: asyncio.Event = asyncio.Event()
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, shutdown.set)
    advertiser: ServiceAdvertiser = ServiceAdvertiser(50051)
    proxy: PreviewProxy = PreviewProxy()
    servers: list[CoordinatedServer] = []
    tasks: list[asyncio.Task[None]] = []
    signal_task: asyncio.Task[bool] = asyncio.create_task(shutdown.wait())
    try:
        host: str = await asyncio.to_thread(advertiser.register)
        await proxy.restart()
        control: CaptureControl = CaptureControl(Path("recordings"), f"rerun+http://{host}:9876/proxy", prepare_preview=proxy.restart)
        rr.serve_web_viewer(web_port=9091, open_browser=False)
        servers = [
            CoordinatedServer(uvicorn.Config(create_app(control.recording_dir, control=control, control_only=True), host="0.0.0.0", port=50051, log_level="warning", timeout_graceful_shutdown=5)),
            CoordinatedServer(uvicorn.Config(build_ui(control), host="127.0.0.1", port=7860, log_level="warning", timeout_graceful_shutdown=5)),
        ]
        tasks = [asyncio.create_task(server.serve()) for server in servers]
        await asyncio.wait([*tasks, signal_task], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
        signal_task.cancel()
        await asyncio.gather(signal_task, return_exceptions=True)
        await proxy.stop()
        await asyncio.to_thread(advertiser.unregister)
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)


if __name__ == "__main__":
    asyncio.run(run())
