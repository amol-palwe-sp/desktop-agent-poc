"""Live monitoring dashboard for the desktop agent.

A small FastAPI app that tails the agent's JSONL run log and serves the
annotated screenshots the agent already writes to disk. Designed to be hit
from a *different* machine (e.g. your laptop pointing at the Windows VM's
IP) so the monitoring browser doesn't appear in the screenshots the agent
sees.

The agent has zero awareness of this server — it just writes log lines and
PNG files; the server reads them.

Start it on a background daemon thread from cli.py:

    from desktop_agent.server import start_in_background
    url = start_in_background(log_file, artifacts_dir, host, port)
"""

from __future__ import annotations

import asyncio
import socket
import threading
from pathlib import Path
from typing import AsyncGenerator

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse


# ── public entrypoint ─────────────────────────────────────────────────────────


def start_in_background(
    *,
    log_file: Path,
    artifacts_dir: Path,
    host: str,
    port: int,
) -> str:
    """Spawn uvicorn on a daemon thread. Returns the dashboard URL.

    The thread dies with the main process — no explicit shutdown needed.
    """
    import uvicorn

    app = _create_app(log_file=log_file, artifacts_dir=artifacts_dir)
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    # Signal handlers can only be installed from the main thread; disable so
    # running uvicorn on a worker thread doesn't raise.
    server.install_signal_handlers = lambda: None  # type: ignore[assignment]

    def _serve() -> None:
        asyncio.run(server.serve())

    threading.Thread(target=_serve, name="agent-dashboard", daemon=True).start()

    return f"http://{_display_host(host)}:{port}/"


def _display_host(bind_host: str) -> str:
    """Pick a friendly host to display to the user.

    If bound to 0.0.0.0/::, show the LAN IP so external clients can reach it.
    Otherwise show what was passed in.
    """
    if bind_host in {"0.0.0.0", "::", ""}:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                # Connecting a UDP socket doesn't actually send packets — it
                # just picks the outbound interface, which is what we want.
                sock.connect(("8.8.8.8", 80))
                return sock.getsockname()[0]
            finally:
                sock.close()
        except OSError:
            return "localhost"
    return bind_host


# ── FastAPI app ───────────────────────────────────────────────────────────────


def _create_app(*, log_file: Path, artifacts_dir: Path) -> FastAPI:
    app = FastAPI(title="Desktop Agent Monitor", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(_DASHBOARD_HTML)

    @app.get("/api/stream")
    async def stream() -> StreamingResponse:
        return StreamingResponse(_tail_jsonl(log_file), media_type="text/event-stream")

    @app.get("/api/artifact/{name}")
    def artifact(name: str) -> Response:
        # Defend against path traversal — accept only a bare filename.
        safe = Path(name).name
        path = artifacts_dir / safe
        if not path.is_file():
            return Response(status_code=404)
        return FileResponse(path, media_type="image/png")

    return app


# ── JSONL tail-follow as SSE ──────────────────────────────────────────────────


async def _tail_jsonl(log_file: Path) -> AsyncGenerator[str, None]:
    """Yield SSE-formatted lines: every JSONL record becomes one `data:` event.

    Handles three cases:
      1. File doesn't exist yet (agent hasn't started writing) → wait for it.
      2. File exists → replay all existing lines first, then follow.
      3. File shrinks (agent started a new run, truncating) → send a synthetic
         `_reset` event so the client can clear its state, then resume tailing.
    """
    poll_sec = 0.4
    last_size = 0

    while True:
        if not log_file.exists():
            await asyncio.sleep(poll_sec)
            continue

        size = log_file.stat().st_size
        if size < last_size:
            # Log was truncated — fresh run. Tell the client to wipe state.
            yield 'data: {"event":"_reset"}\n\n'
            last_size = 0

        if size == last_size:
            await asyncio.sleep(poll_sec)
            continue

        try:
            with log_file.open("r", encoding="utf-8") as fh:
                fh.seek(last_size)
                chunk = fh.read()
        except OSError:
            await asyncio.sleep(poll_sec)
            continue

        last_size = size
        for line in chunk.splitlines():
            line = line.strip()
            if line:
                yield f"data: {line}\n\n"


# ── Dashboard HTML (single file, vanilla JS, no external deps) ───────────────


_DASHBOARD_HTML = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Desktop Agent Monitor</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0f1115;
      --panel: #161922;
      --panel-2: #1d2230;
      --text: #e6e8ee;
      --muted: #8b93a7;
      --accent: #4ea1ff;
      --ok: #2dd4bf;
      --warn: #f59e0b;
      --err: #ef4444;
      --border: #2a2f3e;
    }
    * { box-sizing: border-box; }
    html, body { margin: 0; height: 100%; background: var(--bg); color: var(--text);
                 font: 14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
    header { display: flex; align-items: center; justify-content: space-between;
             padding: 12px 16px; background: var(--panel); border-bottom: 1px solid var(--border); }
    header h1 { margin: 0; font-size: 15px; font-weight: 600; }
    header .goal { color: var(--muted); margin-left: 12px; font-weight: 400; }
    .status-pill { padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
                   background: #2a2f3e; color: var(--muted); }
    .status-pill.running   { background: rgba(78,161,255,0.15); color: var(--accent); }
    .status-pill.completed { background: rgba(45,212,191,0.15); color: var(--ok); }
    .status-pill.error     { background: rgba(239,68,68,0.18);  color: var(--err); }
    .status-pill.max_steps { background: rgba(245,158,11,0.18); color: var(--warn); }

    main { display: grid; grid-template-columns: 1.4fr 1fr; gap: 0;
           height: calc(100vh - 48px); }

    .screen-pane { background: var(--panel); border-right: 1px solid var(--border);
                   display: flex; flex-direction: column; min-width: 0; }
    .screen-pane .toolbar { display: flex; justify-content: space-between; align-items: center;
                            padding: 8px 12px; border-bottom: 1px solid var(--border);
                            font-size: 12px; color: var(--muted); }
    .screen-pane .toolbar button { background: transparent; color: var(--accent);
                                   border: 1px solid var(--border); padding: 3px 10px;
                                   border-radius: 6px; cursor: pointer; font-size: 12px; }
    .screen-pane .toolbar button:hover { background: var(--panel-2); }
    .screen-pane .screen-wrap { flex: 1; overflow: auto; padding: 12px;
                                background: repeating-linear-gradient(
                                    45deg, #0a0c11 0 12px, #0e1116 12px 24px); }
    .screen-pane img { max-width: 100%; height: auto; display: block; margin: 0 auto;
                       border: 1px solid var(--border); border-radius: 6px; }
    .screen-pane .empty { color: var(--muted); padding: 32px; text-align: center; }

    .log-pane { background: var(--panel); display: flex; flex-direction: column; min-width: 0; }
    .log-pane .toolbar { padding: 8px 12px; border-bottom: 1px solid var(--border);
                         color: var(--muted); font-size: 12px;
                         display: flex; justify-content: space-between; align-items: center; }
    .log-pane .toolbar .tokens b { color: var(--text); }
    .log-pane .events { flex: 1; overflow-y: auto; padding: 8px 8px 16px; }

    .step { padding: 10px 12px; border-radius: 8px; margin-bottom: 8px; cursor: pointer;
            background: var(--panel-2); border: 1px solid transparent; }
    .step:hover { border-color: var(--border); }
    .step.active { border-color: var(--accent); }
    .step .step-head { display: flex; justify-content: space-between; gap: 8px;
                       font-size: 12px; color: var(--muted); margin-bottom: 4px; }
    .step .step-head .num { color: var(--text); font-weight: 600; }
    .step .step-head .badge { font-size: 11px; padding: 1px 6px; border-radius: 4px;
                              background: rgba(78,161,255,0.18); color: var(--accent); }
    .step .step-head .badge.err { background: rgba(239,68,68,0.18); color: var(--err); }
    .step .reason { color: var(--text); white-space: pre-wrap; word-break: break-word; }
    .step .meta { display: flex; gap: 12px; font-size: 11px; color: var(--muted); margin-top: 6px; }
    .step .result { font-size: 12px; color: var(--ok); margin-top: 6px; }
    .step .result.err { color: var(--err); }
    .step .raw { display: none; margin-top: 6px; font-size: 11px; color: var(--muted);
                 white-space: pre-wrap; word-break: break-word;
                 background: var(--bg); border: 1px solid var(--border);
                 border-radius: 6px; padding: 8px; max-height: 180px; overflow: auto; }
    .step.expanded .raw { display: block; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Desktop Agent Monitor <span id="goal" class="goal">(waiting for a run...)</span></h1>
    </div>
    <span id="status" class="status-pill">idle</span>
  </header>

  <main>
    <section class="screen-pane">
      <div class="toolbar">
        <span id="screenLabel">No screenshot yet</span>
        <button id="latestBtn">Jump to latest</button>
      </div>
      <div class="screen-wrap">
        <div id="screenEmpty" class="empty">Waiting for the first step...</div>
        <img id="screenImg" alt="annotated screenshot" style="display:none;" />
      </div>
    </section>

    <section class="log-pane">
      <div class="toolbar">
        <span><span id="stepCount">0</span> steps</span>
        <span class="tokens">tokens: <b id="tokIn">0</b> in / <b id="tokOut">0</b> out</span>
      </div>
      <div id="events" class="events"></div>
    </section>
  </main>

  <script>
    const $ = (id) => document.getElementById(id);
    const eventsEl = $('events');
    const screenImg = $('screenImg');
    const screenEmpty = $('screenEmpty');
    const screenLabel = $('screenLabel');
    const statusEl = $('status');
    const goalEl = $('goal');

    let steps = new Map();   // step# -> { data we accumulate }
    let totalIn = 0, totalOut = 0;
    let activeStep = null;
    let followLatest = true;

    function resetUI() {
      steps.clear();
      totalIn = 0; totalOut = 0;
      activeStep = null;
      followLatest = true;
      eventsEl.innerHTML = '';
      screenImg.src = ''; screenImg.style.display = 'none';
      screenEmpty.style.display = '';
      screenLabel.textContent = 'No screenshot yet';
      $('stepCount').textContent = '0';
      $('tokIn').textContent = '0'; $('tokOut').textContent = '0';
      statusEl.textContent = 'idle';
      statusEl.className = 'status-pill';
      goalEl.textContent = '(waiting for a run...)';
    }

    function setStatus(s) {
      statusEl.textContent = s;
      statusEl.className = 'status-pill ' + s;
    }

    function showScreenshot(stepNum) {
      const fn = `step-${String(stepNum).padStart(3, '0')}-annotated.png`;
      // cache-bust because the artifact file may be overwritten on re-runs
      screenImg.src = `/api/artifact/${fn}?t=${Date.now()}`;
      screenImg.style.display = '';
      screenEmpty.style.display = 'none';
      screenLabel.textContent = `Step ${stepNum} - ${fn}`;
      // visual highlight
      document.querySelectorAll('.step').forEach(el => el.classList.remove('active'));
      const el = document.querySelector(`[data-step="${stepNum}"]`);
      if (el) el.classList.add('active');
      activeStep = stepNum;
    }

    function escapeHtml(s) {
      return String(s).replace(/[&<>"]/g, c =>
        ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
    }

    function describeAction(a) {
      if (!a) return '(no action)';
      const k = a.kind;
      if (k === 'invoke')   return `invoke [${a.target}]`;
      if (k === 'select')   return `select [${a.target}] "${a.text}"`;
      if (k === 'toggle')   return `toggle [${a.target}]`;
      if (k === 'type')     return `type [${a.target}] "${a.text}"${a.submit ? ' +Enter' : ''}`;
      if (k === 'key')      return `key ${a.keys}`;
      if (k === 'click_xy') return `click_xy (${a.x},${a.y})`;
      if (k === 'scroll')   return `scroll ${a.direction} target=${a.target}`;
      if (k === 'done')     return `DONE`;
      if (k === 'error')    return `ERROR`;
      return k || '(unknown)';
    }

    function renderStep(stepNum) {
      const s = steps.get(stepNum);
      if (!s) return;
      let el = document.querySelector(`[data-step="${stepNum}"]`);
      if (!el) {
        el = document.createElement('div');
        el.className = 'step';
        el.dataset.step = stepNum;
        el.addEventListener('click', () => {
          followLatest = false;
          showScreenshot(stepNum);
        });
        el.addEventListener('dblclick', () => el.classList.toggle('expanded'));
        eventsEl.appendChild(el);
      }
      const action = s.action || {};
      const reason = (action.reason || s.modelReply || '').trim();
      const badge = s.error
        ? `<span class="badge err">error</span>`
        : `<span class="badge">${escapeHtml(describeAction(action))}</span>`;
      el.innerHTML = `
        <div class="step-head">
          <span><span class="num">Step ${stepNum}</span></span>
          ${badge}
        </div>
        ${reason ? `<div class="reason">${escapeHtml(reason)}</div>` : ''}
        ${s.result ? `<div class="result ${s.error ? 'err' : ''}">${escapeHtml(s.result)}</div>` : ''}
        <div class="meta">
          ${s.elements != null ? `<span>elements: ${s.elements}</span>` : ''}
          ${s.tokIn  != null   ? `<span>in: ${s.tokIn}</span>`         : ''}
          ${s.tokOut != null   ? `<span>out: ${s.tokOut}</span>`       : ''}
          ${s.duration != null ? `<span>${s.duration}s</span>`         : ''}
          <span style="margin-left:auto;color:var(--muted);">double-click for raw reply</span>
        </div>
        ${s.modelReply ? `<div class="raw">${escapeHtml(s.modelReply)}</div>` : ''}
      `;
    }

    function handleEvent(rec) {
      if (rec.event === '_reset') {
        resetUI();
        return;
      }
      if (rec.event === 'run_start') {
        resetUI();
        goalEl.textContent = '— ' + (rec.goal || '');
        setStatus('running');
        return;
      }
      if (rec.event === 'step') {
        const n = rec.step;
        const s = steps.get(n) || {};
        s.action = rec.action;
        s.modelReply = rec.model_reply;
        s.elements = rec.elements_seen;
        s.tokIn = rec.input_tokens;
        s.tokOut = rec.output_tokens;
        s.duration = rec.duration_sec;
        steps.set(n, s);
        totalIn  += rec.input_tokens  || 0;
        totalOut += rec.output_tokens || 0;
        $('tokIn').textContent  = totalIn;
        $('tokOut').textContent = totalOut;
        $('stepCount').textContent = steps.size;
        renderStep(n);
        if (followLatest) showScreenshot(n);
        if (followLatest) eventsEl.scrollTop = eventsEl.scrollHeight;
        return;
      }
      if (rec.event === 'execute') {
        const s = steps.get(rec.step) || {};
        s.result = rec.result;
        steps.set(rec.step, s);
        renderStep(rec.step);
        return;
      }
      if (rec.event === 'step_error') {
        const s = steps.get(rec.step) || {};
        s.result = `[${rec.phase}] ${rec.error}`;
        s.error = true;
        steps.set(rec.step, s);
        renderStep(rec.step);
        return;
      }
      if (rec.event === 'run_end') {
        setStatus(rec.status || 'completed');
        // append a footer line as a faux-step so it's visible in the log
        const id = 'end';
        let el = document.querySelector(`[data-step="${id}"]`);
        if (!el) {
          el = document.createElement('div');
          el.className = 'step';
          el.dataset.step = id;
          eventsEl.appendChild(el);
        }
        el.innerHTML = `
          <div class="step-head">
            <span class="num">Run finished</span>
            <span class="badge ${rec.status === 'completed' ? '' : 'err'}">${rec.status}</span>
          </div>
          ${rec.final_message ? `<div class="reason">${escapeHtml(rec.final_message)}</div>` : ''}
          <div class="meta">
            <span>steps: ${rec.steps}</span>
            <span>tokens: ${rec.total_input_tokens} in / ${rec.total_output_tokens} out</span>
          </div>
        `;
        if (followLatest) eventsEl.scrollTop = eventsEl.scrollHeight;
        return;
      }
    }

    $('latestBtn').addEventListener('click', () => {
      followLatest = true;
      if (steps.size > 0) {
        const last = Math.max(...steps.keys());
        showScreenshot(last);
      }
      eventsEl.scrollTop = eventsEl.scrollHeight;
    });

    // If the user scrolls up manually, stop auto-following.
    eventsEl.addEventListener('scroll', () => {
      const atBottom = eventsEl.scrollHeight - eventsEl.scrollTop - eventsEl.clientHeight < 20;
      if (!atBottom) followLatest = false;
    });

    function connect() {
      const es = new EventSource('/api/stream');
      es.onmessage = (e) => {
        try { handleEvent(JSON.parse(e.data)); }
        catch (err) { console.warn('bad event', e.data, err); }
      };
      es.onerror = () => {
        // EventSource auto-reconnects; nothing to do but wait.
      };
    }

    connect();
  </script>
</body>
</html>
"""
