from __future__ import annotations

import asyncio
import json
from typing import Any

from .config import settings
from .telemetry import metrics, span


def _normalise_result(result: Any) -> dict[str, Any]:
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    content = getattr(result, "content", None)
    if content:
        texts = []
        for item in content:
            text = getattr(item, "text", None)
            if text:
                texts.append(text)
        joined = "\n".join(texts)
        try:
            value = json.loads(joined)
            return value if isinstance(value, dict) else {"result": value}
        except json.JSONDecodeError:
            return {"result": joined}
    if isinstance(result, dict):
        return result
    return {"result": str(result)}


class MCPServiceClient:
    def __init__(
        self,
        dynatrace_url: str | None = None,
        remedy_url: str | None = None,
        timeout: float | None = None,
    ):
        self.dynatrace_url = dynatrace_url or settings.dynatrace_mcp_url
        self.remedy_url = remedy_url or settings.remedy_mcp_url
        self.timeout = timeout or settings.mcp_timeout_seconds

    async def _call(self, url: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from fastmcp import Client

        metrics.increment(f"mcp.{tool}.calls")
        with span("mcp.call", url=url, tool=tool):
            async with Client(url) as client:
                result = await asyncio.wait_for(
                    client.call_tool(tool, arguments), timeout=self.timeout
                )
                return _normalise_result(result)

    async def call_dynatrace(self, tool: str, **arguments: Any) -> dict[str, Any]:
        try:
            return await self._call(self.dynatrace_url, tool, arguments)
        except Exception as exc:
            metrics.increment("mcp.dynatrace.errors")
            return {
                "status": "unavailable",
                "source": "dynatrace-mcp",
                "error": f"{type(exc).__name__}: {exc}",
            }

    async def call_remedy(self, tool: str, **arguments: Any) -> dict[str, Any]:
        try:
            return await self._call(self.remedy_url, tool, arguments)
        except Exception as exc:
            metrics.increment("mcp.remedy.errors")
            return {
                "status": "unavailable",
                "source": "remedy-mcp",
                "error": f"{type(exc).__name__}: {exc}",
                "records": [],
            }

    async def investigate_dynatrace(self, alert: dict[str, Any]) -> dict[str, Any]:
        entity = str(alert.get("entity") or alert.get("host") or alert.get("service") or "")
        metrics_requested = alert.get("metric_selectors")
        if not metrics_requested:
            metric_map = {
                "cpu": "builtin:host.cpu.usage",
                "memory": "builtin:host.mem.usage",
                "rtt": "builtin:service.response.time",
                "pending_bytes": "nats.pending.bytes",
                "throughput": "nats.throughput",
            }
            metric_keys = list((alert.get("metrics") or {}).keys())
            metrics_requested = [metric_map[key] for key in metric_keys if key in metric_map]
            if not metrics_requested:
                metrics_requested = list(metric_map.values())
        metric_result, problem_result = await asyncio.gather(
            self.call_dynatrace(
                "query_metrics",
                entity=entity,
                metric_selectors=metrics_requested[:8],
                window_minutes=30,
            ),
            self.call_dynatrace("get_problems", entity=entity, hours=24),
        )
        return {
            "status": "ok"
            if metric_result.get("status") == "ok" or problem_result.get("status") == "ok"
            else "unavailable",
            "source": "dynatrace-mcp",
            "entity": entity,
            "metrics": metric_result.get("metrics", []),
            "problems": problem_result.get("problems", []),
            "mode": metric_result.get("mode", problem_result.get("mode", "unknown")),
            "errors": [
                result.get("error")
                for result in (metric_result, problem_result)
                if result.get("error")
            ],
        }

    async def recent_remedy(self, alert: dict[str, Any], hours: int = 24) -> dict[str, Any]:
        service = str(alert.get("service") or alert.get("host") or alert.get("entity") or "")
        return await self.call_remedy(
            "list_recent_records", hours=hours, service=service, record_type=""
        )
