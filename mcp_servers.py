"""HTTP MCP servers for Dynatrace evidence and BMC Remedy-compatible mock data."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent / "src"))

from sreagent.config import settings
from sreagent.database import Database
from sreagent.dynatrace_metrics import (
    model_metric_dql,
    normalize_classic_payload,
    normalize_grail_records,
    parse_metric_map,
)
from sreagent.guardrails import sanitize_text
from sreagent.telemetry import get_logger


logger = get_logger("sreagent.mcp")


class DynatraceGateway:
    def __init__(self):
        self.base_url = os.getenv("DYNATRACE_URL", "").rstrip("/")
        self.platform_url = os.getenv("DYNATRACE_PLATFORM_URL", "").rstrip("/")
        self.account_urn = os.getenv("DYNATRACE_ACCOUNT_URN", "")
        self.api_token = os.getenv("DYNATRACE_API_TOKEN", "")
        self.client_id = os.getenv("DYNATRACE_CLIENT_ID", "")
        self.client_secret = os.getenv("DYNATRACE_CLIENT_SECRET", "")
        self.scope = os.getenv(
            "DYNATRACE_OAUTH_SCOPE",
            "storage:buckets:read storage:metrics:read storage:events:read storage:entities:read",
        )
        self.mock = settings.dynatrace_mock
        self._oauth_token = ""
        self._oauth_expires_at = 0.0

    @property
    def configured(self) -> bool:
        return self.classic_configured or self.grail_configured

    @property
    def classic_configured(self) -> bool:
        return bool(self.base_url and self.api_token)

    @property
    def grail_configured(self) -> bool:
        return bool(
            self.platform_url
            and self.client_id
            and self.client_secret
            and self.account_urn
        )

    def oauth_authorization(self) -> str:
        if not self.grail_configured:
            raise RuntimeError("Dynatrace OAuth client is not configured")
        if self._oauth_token and time.monotonic() < self._oauth_expires_at:
            return "Bearer " + self._oauth_token
        parameters = {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": self.scope,
            "resource": self.account_urn,
        }
        data = urllib.parse.urlencode(parameters).encode()
        request = urllib.request.Request(
            "https://sso.dynatrace.com/sso/oauth2/token",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            body = sanitize_text(exc.read().decode(errors="replace"), 1000)
            raise RuntimeError(f"Dynatrace OAuth HTTP {exc.code}: {body}") from exc
        self._oauth_token = payload["access_token"]
        lifetime = max(60, int(payload.get("expires_in", 300)))
        self._oauth_expires_at = time.monotonic() + lifetime - 30
        return "Bearer " + self._oauth_token

    def authorization(self) -> str:
        if self.api_token:
            return "Api-Token " + self.api_token
        return self.oauth_authorization()

    def get(self, path: str, parameters: dict[str, Any]) -> dict[str, Any]:
        if not self.classic_configured:
            raise RuntimeError("Dynatrace Environment API URL/token are not configured")
        url = f"{self.base_url}{path}?{urllib.parse.urlencode(parameters, doseq=True)}"
        request = urllib.request.Request(
            url,
            headers={"Authorization": self.authorization(), "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            body = sanitize_text(exc.read().decode(errors="replace"), 1000)
            raise RuntimeError(f"Dynatrace HTTP {exc.code}: {body}") from exc

    def _platform_request(
        self,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        parameters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.grail_configured:
            raise RuntimeError(
                "Dynatrace Platform URL, account URN, and OAuth credentials are not configured"
            )
        url = f"{self.platform_url}{path}"
        if parameters:
            url += "?" + urllib.parse.urlencode(parameters)
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": self.oauth_authorization(),
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method="POST" if body is not None else "GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            response_body = sanitize_text(exc.read().decode(errors="replace"), 1200)
            raise RuntimeError(
                f"Dynatrace Platform HTTP {exc.code}: {response_body}"
            ) from exc

    def query_dql(self, query: str) -> dict[str, Any]:
        """Execute a read-only DQL query and poll until the result is ready."""
        submitted = self._platform_request(
            "/platform/storage/query/v1/query:execute", body={"query": query}
        )
        if submitted.get("state") == "SUCCEEDED" and submitted.get("result") is not None:
            return submitted["result"]
        request_token = submitted.get("requestToken")
        if not request_token:
            raise RuntimeError(
                "Dynatrace DQL query did not return a request token: "
                + sanitize_text(json.dumps(submitted), 800)
            )
        for _ in range(60):
            polled = self._platform_request(
                "/platform/storage/query/v1/query:poll",
                parameters={"request-token": request_token},
            )
            state = polled.get("state")
            if state == "SUCCEEDED":
                return polled.get("result", {})
            if state in {"FAILED", "CANCELLED"}:
                raise RuntimeError(
                    "Dynatrace DQL query failed: "
                    + sanitize_text(json.dumps(polled), 1200)
                )
            time.sleep(0.25)
        raise RuntimeError("Dynatrace DQL query timed out after 15 seconds")

    def mock_metrics(self, entity: str, selectors: list[str]) -> list[dict[str, Any]]:
        now = datetime.now(timezone.utc).isoformat()
        return [
            {
                "metricId": selector,
                "data": [{"dimensions": [entity or "mock-entity"], "timestamps": [now], "values": [None]}],
                "notice": "mock mode: no value fabricated",
            }
            for selector in selectors
        ]


def build_dynatrace_server(host: str | None = None, port: int | None = None):
    from fastmcp import FastMCP

    gateway = DynatraceGateway()
    server = FastMCP("sreagent-dynatrace")

    grail_metrics = {
        "builtin:host.cpu.usage": ("dt.host.cpu.usage", "dt.entity.host"),
        "builtin:host.mem.usage": ("dt.host.memory.usage", "dt.entity.host"),
        "builtin:service.response.time": (
            "dt.service.request.response_time",
            "dt.entity.service",
        ),
        "nats.pending.bytes": ("nats.pending.bytes", ""),
        "nats.throughput": ("nats.throughput", ""),
        "sreagent.nats.cpu": ("sreagent.nats.cpu", "host"),
        "sreagent.nats.memory": ("sreagent.nats.memory", "host"),
        "sreagent.nats.rtt": ("sreagent.nats.rtt", "host"),
        "sreagent.nats.pending_bytes": ("sreagent.nats.pending_bytes", "host"),
        "sreagent.nats.throughput": ("sreagent.nats.throughput", "host"),
    }

    @server.tool()
    def query_metrics(
        entity: str,
        metric_selectors: list[str],
        window_minutes: int = 30,
    ) -> dict[str, Any]:
        """Read Dynatrace Metrics v2 for an entity and bounded time window."""
        selectors = [sanitize_text(item, 300) for item in metric_selectors[:8]]
        if gateway.mock:
            return {
                "status": "ok",
                "source": "dynatrace",
                "mode": "mock",
                "entity": entity,
                "metrics": gateway.mock_metrics(entity, selectors),
            }
        try:
            if gateway.grail_configured:
                metrics = []
                metric_errors = []
                bounded_window = max(1, min(window_minutes, 1440))
                for selector in selectors:
                    mapped = grail_metrics.get(selector)
                    if not mapped:
                        metric_errors.append(
                            {
                                "metricId": selector,
                                "error": "No safe Classic-to-Grail metric mapping is configured",
                            }
                        )
                        continue
                    metric_key, dimension = mapped
                    query = (
                        f"timeseries value = avg({metric_key}), "
                        f"from:now()-{bounded_window}m, interval:1m"
                    )
                    if dimension:
                        query += f", by:{{{dimension}}}"
                        query += f" | fieldsAdd entity.name = entityName({dimension})"
                    query += " | limit 25"
                    try:
                        result = gateway.query_dql(query)
                        metrics.append(
                            {
                                "metricId": selector,
                                "grailMetric": metric_key,
                                "requestedEntity": entity,
                                "data": result.get("records", []),
                                "types": result.get("types", []),
                            }
                        )
                    except Exception as exc:
                        metric_errors.append(
                            {
                                "metricId": selector,
                                "error": sanitize_text(str(exc), 800),
                            }
                        )
                return {
                    "status": "ok" if metrics else "error",
                    "source": "dynatrace",
                    "mode": "live-grail",
                    "entity": entity,
                    "metrics": metrics,
                    "metricErrors": metric_errors,
                }
            metrics = []
            for selector in selectors:
                parameters: dict[str, Any] = {
                    "metricSelector": selector,
                    "from": f"now-{max(1, min(window_minutes, 1440))}m",
                    "resolution": "1m",
                }
                if entity:
                    parameters["entitySelector"] = f'entityName.equals("{sanitize_text(entity, 180)}")'
                metrics.append(gateway.get("/api/v2/metrics/query", parameters))
            return {
                "status": "ok",
                "source": "dynatrace",
                "mode": "live",
                "entity": entity,
                "metrics": metrics,
            }
        except Exception as exc:
            return {
                "status": "error",
                "source": "dynatrace",
                "mode": "live",
                "metrics": [],
                "error": sanitize_text(str(exc), 1200),
            }

    @server.tool()
    def query_model_metrics(
        metric_map: dict[str, str],
        window_minutes: int = 45,
        host_dimension: str = "host",
    ) -> dict[str, Any]:
        """Return normalized one-minute Dynatrace points for ML inference."""
        try:
            configured_map = parse_metric_map(json.dumps(metric_map))
            dimension = sanitize_text(host_dimension, 120).strip() or "host"
            bounded_window = max(6, min(int(window_minutes), 1440))
            points: list[dict[str, Any]] = []
            metric_errors: list[dict[str, str]] = []
            query_mode = os.getenv("DYNATRACE_MODEL_QUERY_MODE", "auto").lower()
            if query_mode not in {"auto", "grail", "classic"}:
                raise ValueError(
                    "DYNATRACE_MODEL_QUERY_MODE must be auto, grail, or classic"
                )
            use_classic = query_mode == "classic" or (
                query_mode == "auto" and gateway.classic_configured
            )
            if use_classic:
                if not gateway.classic_configured:
                    raise RuntimeError(
                        "Classic model queries require DYNATRACE_URL and DYNATRACE_API_TOKEN"
                    )
                for alias, metric_key in configured_map.items():
                    try:
                        payload = gateway.get(
                            "/api/v2/metrics/query",
                            {
                                "metricSelector": metric_key,
                                "from": f"now-{bounded_window}m",
                                "to": "now",
                                "resolution": "1m",
                            },
                        )
                        points.extend(
                            normalize_classic_payload(
                                alias, payload, host_dimension=dimension
                            )
                        )
                    except Exception as exc:
                        metric_errors.append(
                            {
                                "metric": alias,
                                "error": sanitize_text(str(exc), 800),
                            }
                        )
                mode = "live-classic"
            else:
                if not gateway.grail_configured:
                    raise RuntimeError(
                        "Grail model queries require Dynatrace Platform OAuth configuration"
                    )
                for alias, metric_key in configured_map.items():
                    try:
                        result = gateway.query_dql(
                            model_metric_dql(
                                metric_key, bounded_window, host_dimension=dimension
                            )
                        )
                        points.extend(
                            normalize_grail_records(
                                alias,
                                result.get("records", []),
                                host_dimension=dimension,
                            )
                        )
                    except Exception as exc:
                        metric_errors.append(
                            {
                                "metric": alias,
                                "error": sanitize_text(str(exc), 800),
                            }
                        )
                mode = "live-grail"
            points.sort(key=lambda item: (item["timestamp"], item["host"], item["metric"]))
            return {
                "status": "ok" if points else "empty",
                "source": "dynatrace",
                "mode": mode,
                "metricMap": configured_map,
                "windowMinutes": bounded_window,
                "points": points,
                "pointCount": len(points),
                "metricErrors": metric_errors,
            }
        except Exception as exc:
            return {
                "status": "error",
                "source": "dynatrace",
                "mode": "live",
                "points": [],
                "pointCount": 0,
                "error": sanitize_text(str(exc), 1200),
            }

    @server.tool()
    def get_problems(entity: str = "", hours: int = 24) -> dict[str, Any]:
        """Read Dynatrace problems from the last N hours for optional entity evidence."""
        if gateway.mock:
            return {
                "status": "ok",
                "source": "dynatrace",
                "mode": "mock",
                "problems": [],
            }
        try:
            if gateway.grail_configured:
                bounded_hours = max(1, min(hours, 168))
                query = (
                    "fetch dt.davis.problems, "
                    f"from:now()-{bounded_hours}h, to:now()"
                    " | sort timestamp desc | limit 100"
                )
                result = gateway.query_dql(query)
                records = result.get("records", [])
                return {
                    "status": "ok",
                    "source": "dynatrace",
                    "mode": "live-grail",
                    "requestedEntity": entity,
                    "problems": records,
                    "totalCount": len(records),
                }
            parameters: dict[str, Any] = {
                "from": f"now-{max(1, min(hours, 168))}h",
                "pageSize": 100,
            }
            if entity:
                parameters["entitySelector"] = f'entityName.equals("{sanitize_text(entity, 180)}")'
            payload = gateway.get("/api/v2/problems", parameters)
            return {
                "status": "ok",
                "source": "dynatrace",
                "mode": "live",
                "problems": payload.get("problems", []),
                "totalCount": payload.get("totalCount", 0),
            }
        except Exception as exc:
            return {
                "status": "error",
                "source": "dynatrace",
                "mode": "live",
                "problems": [],
                "error": sanitize_text(str(exc), 1200),
            }

    @server.tool()
    def get_entity(entity_id: str) -> dict[str, Any]:
        """Read a single Dynatrace entity by ID."""
        if gateway.mock:
            return {"status": "ok", "mode": "mock", "entity": {"entityId": entity_id}}
        try:
            payload = gateway.get(
                f"/api/v2/entities/{urllib.parse.quote(entity_id, safe='')}", {}
            )
            return {"status": "ok", "mode": "live", "entity": payload}
        except Exception as exc:
            return {"status": "error", "entity": {}, "error": sanitize_text(str(exc), 1200)}

    @server.tool()
    def query_dql(query: str) -> dict[str, Any]:
        """Execute a bounded read-only DQL query against Dynatrace Grail."""
        safe_query = sanitize_text(query, 6000).strip()
        first_command = safe_query.split(maxsplit=1)[0].lower() if safe_query else ""
        if first_command not in {"fetch", "timeseries"} or ";" in safe_query:
            return {
                "status": "rejected",
                "source": "dynatrace",
                "error": "Only one read-only DQL fetch or timeseries query is allowed",
            }
        try:
            result = gateway.query_dql(safe_query)
            return {
                "status": "ok",
                "source": "dynatrace",
                "mode": "live-grail",
                "records": result.get("records", []),
                "types": result.get("types", []),
                "metadata": result.get("metadata", {}),
            }
        except Exception as exc:
            return {
                "status": "error",
                "source": "dynatrace",
                "mode": "live-grail",
                "records": [],
                "error": sanitize_text(str(exc), 1200),
            }

    return server


def build_remedy_server(
    database: Database | None = None,
    host: str | None = None,
    port: int | None = None,
):
    from fastmcp import FastMCP

    db = database or Database()
    db.initialize()
    server = FastMCP("sreagent-remedy")

    @server.tool()
    def list_recent_records(
        hours: int = 24,
        service: str = "",
        record_type: str = "",
    ) -> dict[str, Any]:
        """Read mock Remedy incidents, changes, CRQs, work orders, and tasks."""
        records = db.list_remedy_records(
            hours=max(1, min(hours, 24 * 90)),
            service=sanitize_text(service, 160),
            record_type=sanitize_text(record_type, 40),
        )
        return {
            "status": "ok",
            "source": "remedy-mcp",
            "mode": "mock-database",
            "window_hours": hours,
            "records": records,
        }

    @server.tool()
    def get_record(record_id: str) -> dict[str, Any]:
        """Read one Remedy-compatible record by ID."""
        record = db.fetch_one("SELECT * FROM remedy_records WHERE id=?", (record_id,))
        return {"status": "ok" if record else "not_found", "record": record or {}}

    @server.tool()
    def remedy_summary(hours: int = 24, service: str = "") -> dict[str, Any]:
        """Summarize recent Remedy-compatible records by type and status."""
        records = db.list_remedy_records(hours=hours, service=service)
        by_type: dict[str, int] = {}
        by_status: dict[str, int] = {}
        for record in records:
            by_type[record["record_type"]] = by_type.get(record["record_type"], 0) + 1
            by_status[record["status"]] = by_status.get(record["status"], 0) + 1
        return {
            "status": "ok",
            "source": "remedy-mcp",
            "window_hours": hours,
            "counts_by_type": by_type,
            "counts_by_status": by_status,
        }

    return server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["dynatrace", "remedy"])
    parser.add_argument("--transport", choices=["stdio", "http", "sse"], default="http")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    port = args.port or (8002 if args.kind == "dynatrace" else 8003)
    server = (
        build_dynatrace_server(args.host, port)
        if args.kind == "dynatrace"
        else build_remedy_server(host=args.host, port=port)
    )
    if args.transport == "stdio":
        server.run(transport="stdio")
        return
    logger.info("starting %s MCP on %s:%s", args.kind, args.host, port)
    server.run(transport=args.transport, host=args.host, port=port)


if __name__ == "__main__":
    main()
