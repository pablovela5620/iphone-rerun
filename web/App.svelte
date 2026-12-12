<script>
  let state = $state.raw({ nodes: [], sessions: [], active_session_id: null });
  let selected = $state([]);
  let saved = $state('');
  let confidence = $state(true);
  let busy = $state(false);
  let error = $state('');
  let connectionError = $state('');
  let catalog = $state.raw({});
  let active = $derived(state.sessions.find(s => s.session_id === state.active_session_id));
  let ready = $derived(selected.length > 0 && selected.length <= 4 &&
    selected.every(id => state.nodes.some(n => n.node_id === id && n.ready)));

  async function request(path, body) {
    const response = await fetch(path, body && {
      method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body)
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || response.statusText);
    return result;
  }

  async function command(path, body = {}) {
    busy = true;
    error = '';
    try {
      await request(path, body);
      state = await request('/health');
      saved = '';
    } catch (e) { error = e.message; }
    finally { busy = false; }
  }

  function connect(element) {
    let viewer, timer, schemaTimer, disposed = false, current = '', indexed = '';
    async function refresh() {
      try {
        const next = await request('/health');
        connectionError = '';
        if (!busy) state = next;
        if (active) selected = active.node_ids;
        const complete = next.sessions.filter(s => s.complete).map(s => s.session_id).join();
        if (complete !== indexed) {
          indexed = complete;
          catalog = await request('/catalog');
        }
        const session = saved ? state.sessions.find(s => s.session_id === saved) : active;
        if (!session || session.stopping && !saved) return;
        const id = session.session_id;
        const sources = saved ? (catalog[id] ? [catalog[id]] : Object.values(session.files).map(path => new URL(path, location.href).href)) :
          state.nodes.filter(n => session.node_ids.includes(n.node_id) && n.state === 'recording' && n.proxy).map(n => n.proxy);
        if (!sources.length || disposed) return;
        const key = [id, ...sources].join();
        if (key === current) return;
        await viewer.close('all');
        await viewer.open(sources, {navigate:true});
        await viewer.open(new URL(`/sessions/${id}/${saved ? '' : 'live-'}layout.rrd`, location.href).href);
        current = key;
        clearTimeout(schemaTimer);
        schemaTimer = setTimeout(async () => {
          const schema = await viewer.getRecordingSchema().catch(() => null);
          if (schema) console.info("Viewer entities", schema.entities.length, schema.entities.map(e => e.entityPath).join(" "));
        }, 3000);
      } catch (e) { connectionError = e.message; }
      finally { if (!disposed) timer = setTimeout(refresh, 900); }
    }

    async function start() {
      const modulePath = '/npm/index.js';
      const {WebViewer} = await import(/* @vite-ignore */ modulePath);
      if (disposed) return;
      viewer = new WebViewer();
      await viewer.start(null, element, {width:'100%', height:'100%', hideWelcomeScreen:true,
        analytics:'off', theme:'dark', memoryLimit:'512MB', videoDecoder:'prefer_hardware'});
      await refresh();
    }
    start().catch(e => error = e.message);
    return () => { disposed = true; clearTimeout(timer); clearTimeout(schemaTimer); viewer?.stop(); };
  }
</script>

<header>
  <h1>iPhone capture</h1>
  <span>{active ? active.stopping ? 'Transferring' : 'Recording' : 'Standby'}</span>
  <select aria-label="Recording" bind:value={saved}>
    <option value="">Live</option>
    {#each state.sessions.filter(s => s.complete).toReversed() as session (session.session_id)}
      <option value={session.session_id}>{catalog[session.session_id] ? 'Catalog' : 'Replay'} · {session.session_id.slice(0,8)}</option>
    {/each}
  </select>
  <label><input type="checkbox" bind:checked={confidence} disabled={!!active}/> Confidence</label>
  {#if active}
    <button class="stop" disabled={busy || active.stopping} onclick={() => command('/sessions/stop')}>Stop capture</button>
  {:else}
    <button disabled={busy || !ready} onclick={() => command('/sessions/start', {node_ids:selected, confidence_enabled:confidence})}>Start capture</button>
  {/if}
</header>
<section>
  {#each state.nodes as phone (phone.node_id)}
    <label>
      <input type="checkbox" disabled={!!active} value={phone.node_id} bind:group={selected}/>
      <strong>{phone.name}</strong>
      <span class={{ok:phone.connected && phone.synchronized}}>{!phone.connected ? 'Offline' : phone.ready ? 'Ready' : phone.state}</span>
      {#if phone.connected && phone.sync_uncertainty_ms != null}±{phone.sync_uncertainty_ms.toFixed(1)} ms{/if}
      {(phone.archive_bytes/1e6).toFixed(1)} MB
      {phone.error}
    </label>
  {:else}
    Waiting for phones on the local network
  {/each}
</section>
{#if connectionError || error}<aside role="alert">{connectionError || error}</aside>{/if}
{#each state.sessions as session (session.session_id)}
  {#each Object.entries(session.transfer_errors) as [node, reason] (node)}
    <aside>{node} · {reason} <button onclick={() => command(`/recordings/${session.session_id}/${node}/retry`)}>Retry download</button></aside>
  {/each}
  {#if session.session_id === saved}
    <section>
      {#each Object.entries(session.files) as [node, file] (node)}
        <a href={file}>{node}.rrd</a>
        {#if !session.phone_deleted.includes(node)}
          <button onclick={() => confirm(`Delete the verified copy on ${node}?`) && command(`/recordings/${saved}/${node}/delete-phone`)}>Delete phone copy</button>
        {/if}
      {/each}
    </section>
  {/if}
{/each}
<main {@attach connect}></main>

<style>
  :global(body) { color-scheme:dark; background:#000; color:#f5f5f5; font:14px system-ui }
  :global(#app) { display:flex; flex-direction:column; height:100dvh }
  header,section,aside,label { display:flex; align-items:center; flex-wrap:wrap; gap:12px }
  header,section,aside { padding:8px 20px; border-bottom:1px solid #64646440 }
  section { color:#aaa; background:#0e0f10; gap:24px; font:13px ui-monospace,monospace }
  strong { color:white; overflow-wrap:anywhere }
  h1 { font-size:19px; letter-spacing:-.6px; margin:0 }
  header span { margin-right:auto; color:#aaa }
  label { cursor:pointer; min-height:44px; gap:8px }
  input { accent-color:#6cefb4; margin:0 }
  button,select { min-height:44px; padding:0 16px; border:0; border-radius:4px; font:inherit; cursor:pointer }
  button { background:#fafafa; color:black; font-weight:600 }
  button:disabled { opacity:.45; cursor:default }
  .stop { background:#ff6b5e }
  aside { color:#ff6b5e }
  .ok,a { color:#6cefb4 }
  main { flex:1; min-height:320px; overflow:hidden }
</style>
