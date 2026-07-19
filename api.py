"""FastAPI live UI/API for SREAgent telemetry and model alerts."""
from pathlib import Path
import json
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI(title="SREAgent Live Monitor")
SPOOL = Path("data/stream/live-dynatrace.jsonl")
ALERTS = Path("data/stream/alerts.jsonl")

def read_jsonl(path: Path, limit: int = 100):
    if not path.exists(): return []
    lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    return [json.loads(x) for x in lines if x.strip()]

@app.get("/health")
def health(): return {"status": "ok", "spool_records": len(read_jsonl(SPOOL, 1)), "alert_records": len(read_jsonl(ALERTS, 1))}

@app.get("/api/metrics")
def metrics(): return read_jsonl(SPOOL)

@app.get("/api/alerts")
def alerts(): return read_jsonl(ALERTS)

@app.get("/", response_class=HTMLResponse)
def ui():
    return """<!doctype html><html><head><title>SREAgent</title><style>body{font:16px sans-serif;background:#111;color:#eee;padding:2rem}pre{white-space:pre-wrap;background:#222;padding:1rem}</style></head><body><h1>SREAgent live monitor</h1><p id='status'>Loading…</p><h2>Recent alerts</h2><pre id='alerts'></pre><h2>Recent metrics</h2><pre id='metrics'></pre><script>async function refresh(){let h=await fetch('/health').then(r=>r.json());status.textContent=JSON.stringify(h);alerts.textContent=JSON.stringify(await fetch('/api/alerts').then(r=>r.json()),null,2);metrics.textContent=JSON.stringify(await fetch('/api/metrics').then(r=>r.json()),null,2)}refresh();setInterval(refresh,3000)</script></body></html>"""
