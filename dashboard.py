"""Live UI and JSON API for the Dynatrace-backed model evaluator."""
from __future__ import annotations

import argparse
import json
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


def read_jsonl_tail(path: Path, limit: int = 100) -> list[dict]:
    if not path.exists():
        return []
    lines: deque[str] = deque(maxlen=max(1, min(limit, 1000)))
    with path.open(encoding="utf-8") as handle:
        lines.extend(handle)
    rows = []
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return list(reversed(rows))


def read_status(path: Path) -> dict:
    if not path.exists():
        return {
            "status": "starting",
            "service": "model-evaluator",
            "message": "Waiting for the evaluator to create its status file",
        }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {"status": "invalid"}
    except (OSError, json.JSONDecodeError) as exc:
        return {"status": "invalid", "error": f"{type(exc).__name__}: {exc}"}


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SREAgent · ML Evaluation Engine</title>
<style>
:root{color-scheme:dark;--bg:#07110f;--panel:#0d1b18;--line:#20342f;--text:#d6e3df;--muted:#728881;--mint:#62efb8;--cyan:#65d7e5;--coral:#ff7a6d;--violet:#a996ff}*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 12% -10%,#14332a 0,transparent 35%),var(--bg);color:var(--text);font:14px Inter,system-ui,sans-serif}.shell{max-width:1450px;margin:auto;padding:28px}.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:24px}.brand{display:flex;gap:13px;align-items:center}.logo{width:42px;height:42px;border:1px solid #3b6759;border-radius:11px;display:grid;place-items:center;color:var(--mint);font-weight:900;background:#10251f}.top h1{font-size:20px;margin:0}.top p{margin:4px 0 0;color:var(--muted);font-size:12px}.badge{border:1px solid var(--line);padding:8px 11px;border-radius:999px;font:11px ui-monospace;color:var(--muted)}.badge.healthy{color:var(--mint);border-color:#2f684f}.badge.degraded,.badge.invalid{color:var(--coral);border-color:#693b36}.badge.waiting,.badge.warming_up,.badge.starting{color:#f3c86f;border-color:#604f2f}.cards{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:14px}.card,.panel{border:1px solid var(--line);background:linear-gradient(145deg,rgba(17,35,30,.96),rgba(8,18,16,.96));border-radius:12px}.card{padding:16px}.card span{color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:.09em}.card strong{display:block;font:25px ui-monospace;margin:10px 0 4px}.card small{color:#597068}.architecture{padding:16px 18px;margin-bottom:14px;display:flex;align-items:center;gap:10px;overflow:auto}.node{white-space:nowrap;border:1px solid #29453c;border-radius:8px;padding:10px 12px;background:#0a1714}.node.active{border-color:#397a61;color:var(--mint)}.arrow{color:#426057}.grid{display:grid;grid-template-columns:minmax(700px,1.45fr) minmax(330px,.55fr);gap:14px}.panel h2{font-size:13px;margin:0}.panel-head{display:flex;justify-content:space-between;align-items:center;padding:16px;border-bottom:1px solid #172a25}.panel-head span{font:10px ui-monospace;color:var(--muted)}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:12px 14px;border-bottom:1px solid #14251f;font-size:11px}th{color:#627a72;font:9px ui-monospace;text-transform:uppercase;letter-spacing:.08em}td code{font-size:10px;color:#a9bbb5}.risk{width:90px;height:6px;background:#172923;border-radius:5px;overflow:hidden}.risk i{display:block;height:100%;background:var(--mint)}.risk.bad i{background:var(--coral)}.flag{font:9px ui-monospace;border:1px solid var(--line);border-radius:99px;padding:4px 7px}.flag.alert{color:var(--coral);border-color:#633832}.flag.ok{color:var(--mint);border-color:#2e614b}.empty{padding:42px;text-align:center;color:var(--muted)}.detail{padding:17px}.detail dl{margin:0;display:grid;grid-template-columns:130px 1fr;gap:11px}.detail dt{color:#60766f;font-size:10px}.detail dd{margin:0;font:10px ui-monospace;overflow-wrap:anywhere}.error{margin-top:16px;padding:12px;border-left:2px solid var(--coral);background:#281512;color:#e5a39b;font:10px ui-monospace;white-space:pre-wrap}.metrics{display:flex;gap:5px;flex-wrap:wrap}.metric{background:#10231e;border:1px solid #203a32;border-radius:5px;padding:3px 6px;font:9px ui-monospace;color:#8fa59e}@media(max-width:1000px){.cards{grid-template-columns:repeat(2,1fr)}.grid{grid-template-columns:1fr}.shell{padding:16px}}
</style></head><body><div class="shell">
<div class="top"><div class="brand"><div class="logo">ML</div><div><h1>Dynatrace ML evaluation engine</h1><p>LightGBM known-pattern risk + Isolation Forest novelty detection</p></div></div><div id="engine" class="badge starting">connecting</div></div>
<div class="cards"><div class="card"><span>Metric source</span><strong id="source">—</strong><small id="mode">—</small></div><div class="card"><span>Hosts evaluated</span><strong id="hosts">0</strong><small id="points">0 points queried</small></div><div class="card"><span>Predictions</span><strong id="predictions">0</strong><small id="lastPoll">No poll yet</small></div><div class="card"><span>Alerts delivered</span><strong id="alerts">0</strong><small id="pending">0 pending</small></div><div class="card"><span>Alert threshold</span><strong id="threshold">—</strong><small>Frozen model configuration</small></div></div>
<div class="panel architecture"><div class="node">NATS metrics</div><span class="arrow">→</span><div class="node">multi-branch exporter</div><span class="arrow">→</span><div class="node active">Dynatrace</div><span class="arrow">→</span><div class="node active">ML evaluator</div><span class="arrow">→</span><div class="node">LangGraph RCA</div></div>
<div class="grid"><section class="panel"><div class="panel-head"><h2>Live predictions</h2><span id="updated">refreshing</span></div><div id="table"></div></section><aside class="panel"><div class="panel-head"><h2>Evaluator state</h2><span>read-only view</span></div><div id="detail" class="detail"></div></aside></div>
</div><script>
const esc=(v)=>String(v??"—").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const ago=(v)=>{if(!v)return"never";const s=Math.max(0,(Date.now()-new Date(v).getTime())/1000);return s<60?`${Math.floor(s)}s ago`:s<3600?`${Math.floor(s/60)}m ago`:`${Math.floor(s/3600)}h ago`};
async function get(path){const r=await fetch(path);if(!r.ok)throw new Error(`${r.status} ${r.statusText}`);return r.json()}
function drawRows(rows){const root=document.getElementById("table");if(!rows.length){root.innerHTML='<div class="empty">Waiting for the first Dynatrace evaluation window.</div>';return}root.innerHTML=`<table><thead><tr><th>Timestamp / host</th><th>Metrics</th><th>Known risk</th><th>Novelty</th><th>Decision</th></tr></thead><tbody>${rows.map(p=>{const risk=Math.round((p.known_risk_probability||0)*100),nov=Math.round((p.novelty_percentile||0)*100);return `<tr><td><code>${esc(p.host)}</code><br><small>${esc(new Date(p.timestamp).toLocaleString())}</small></td><td><div class="metrics">${Object.entries(p.metrics||{}).map(([k,v])=>`<span class="metric">${esc(k)} ${esc(Number(v).toFixed(2))}</span>`).join("")}</div></td><td><div class="risk ${p.known_pattern_alert?'bad':''}"><i style="width:${risk}%"></i></div><small>${risk}%</small></td><td><div class="risk ${p.novel_pattern_alert?'bad':''}"><i style="width:${nov}%"></i></div><small>${nov}%</small></td><td><span class="flag ${p.alert?'alert':'ok'}">${p.alert?'ALERT':'HEALTHY'}</span></td></tr>`}).join("")}</tbody></table>`}
function drawStatus(s){const state=s.status||"unknown",detail=s.source_detail||{};engine.className=`badge ${state}`;engine.textContent=state.replaceAll("_"," ");source.textContent=s.source||"—";mode.textContent=detail.mode||"not connected";hosts.textContent=s.hosts_evaluated||0;points.textContent=`${detail.point_count||0} points queried`;predictions.textContent=s.prediction_count||0;lastPoll.textContent=`polled ${ago(s.last_poll_at)}`;alerts.textContent=s.alerts_delivered||0;pending.textContent=`${s.pending_alert_count||0} pending`;threshold.textContent=s.model?.alert_threshold==null?"—":Number(s.model.alert_threshold).toFixed(3);updated.textContent=`updated ${ago(s.updated_at)}`;detailEl=document.getElementById("detail");detailEl.innerHTML=`<dl><dt>Runtime source</dt><dd>${esc(s.source)}</dd><dt>Dynatrace mode</dt><dd>${esc(detail.mode)}</dd><dt>Window</dt><dd>${esc(s.window_minutes)} minutes</dd><dt>Polling</dt><dd>${esc(s.poll_seconds)} seconds</dd><dt>Model created</dt><dd>${esc(s.model?.created_at)}</dd><dt>Features</dt><dd>${esc(s.model?.feature_count)}</dd><dt>Production validated</dt><dd>${esc(s.model?.summary?.production_validated)}</dd><dt>Metric mapping</dt><dd>${Object.entries(s.metric_map||{}).map(([a,k])=>`${esc(a)} → ${esc(k)}`).join("<br>")}</dd></dl>${s.last_error?`<div class="error">${esc(s.last_error)}</div>`:""}`}
async function refresh(){try{const [s,p]=await Promise.all([get('/api/status'),get('/api/predictions?limit=100')]);drawStatus(s);drawRows(p)}catch(e){engine.className='badge degraded';engine.textContent='UI disconnected';document.getElementById('detail').innerHTML=`<div class="error">${esc(e.message)}</div>`}}
refresh();setInterval(refresh,3000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    status_path = Path("data/model/status.json")
    predictions_path = Path("data/model/predictions.jsonl")
    alerts_path = Path("data/model/alerts.jsonl")

    def _json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/status":
            self._json(read_status(self.status_path))
            return
        if parsed.path in {"/api/predictions", "/api/alerts"}:
            try:
                limit = int(parse_qs(parsed.query).get("limit", ["100"])[0])
            except ValueError:
                self._json({"error": "limit must be an integer"}, 400)
                return
            source = self.predictions_path if parsed.path.endswith("predictions") else self.alerts_path
            self._json(read_jsonl_tail(source, limit))
            return
        if parsed.path == "/health":
            state = read_status(self.status_path)
            self._json(
                {
                    "status": "healthy",
                    "service": "model-ui",
                    "evaluator_status": state.get("status", "unknown"),
                }
            )
            return
        if parsed.path in {"/", "/index.html"}:
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        self._json({"error": "not found"}, 404)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the live ML evaluator dashboard")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--status", type=Path, default=Handler.status_path)
    parser.add_argument("--predictions", type=Path, default=Handler.predictions_path)
    parser.add_argument("--alerts", type=Path, default=Handler.alerts_path)
    args = parser.parse_args()
    Handler.status_path = args.status
    Handler.predictions_path = args.predictions
    Handler.alerts_path = args.alerts
    print(f"model UI listening on http://{args.host}:{args.port}", flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
