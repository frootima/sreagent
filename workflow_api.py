from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent / "src"))

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from sreagent.contracts import (
    AlertEnvelope,
    ChatRequest,
    FeedbackInput,
    RemedyRecordInput,
)
from sreagent.database import Database
from sreagent.service import SREAgentService
from sreagent.telemetry import configure_optional_observability, metrics


database = Database()
service = SREAgentService(database=database)
observability_status: dict[str, bool] = {}
MODEL_STATUS_PATH = Path(os.getenv("MODEL_STATUS_PATH", "data/model/status.json"))
MODEL_PREDICTIONS_PATH = Path(
    os.getenv("MODEL_PREDICTIONS_PATH", "data/model/predictions.jsonl")
)
MODEL_ALERTS_PATH = Path(os.getenv("MODEL_ALERTS_PATH", "data/model/alerts.jsonl"))


def _read_model_status() -> dict[str, Any]:
    if not MODEL_STATUS_PATH.exists():
        return {"status": "starting", "message": "model evaluator has not reported yet"}
    try:
        payload = json.loads(MODEL_STATUS_PATH.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {"status": "invalid"}
    except (OSError, json.JSONDecodeError) as exc:
        return {"status": "invalid", "error": f"{type(exc).__name__}: {exc}"}


def _read_jsonl_tail(path: Path, limit: int) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines: deque[str] = deque(maxlen=limit)
    with path.open(encoding="utf-8") as handle:
        lines.extend(handle)
    records = []
    for line in reversed(lines):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


@asynccontextmanager
async def lifespan(_: FastAPI):
    global observability_status
    last_error: Exception | None = None
    for attempt in range(20):
        try:
            service.initialize()
            last_error = None
            break
        except Exception as exc:
            last_error = exc
            await asyncio.sleep(min(0.5 + attempt * 0.25, 3))
    if last_error:
        raise last_error
    observability_status = configure_optional_observability()
    await service.resume_pending()
    yield
    for task in list(service.tasks):
        task.cancel()


app = FastAPI(
    title="SREAgent",
    version="2.0.0",
    description="LangGraph RCA orchestration with Dynatrace and Remedy MCP agents",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[item.strip() for item in os.getenv("CORS_ORIGINS", "*").split(",")],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Content-Type", "Authorization", "X-Correlation-ID"],
)


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "healthy", "service": "sreagent-workflow-api", "version": "2.0.0"}


@app.get("/ready")
def ready() -> dict[str, Any]:
    try:
        database.fetch_one("SELECT 1 AS ready")
        return {"status": "ready", "database": "connected"}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"database unavailable: {type(exc).__name__}")


@app.get("/api/status")
def platform_status() -> dict[str, Any]:
    status = service.status()
    status["observability"] = observability_status
    model_status = _read_model_status()
    status["model_evaluator"] = {
        key: model_status.get(key)
        for key in (
            "status",
            "source",
            "source_detail",
            "last_poll_at",
            "last_error",
            "hosts_evaluated",
            "prediction_count",
            "alerts_delivered",
            "pending_alert_count",
        )
    }
    return status


@app.get("/api/model/status")
def model_status() -> dict[str, Any]:
    return _read_model_status()


@app.get("/api/model/predictions")
def model_predictions(limit: int = Query(100, ge=1, le=1000)) -> list[dict[str, Any]]:
    return _read_jsonl_tail(MODEL_PREDICTIONS_PATH, limit)


@app.get("/api/model/alerts")
def model_alerts(limit: int = Query(100, ge=1, le=1000)) -> list[dict[str, Any]]:
    return _read_jsonl_tail(MODEL_ALERTS_PATH, limit)


async def _accept(envelope: AlertEnvelope) -> JSONResponse:
    accepted = service.accept_alert(envelope.alert, envelope.source)
    if accepted["status"] == "accepted":
        service.process_in_background(accepted["run_id"])
        return JSONResponse(accepted, status_code=202)
    return JSONResponse(accepted, status_code=200)


@app.post("/api/alerts")
async def ingest_alert(envelope: AlertEnvelope) -> JSONResponse:
    return await _accept(envelope)


@app.post("/webhooks/alert")
async def webhook_alert(envelope: AlertEnvelope) -> JSONResponse:
    return await _accept(envelope)


@app.post("/webhooks/email")
async def email_alert(payload: dict[str, Any]) -> JSONResponse:
    alert = {
        "title": payload.get("subject") or payload.get("title") or "Email alert",
        "description": payload.get("body") or payload.get("description") or "Email webhook alert",
        "service": payload.get("service") or payload.get("application") or "email-source",
        "host": payload.get("host"),
        "severity": payload.get("severity", "MEDIUM"),
        "timestamp": payload.get("timestamp"),
        "email_metadata": {
            "sender": payload.get("sender"),
            "message_id": payload.get("message_id"),
        },
    }
    return await _accept(AlertEnvelope(source="email", alert=alert))


@app.get("/api/incidents")
def incidents(limit: int = Query(50, ge=1, le=200)) -> list[dict[str, Any]]:
    return database.list_incidents(limit)


@app.get("/api/incidents/{incident_id}")
def incident_detail(incident_id: str) -> dict[str, Any]:
    incident = database.get_incident(incident_id)
    if not incident:
        raise HTTPException(status_code=404, detail="incident not found")
    runs = database.fetch_all(
        "SELECT * FROM workflow_runs WHERE incident_id=? ORDER BY started_at DESC",
        (incident_id,),
    )
    incident["runs"] = runs
    return incident


@app.patch("/api/incidents/{incident_id}/status")
def update_incident_status(incident_id: str, payload: dict[str, str]) -> dict[str, Any]:
    status = payload.get("status", "")
    if status not in {"open", "acknowledged", "resolved", "closed"}:
        raise HTTPException(status_code=422, detail="invalid incident status")
    if not database.get_incident(incident_id):
        raise HTTPException(status_code=404, detail="incident not found")
    from sreagent.contracts import utc_now

    database.execute(
        "UPDATE incidents SET status=?,updated_at=? WHERE id=?",
        (status, utc_now(), incident_id),
    )
    return database.get_incident(incident_id) or {}


@app.get("/api/workflows")
def workflows(limit: int = Query(30, ge=1, le=200)) -> list[dict[str, Any]]:
    return database.list_runs(limit)


@app.get("/api/workflows/definition")
def workflow_definition() -> dict[str, Any]:
    return {
        "nodes": [
            {"id": "validate_alert", "label": "Validate & Guardrails", "agent": "platform"},
            {"id": "remedy_agent", "label": "Remedy: last 24h", "agent": "remedy"},
            {"id": "dynatrace_agent", "label": "Dynatrace Evidence", "agent": "dynatrace"},
            {"id": "historical_rag", "label": "Historical Incident RAG", "agent": "memory"},
            {"id": "llm_summary", "label": "Evidence-only RCA", "agent": "llm"},
            {"id": "persist_incident", "label": "Persist Episode", "agent": "platform"},
        ],
        "edges": [
            ["validate_alert", "remedy_agent"],
            ["remedy_agent", "dynatrace_agent"],
            ["dynatrace_agent", "historical_rag"],
            ["historical_rag", "llm_summary"],
            ["llm_summary", "persist_incident"],
        ],
    }


@app.get("/api/workflows/{run_id}")
def workflow_detail(run_id: str) -> dict[str, Any]:
    run = database.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="workflow run not found")
    run["events"] = database.list_events(run_id)
    return run


@app.get("/api/workflows/{run_id}/events")
def workflow_events(run_id: str) -> list[dict[str, Any]]:
    if not database.get_run(run_id):
        raise HTTPException(status_code=404, detail="workflow run not found")
    return database.list_events(run_id)


@app.get("/api/events")
async def live_events(request: Request) -> StreamingResponse:
    queue = service.event_bus.subscribe()

    async def stream():
        try:
            yield "event: connected\ndata: {}\n\n"
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    yield "event: workflow\ndata: " + json.dumps(event, default=str) + "\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            service.event_bus.unsubscribe(queue)

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/api/chat")
async def chat(body: ChatRequest) -> dict[str, Any]:
    return await service.chat(body.question, body.session_id, body.incident_id)


@app.post("/chat")
async def chat_compat(body: ChatRequest) -> dict[str, Any]:
    return await service.chat(body.question, body.session_id, body.incident_id)


@app.get("/api/chat/sessions")
def chat_sessions(limit: int = Query(30, ge=1, le=100)) -> list[dict[str, Any]]:
    return database.list_sessions(limit)


@app.get("/api/chat/sessions/{session_id}/messages")
def chat_messages(session_id: str) -> list[dict[str, Any]]:
    return database.list_messages(session_id, limit=200)


@app.get("/api/memories/{session_id}")
def memories(session_id: str) -> dict[str, Any]:
    return {
        "short_term": database.list_messages(session_id, limit=12),
        "long_term": database.list_memories(session_id, "long_term", limit=20),
        "episodic": database.list_memories(memory_type="episodic", limit=20),
    }


@app.get("/api/remedy/records")
def remedy_records(
    hours: int = Query(24, ge=1, le=2160),
    service_name: str = "",
    record_type: str = "",
) -> list[dict[str, Any]]:
    return database.list_remedy_records(hours, service_name, record_type)


@app.post("/api/remedy/records", status_code=201)
def create_remedy_record(record: RemedyRecordInput) -> dict[str, Any]:
    return database.create_remedy_record(record.model_dump())


@app.post("/api/feedback/{target_id}", status_code=201)
def feedback(target_id: str, body: FeedbackInput) -> dict[str, Any]:
    import uuid
    from sreagent.contracts import utc_now

    feedback_id = "FDB-" + uuid.uuid4().hex[:12].upper()
    database.execute(
        "INSERT INTO feedback(id,target_id,rating,comment,created_at) VALUES(?,?,?,?,?)",
        (feedback_id, target_id, body.rating, body.comment, utc_now()),
    )
    return {"id": feedback_id, "status": "recorded"}


@app.get("/metrics", response_class=PlainTextResponse)
def prometheus_metrics() -> str:
    return metrics.prometheus()


FRONTEND_DIST = Path(__file__).parent / "frontend" / "dist"
if FRONTEND_DIST.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def frontend(path: str):
    candidate = FRONTEND_DIST / path
    if path and candidate.is_file():
        return FileResponse(candidate)
    index = FRONTEND_DIST / "index.html"
    if index.exists():
        return FileResponse(index)
    return JSONResponse(
        {
            "service": "SREAgent",
            "message": "Frontend has not been built. API documentation is at /docs.",
        }
    )
