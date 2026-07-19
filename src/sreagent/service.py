from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from .config import settings
from .database import Database
from .guardrails import validate_question
from .llm import LLMAdapter
from .mcp_client import MCPServiceClient
from .rag import IncidentRetriever
from .telemetry import metrics, span
from .workflow import RCAWorkflow, classify_alert, fingerprint_alert


class EventBus:
    def __init__(self):
        self.subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    async def publish(self, event: dict[str, Any]) -> None:
        dead = []
        for queue in self.subscribers:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                dead.append(queue)
        for queue in dead:
            self.subscribers.discard(queue)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self.subscribers.discard(queue)


class SREAgentService:
    def __init__(
        self,
        database: Database | None = None,
        mcp: MCPServiceClient | None = None,
        llm: LLMAdapter | None = None,
        event_bus: EventBus | None = None,
    ):
        self.database = database or Database()
        self.mcp = mcp or MCPServiceClient()
        self.llm = llm or LLMAdapter()
        self.event_bus = event_bus or EventBus()
        self.retriever = IncidentRetriever(self.database)
        self.workflow = RCAWorkflow(
            self.database, self.mcp, self.llm, self.event_bus.publish
        )
        self.tasks: set[asyncio.Task[Any]] = set()

    def initialize(self) -> None:
        self.database.initialize()
        if settings.remedy_mock and settings.remedy_seed_demo:
            existing = self.database.fetch_one("SELECT id FROM remedy_records LIMIT 1")
            if not existing:
                from .contracts import utc_now

                for record in (
                    {
                        "record_type": "change",
                        "title": "NATS consumer tuning deployment",
                        "status": "implemented",
                        "service": "nats-streaming",
                        "description": "Adjusted consumer batch and acknowledgement settings in the local Remedy mock.",
                        "implemented_at": utc_now(),
                        "metadata": {"environment": "local", "risk": "medium"},
                    },
                    {
                        "record_type": "crq",
                        "title": "Telemetry exporter rollout",
                        "status": "implemented",
                        "service": "nats-streaming",
                        "description": "Enabled multi-branch export, alert, and audit metric processing.",
                        "implemented_at": utc_now(),
                        "metadata": {"environment": "local", "risk": "low"},
                    },
                ):
                    self.database.create_remedy_record(record)

    def accept_alert(self, alert: dict[str, Any], source: str) -> dict[str, Any]:
        severity, service = classify_alert(alert)
        fingerprint = fingerprint_alert(alert, source, settings.dedup_window_minutes)
        incident, created = self.database.create_incident(
            fingerprint, source, severity, service, alert
        )
        if not created:
            metrics.increment("alerts.deduplicated")
            return {
                "status": "deduplicated",
                "incident_id": incident["id"],
                "duplicate_count": incident.get("duplicate_count", 0),
            }
        run = self.database.create_run(incident["id"], source)
        metrics.increment(f"alerts.accepted.{source}")
        return {
            "status": "accepted",
            "incident_id": incident["id"],
            "run_id": run["id"],
            "severity": severity,
            "service": service,
        }

    async def process_run(self, run_id: str) -> dict[str, Any]:
        run = self.database.get_run(run_id)
        if not run:
            raise KeyError(f"workflow run {run_id} not found")
        incident = self.database.get_incident(run["incident_id"])
        if not incident:
            raise KeyError(f"incident {run['incident_id']} not found")
        return await self.workflow.run(
            {
                "alert": incident["alert"],
                "source": incident["source"],
                "incident_id": incident["id"],
                "run_id": run_id,
                "errors": [],
                "status": "running",
            }
        )

    def process_in_background(self, run_id: str) -> None:
        task = asyncio.create_task(self.process_run(run_id))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def resume_pending(self) -> None:
        for run in self.database.list_runs(limit=100):
            if run["status"] in {"queued", "running"}:
                self.process_in_background(run["id"])

    async def chat(
        self,
        question: str,
        session_id: str | None = None,
        incident_id: str | None = None,
    ) -> dict[str, Any]:
        safe_question, warnings = validate_question(question)
        session_id = session_id or "CHAT-" + uuid.uuid4().hex[:12].upper()
        self.database.ensure_session(session_id, safe_question)
        user_message = self.database.add_message(
            session_id,
            "user",
            safe_question,
            {"incident_id": incident_id, "guardrail_warnings": warnings},
        )
        messages = self.database.list_messages(
            session_id, limit=settings.short_memory_messages
        )
        session = self.database.fetch_one(
            "SELECT * FROM chat_sessions WHERE id=?", (session_id,)
        ) or {}
        incident = self.database.get_incident(incident_id) if incident_id else None
        alert_context = (incident or {}).get("alert") or {
            "service": safe_question,
            "description": safe_question,
        }
        with span("chat.evidence", session_id=session_id):
            dynatrace, remedy = await asyncio.gather(
                self.mcp.investigate_dynatrace(alert_context),
                self.mcp.recent_remedy(alert_context, hours=24),
            )
            episodes = self.retriever.retrieve(
                safe_question, alert_context, limit=settings.rag_limit
            )
        answer = self.llm.answer_chat(
            safe_question,
            messages,
            session.get("short_summary", ""),
            episodes,
            dynatrace,
            remedy,
        )
        assistant_message = self.database.add_message(
            session_id,
            "assistant",
            answer,
            {
                "incident_id": incident_id,
                "dynatrace_status": dynatrace.get("status"),
                "remedy_status": remedy.get("status"),
                "episode_ids": [item["incident_id"] for item in episodes],
                "guardrail_warnings": warnings,
            },
        )
        current = self.database.list_messages(session_id, limit=8)
        summary = " | ".join(
            f"{item['role']}: {item['content'][:180]}" for item in current[-6:]
        )[-1800:]
        self.database.update_session_summary(session_id, summary)
        if len(current) >= 8:
            self.database.add_memory(
                "long_term",
                summary,
                session_id=session_id,
                metadata={"message_count": len(current)},
            )
        metrics.increment("chat.completed")
        return {
            "session_id": session_id,
            "message_id": assistant_message["id"],
            "answer": answer,
            "memory": {
                "short_term_messages": len(messages),
                "long_term_summary": bool(session.get("short_summary")),
                "episodic_matches": episodes,
            },
            "evidence": {
                "dynatrace": {
                    "status": dynatrace.get("status"),
                    "mode": dynatrace.get("mode"),
                    "metric_sets": len(dynatrace.get("metrics", [])),
                    "problems": len(dynatrace.get("problems", [])),
                },
                "remedy": {
                    "status": remedy.get("status"),
                    "records": len(remedy.get("records", [])),
                },
            },
            "guardrail_warnings": warnings,
            "user_message_id": user_message["id"],
        }

    def status(self) -> dict[str, Any]:
        incidents = self.database.list_incidents(limit=200)
        runs = self.database.list_runs(limit=200)
        return {
            "status": "ok",
            "storage": "postgresql" if self.database.postgres else "sqlite",
            "incidents": {
                "total": len(incidents),
                "open": len([item for item in incidents if item["status"] == "open"]),
                "investigating": len(
                    [item for item in incidents if item["status"] == "investigating"]
                ),
            },
            "workflows": {
                "total": len(runs),
                "running": len([item for item in runs if item["status"] == "running"]),
                "failed": len([item for item in runs if item["status"] == "failed"]),
            },
            "llm_provider": self.llm.provider,
            "mcp": {
                "dynatrace_url": settings.dynatrace_mcp_url,
                "remedy_url": settings.remedy_mcp_url,
            },
            "metrics": metrics.snapshot(),
        }
