from __future__ import annotations

import hashlib
import json
from typing import Any, Awaitable, Callable, TypedDict

from .database import Database
from .guardrails import validate_alert
from .llm import LLMAdapter
from .mcp_client import MCPServiceClient
from .rag import IncidentRetriever
from .telemetry import metrics, span


EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


class RCAState(TypedDict, total=False):
    alert: dict[str, Any]
    source: str
    incident_id: str
    run_id: str
    trace_id: str
    validation_errors: list[str]
    remedy: dict[str, Any]
    dynatrace: dict[str, Any]
    similar_incidents: list[dict[str, Any]]
    summary: str
    rca: dict[str, Any]
    errors: list[str]
    status: str


class RCAWorkflow:
    node_order = [
        "validate_alert",
        "remedy_agent",
        "dynatrace_agent",
        "historical_rag",
        "llm_summary",
        "persist_incident",
    ]

    def __init__(
        self,
        database: Database,
        mcp: MCPServiceClient | None = None,
        llm: LLMAdapter | None = None,
        event_callback: EventCallback | None = None,
    ):
        self.database = database
        self.mcp = mcp or MCPServiceClient()
        self.llm = llm or LLMAdapter()
        self.retriever = IncidentRetriever(database)
        self.event_callback = event_callback
        self.graph = self._build_graph()

    async def _event(
        self,
        state: RCAState,
        node: str,
        status: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        event = self.database.add_event(
            state["run_id"], state["incident_id"], node, status, detail
        )
        self.database.update_run(state["run_id"], node, "running", dict(state))
        if self.event_callback:
            await self.event_callback(event)

    async def validate_node(self, state: RCAState) -> RCAState:
        await self._event(state, "validate_alert", "running", {"source": state["source"]})
        errors = validate_alert(state["alert"])
        await self._event(
            state,
            "validate_alert",
            "failed" if errors else "completed",
            {"errors": errors},
        )
        return {"validation_errors": errors, "errors": errors, "status": "failed" if errors else "running"}

    def route_validation(self, state: RCAState) -> str:
        return "persist_incident" if state.get("validation_errors") else "remedy_agent"

    async def remedy_node(self, state: RCAState) -> RCAState:
        await self._event(state, "remedy_agent", "running", {"window_hours": 24})
        with span("workflow.remedy_agent", incident_id=state["incident_id"]):
            evidence = await self.mcp.recent_remedy(state["alert"], hours=24)
        await self._event(
            state,
            "remedy_agent",
            "completed" if evidence.get("status") == "ok" else "degraded",
            {
                "record_count": len(evidence.get("records", [])),
                "mcp_status": evidence.get("status"),
            },
        )
        return {"remedy": evidence}

    async def dynatrace_node(self, state: RCAState) -> RCAState:
        entity = str(
            state["alert"].get("entity")
            or state["alert"].get("host")
            or state["alert"].get("service")
            or ""
        )
        await self._event(state, "dynatrace_agent", "running", {"entity": entity})
        with span("workflow.dynatrace_agent", incident_id=state["incident_id"]):
            evidence = await self.mcp.investigate_dynatrace(state["alert"])
        await self._event(
            state,
            "dynatrace_agent",
            "completed" if evidence.get("status") == "ok" else "degraded",
            {
                "metric_sets": len(evidence.get("metrics", [])),
                "problems": len(evidence.get("problems", [])),
                "mcp_status": evidence.get("status"),
                "mode": evidence.get("mode"),
            },
        )
        return {"dynatrace": evidence}

    async def rag_node(self, state: RCAState) -> RCAState:
        await self._event(state, "historical_rag", "running")
        query = json.dumps(state["alert"], default=str)
        similar = [
            item
            for item in self.retriever.retrieve(query, state["alert"], limit=6)
            if item["incident_id"] != state["incident_id"]
        ][:5]
        await self._event(
            state,
            "historical_rag",
            "completed",
            {"matches": [item["incident_id"] for item in similar]},
        )
        return {"similar_incidents": similar}

    async def summary_node(self, state: RCAState) -> RCAState:
        await self._event(state, "llm_summary", "running")
        summary = self.llm.summarize_rca(
            state["alert"],
            state.get("remedy", {}),
            state.get("dynatrace", {}),
            state.get("similar_incidents", []),
        )
        evidence_status = {
            "remedy": state.get("remedy", {}).get("status", "skipped"),
            "dynatrace": state.get("dynatrace", {}).get("status", "skipped"),
        }
        rca = {
            "summary": summary,
            "evidence": {
                "remedy": state.get("remedy", {}),
                "dynatrace": state.get("dynatrace", {}),
            },
            "similar_incidents": state.get("similar_incidents", []),
            "evidence_status": evidence_status,
            "citations": [
                "Dynatrace MCP: metrics/query and problems (30m/24h)",
                "Remedy MCP: records implemented/updated in the last 24h",
                *[
                    f"Historical incident {item['incident_id']}"
                    for item in state.get("similar_incidents", [])
                ],
            ],
            "guardrails": [
                "evidence-only synthesis",
                "secrets redacted",
                "no automatic remediation",
                "human confirmation required",
            ],
        }
        await self._event(
            state,
            "llm_summary",
            "completed",
            {"provider": self.llm.provider, "evidence_status": evidence_status},
        )
        return {"summary": summary, "rca": rca}

    async def persist_node(self, state: RCAState) -> RCAState:
        await self._event(state, "persist_incident", "running")
        if state.get("validation_errors"):
            rca = {
                "summary": "Alert rejected by input guardrails.",
                "errors": state["validation_errors"],
                "guardrails": ["invalid input rejected", "no tools executed"],
            }
            incident_status = "rejected"
        else:
            rca = state.get("rca", {"summary": state.get("summary", "No summary")})
            incident_status = "open"
        self.database.complete_incident(state["incident_id"], rca, incident_status)
        self.database.add_memory(
            "episodic",
            rca.get("summary", ""),
            incident_id=state["incident_id"],
            metadata={
                "service": state["alert"].get("service") or state["alert"].get("host"),
                "source": state["source"],
                "status": incident_status,
            },
        )
        await self._event(
            state,
            "persist_incident",
            "completed",
            {"incident_status": incident_status, "storage": "postgresql" if self.database.postgres else "sqlite"},
        )
        final = {**state, "rca": rca, "status": incident_status}
        self.database.update_run(state["run_id"], "completed", "completed", final)
        metrics.increment("workflow.completed")
        return {"rca": rca, "status": incident_status}

    def _build_graph(self):
        from langgraph.graph import END, START, StateGraph

        graph = StateGraph(RCAState)
        graph.add_node("validate_alert", self.validate_node)
        graph.add_node("remedy_agent", self.remedy_node)
        graph.add_node("dynatrace_agent", self.dynatrace_node)
        graph.add_node("historical_rag", self.rag_node)
        graph.add_node("llm_summary", self.summary_node)
        graph.add_node("persist_incident", self.persist_node)
        graph.add_edge(START, "validate_alert")
        graph.add_conditional_edges(
            "validate_alert",
            self.route_validation,
            {
                "remedy_agent": "remedy_agent",
                "persist_incident": "persist_incident",
            },
        )
        graph.add_edge("remedy_agent", "dynatrace_agent")
        graph.add_edge("dynatrace_agent", "historical_rag")
        graph.add_edge("historical_rag", "llm_summary")
        graph.add_edge("llm_summary", "persist_incident")
        graph.add_edge("persist_incident", END)
        return graph.compile()

    async def run(self, initial_state: RCAState) -> RCAState:
        metrics.increment("workflow.started")
        with span("workflow.run", incident_id=initial_state["incident_id"]) as trace_id:
            initial_state["trace_id"] = trace_id
            try:
                return await self.graph.ainvoke(initial_state)
            except Exception as exc:
                metrics.increment("workflow.failed")
                failure = {**initial_state, "status": "failed", "errors": [str(exc)]}
                self.database.update_run(
                    initial_state["run_id"], "failed", "failed", failure
                )
                self.database.complete_incident(
                    initial_state["incident_id"],
                    {
                        "summary": "RCA workflow failed before completion.",
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                    "failed",
                )
                await self._event(
                    initial_state,
                    "workflow",
                    "failed",
                    {"error": f"{type(exc).__name__}: {exc}"},
                )
                raise


def fingerprint_alert(alert: dict[str, Any], source: str, window_minutes: int = 30) -> str:
    from datetime import datetime, timezone

    entity = alert.get("entity") or alert.get("host") or alert.get("service") or "unknown"
    category = (
        alert.get("event_type")
        or alert.get("alert_type")
        or alert.get("title")
        or sorted((alert.get("metrics") or {}).keys())
        or "telemetry"
    )
    raw_timestamp = alert.get("timestamp") or alert.get("start_time")
    try:
        instant = datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        instant = datetime.now(timezone.utc)
    bucket = int(instant.timestamp() // max(60, window_minutes * 60))
    stable = json.dumps(
        # Source is deliberately excluded: the same event received from the
        # model and an email/webhook must correlate to one incident.
        {"entity": entity, "category": category, "bucket": bucket},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(stable.encode()).hexdigest()


def classify_alert(alert: dict[str, Any]) -> tuple[str, str]:
    service = str(alert.get("service") or alert.get("host") or alert.get("entity") or "unknown")
    explicit = str(alert.get("severity") or "").upper()
    if explicit in {"CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"}:
        return explicit, service
    metrics_value = alert.get("metrics") or {}
    def number(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    cpu = number(metrics_value.get("cpu", 0))
    memory = number(metrics_value.get("memory", 0))
    if alert.get("known_pattern_alert") or alert.get("novel_pattern_alert") or cpu >= 90 or memory >= 95:
        return "HIGH", service
    if alert.get("alert") or cpu >= 75 or memory >= 85:
        return "MEDIUM", service
    return "LOW", service
