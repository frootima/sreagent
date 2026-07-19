"""Evaluate the frozen hybrid model against metrics read back from Dynatrace."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent / "src"))

from sreagent.dynatrace_metrics import parse_metric_map
from sreagent.features import build_features
from sreagent.guardrails import sanitize_text
from sreagent.mcp_client import MCPServiceClient
from sreagent.model import load_bundle, score_bundle


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_value(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, np.generic):
        return value.item()
    if pd.isna(value):
        return None
    return value


def points_to_table(points: list[dict[str, Any]]) -> pd.DataFrame:
    rows = []
    for point in points:
        try:
            value = float(point["value"])
        except (KeyError, TypeError, ValueError):
            continue
        timestamp = pd.to_datetime(point.get("timestamp"), utc=True, errors="coerce")
        if pd.isna(timestamp):
            continue
        rows.append(
            {
                "timestamp": timestamp.floor("min"),
                "host": str(point.get("host") or "global"),
                "metric": str(point.get("metric") or "unknown"),
                "value": value,
            }
        )
    if not rows:
        return pd.DataFrame()
    long_frame = pd.DataFrame(rows)
    return (
        long_frame.pivot_table(
            index=["timestamp", "host"],
            columns="metric",
            values="value",
            aggfunc="mean",
        )
        .reset_index()
        .rename_axis(columns=None)
        .sort_values(["host", "timestamp"])
        .reset_index(drop=True)
    )


def evaluate_points(
    points: list[dict[str, Any]],
    bundle: dict[str, Any],
    min_history_points: int = 6,
) -> pd.DataFrame:
    table = points_to_table(points)
    if table.empty:
        return pd.DataFrame()
    counts = table.groupby("host")["timestamp"].nunique()
    eligible_hosts = set(counts[counts >= max(1, min_history_points)].index)
    if not eligible_hosts:
        return pd.DataFrame()
    table = table[table["host"].isin(eligible_hosts)].copy()
    features, _ = build_features(table)
    scored = score_bundle(bundle, features)
    metric_columns = [column for column in table.columns if column not in {"timestamp", "host"}]
    scored = scored.merge(
        table[["timestamp", "host", *metric_columns]],
        on=["timestamp", "host"],
        how="left",
        validate="one_to_one",
    )
    latest = scored.groupby("host", sort=False)["timestamp"].idxmax()
    return scored.loc[latest].sort_values("host").reset_index(drop=True)


def evaluate(events: list[dict[str, Any]], bundle: dict[str, Any], branch: str = "alert") -> pd.DataFrame:
    """Compatibility helper for the explicit local-spool evaluation mode."""
    points = [
        item
        for item in events
        if "value" in item and (not branch or item.get("branch") == branch)
    ]
    return evaluate_points(points, bundle, min_history_points=1)


def read_spool_points(
    path: Path,
    branch: str = "alert",
    history: int = 10000,
) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    # Snapshot the file size first and read backwards. The exporter can append
    # continuously, so following the file from byte zero can otherwise chase a
    # busy writer and makes every poll increasingly expensive.
    requested_lines = max(history * 3, history)
    chunks: list[bytes] = []
    newline_count = 0
    with path.open("rb") as handle:
        position = handle.seek(0, 2)
        while position > 0 and newline_count <= requested_lines:
            size = min(65536, position)
            position -= size
            handle.seek(position)
            chunk = handle.read(size)
            chunks.append(chunk)
            newline_count += chunk.count(b"\n")
    lines = b"".join(reversed(chunks)).decode("utf-8", errors="replace").splitlines()
    records: deque[dict[str, Any]] = deque(maxlen=history)
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "value" in item and (not branch or item.get("branch") == branch):
            records.append(item)
    return list(records)


class MetricSource(Protocol):
    name: str

    async def fetch(self) -> tuple[list[dict[str, Any]], dict[str, Any]]: ...


class DynatraceMetricSource:
    name = "dynatrace"

    def __init__(
        self,
        mcp_url: str,
        metric_map: dict[str, str],
        window_minutes: int,
        host_dimension: str,
    ):
        self.client = MCPServiceClient(dynatrace_url=mcp_url)
        self.metric_map = metric_map
        self.window_minutes = window_minutes
        self.host_dimension = host_dimension

    async def fetch(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        payload = await self.client.call_dynatrace(
            "query_model_metrics",
            metric_map=self.metric_map,
            window_minutes=self.window_minutes,
            host_dimension=self.host_dimension,
        )
        status = payload.get("status")
        if status not in {"ok", "empty"}:
            raise RuntimeError(payload.get("error") or "Dynatrace metric query failed")
        return list(payload.get("points") or []), {
            "mode": payload.get("mode", "unknown"),
            "point_count": int(payload.get("pointCount", 0)),
            "metric_errors": payload.get("metricErrors", []),
        }


class SpoolMetricSource:
    name = "spool"

    def __init__(self, path: Path, branch: str, history: int):
        self.path = path
        self.branch = branch
        self.history = history

    async def fetch(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        points = await asyncio.to_thread(
            read_spool_points, self.path, self.branch, self.history
        )
        return points, {"mode": "local-spool", "point_count": len(points), "metric_errors": []}


class ModelStore:
    def __init__(
        self,
        predictions_path: Path,
        alerts_path: Path,
        status_path: Path,
    ):
        self.predictions_path = predictions_path
        self.alerts_path = alerts_path
        self.status_path = status_path
        self.state = self._load_state()
        self.seen_predictions = self._load_prediction_keys()

    def _load_state(self) -> dict[str, Any]:
        if self.status_path.exists():
            try:
                state = json.loads(self.status_path.read_text(encoding="utf-8"))
                if isinstance(state, dict):
                    return state
            except (OSError, json.JSONDecodeError):
                pass
        return {}

    def _load_prediction_keys(self) -> set[str]:
        if not self.predictions_path.exists():
            return set()
        rows: deque[str] = deque(maxlen=10000)
        with self.predictions_path.open(encoding="utf-8") as handle:
            rows.extend(handle)
        keys = set()
        for line in rows:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            keys.add(f"{item.get('host')}|{item.get('timestamp')}")
        return keys

    @staticmethod
    def _append(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, separators=(",", ":"), default=str) + "\n")

    def save(self, **updates: Any) -> None:
        self.state.update(updates)
        self.state["updated_at"] = utc_now()
        self.state["pending_alert_count"] = len(self.state.get("pending_alerts", []))
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.status_path.with_suffix(self.status_path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(self.state, indent=2, default=str), encoding="utf-8"
        )
        temporary.replace(self.status_path)

    def add_prediction(self, prediction: dict[str, Any]) -> bool:
        key = f"{prediction.get('host')}|{prediction.get('timestamp')}"
        if key in self.seen_predictions:
            return False
        self.seen_predictions.add(key)
        self._append(self.predictions_path, prediction)
        self.state["prediction_count"] = int(self.state.get("prediction_count", 0)) + 1
        self.state["last_prediction"] = prediction
        return True

    def cooldown_allows(self, host: str, timestamp: str, minutes: int) -> bool:
        last = (self.state.get("last_alert_at_by_host") or {}).get(host)
        if not last:
            return True
        try:
            previous = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
            current = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        except ValueError:
            return True
        return current - previous >= timedelta(minutes=max(0, minutes))

    def queue_alert(self, alert: dict[str, Any]) -> bool:
        alert_id = str(alert["alert_id"])
        delivered = set(self.state.get("delivered_alert_ids", []))
        pending = self.state.setdefault("pending_alerts", [])
        if alert_id in delivered or any(item.get("alert_id") == alert_id for item in pending):
            return False
        pending.append({"alert_id": alert_id, "alert": alert, "attempts": 0})
        self._append(
            self.alerts_path,
            {"alert_id": alert_id, "delivery_status": "queued", "alert": alert, "created_at": utc_now()},
        )
        host_alerts = self.state.setdefault("last_alert_at_by_host", {})
        host_alerts[str(alert.get("host") or "global")] = str(alert["timestamp"])
        return True

    def mark_delivered(self, alert_id: str, response: dict[str, Any]) -> None:
        pending = self.state.setdefault("pending_alerts", [])
        self.state["pending_alerts"] = [
            item for item in pending if item.get("alert_id") != alert_id
        ]
        delivered = list(self.state.get("delivered_alert_ids", []))
        delivered.append(alert_id)
        self.state["delivered_alert_ids"] = delivered[-500:]
        self.state["alerts_delivered"] = int(self.state.get("alerts_delivered", 0)) + 1
        self.state["last_alert_delivery"] = response
        self._append(
            self.alerts_path,
            {
                "alert_id": alert_id,
                "delivery_status": "delivered",
                "workflow": response,
                "created_at": utc_now(),
            },
        )

    def mark_delivery_failed(self, alert_id: str, error: str) -> None:
        for item in self.state.setdefault("pending_alerts", []):
            if item.get("alert_id") == alert_id:
                item["attempts"] = int(item.get("attempts", 0)) + 1
                item["last_attempt_at"] = utc_now()
                item["last_error"] = sanitize_text(error, 800)
        self.state["last_delivery_error"] = sanitize_text(error, 800)


class WorkflowAlertSink:
    def __init__(self, url: str, timeout_seconds: float = 15):
        self.url = url
        self.timeout_seconds = timeout_seconds

    async def send(self, alert: dict[str, Any]) -> dict[str, Any]:
        import httpx

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                self.url, json={"source": "model", "alert": alert}
            )
            response.raise_for_status()
            payload = response.json()
            return payload if isinstance(payload, dict) else {"result": payload}


def prediction_record(row: pd.Series, source: str, source_mode: str) -> dict[str, Any]:
    score_fields = {
        "known_risk_probability",
        "novelty_percentile",
        "known_pattern_alert",
        "novel_pattern_alert",
        "alert",
    }
    metrics = {
        key: _json_value(value)
        for key, value in row.items()
        if key not in {"timestamp", "host", *score_fields} and not pd.isna(value)
    }
    return {
        "timestamp": _json_value(row["timestamp"]),
        "evaluated_at": utc_now(),
        "host": str(row["host"]),
        "source": source,
        "source_mode": source_mode,
        "metrics": metrics,
        "known_risk_probability": float(row["known_risk_probability"]),
        "novelty_percentile": float(row["novelty_percentile"]),
        "known_pattern_alert": bool(row["known_pattern_alert"]),
        "novel_pattern_alert": bool(row["novel_pattern_alert"]),
        "alert": bool(row["alert"]),
    }


def model_alert(
    prediction: dict[str, Any],
    bundle: dict[str, Any],
    metric_map: dict[str, str],
) -> dict[str, Any]:
    stable = f"{prediction['host']}|{prediction['timestamp']}|hybrid-model"
    alert_id = "MLA-" + hashlib.sha256(stable.encode()).hexdigest()[:16].upper()
    source_description = (
        "a rolling Dynatrace metric window"
        if prediction["source"] == "dynatrace"
        else "the explicit local-spool development fallback"
    )
    return {
        "alert_id": alert_id,
        "alert_type": "hybrid_model_degradation",
        "event_type": "hybrid_model_degradation",
        "title": "Hybrid ML telemetry degradation",
        "description": (
            "LightGBM known-pattern risk and Isolation Forest novelty were evaluated "
            f"from {source_description}."
        ),
        "source": "hybrid-model",
        "service": "nats-streaming",
        "host": prediction["host"],
        "entity": prediction["host"],
        "severity": "HIGH",
        "timestamp": prediction["timestamp"],
        "metrics": prediction["metrics"],
        "metric_selectors": list(metric_map.values()),
        "known_risk_probability": prediction["known_risk_probability"],
        "novelty_percentile": prediction["novelty_percentile"],
        "known_pattern_alert": prediction["known_pattern_alert"],
        "novel_pattern_alert": prediction["novel_pattern_alert"],
        "alert": True,
        "model": {
            "type": "LightGBM + Isolation Forest",
            "created_at": bundle.get("created_at"),
            "alert_threshold": bundle.get("alert_threshold"),
            "production_validated": (bundle.get("summary") or {}).get(
                "production_validated", False
            ),
            "metric_source": prediction["source"],
        },
    }


async def flush_pending(store: ModelStore, sink: WorkflowAlertSink) -> None:
    for item in list(store.state.get("pending_alerts", [])):
        try:
            response = await sink.send(item["alert"])
            store.mark_delivered(str(item["alert_id"]), response)
        except Exception as exc:
            store.mark_delivery_failed(
                str(item.get("alert_id")), f"{type(exc).__name__}: {exc}"
            )
    store.save()


async def evaluate_cycle(
    source: MetricSource,
    sink: WorkflowAlertSink,
    store: ModelStore,
    bundle: dict[str, Any],
    metric_map: dict[str, str],
    min_history_points: int,
    alert_cooldown_minutes: int,
) -> dict[str, Any]:
    await flush_pending(store, sink)
    points, source_detail = await source.fetch()
    if not points:
        state = {
            "status": "waiting",
            "source": source.name,
            "source_detail": source_detail,
            "last_poll_at": utc_now(),
            "last_error": "Dynatrace returned no model metric points in the requested window"
            if source.name == "dynatrace"
            else "The local spool contains no model metric points",
            "new_predictions": 0,
        }
        store.save(**state)
        return state
    scored = evaluate_points(points, bundle, min_history_points=min_history_points)
    if scored.empty:
        state = {
            "status": "warming_up",
            "source": source.name,
            "source_detail": source_detail,
            "last_poll_at": utc_now(),
            "last_error": "",
            "new_predictions": 0,
            "warmup": {
                "required_points_per_host": min_history_points,
                "available_points": len(points),
            },
        }
        store.save(**state)
        return state
    new_predictions = 0
    queued_alerts = 0
    for _, row in scored.iterrows():
        prediction = prediction_record(row, source.name, source_detail.get("mode", "unknown"))
        if not store.add_prediction(prediction):
            continue
        new_predictions += 1
        if prediction["alert"] and store.cooldown_allows(
            prediction["host"], prediction["timestamp"], alert_cooldown_minutes
        ):
            if store.queue_alert(model_alert(prediction, bundle, metric_map)):
                queued_alerts += 1
    await flush_pending(store, sink)
    state = {
        "status": "healthy",
        "source": source.name,
        "source_detail": source_detail,
        "last_poll_at": utc_now(),
        "last_error": "",
        "new_predictions": new_predictions,
        "queued_alerts": queued_alerts,
        "hosts_evaluated": int(len(scored)),
    }
    store.save(**state)
    return state


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Score rolling Dynatrace metrics with the frozen hybrid model"
    )
    parser.add_argument(
        "--source",
        choices=("dynatrace", "spool"),
        default=os.getenv("MODEL_METRIC_SOURCE", "dynatrace"),
        help="Dynatrace is the production source; spool is an explicit development fallback",
    )
    parser.add_argument("--input", type=Path, default=Path("data/stream/metrics.jsonl"))
    parser.add_argument("--branch", default="alert")
    parser.add_argument("--history", type=int, default=10000)
    parser.add_argument("--model", type=Path, default=Path("artifacts/telemetry_model.joblib"))
    parser.add_argument(
        "--predictions", type=Path, default=Path("data/model/predictions.jsonl")
    )
    parser.add_argument("--alerts", type=Path, default=Path("data/model/alerts.jsonl"))
    parser.add_argument("--status", type=Path, default=Path("data/model/status.json"))
    parser.add_argument(
        "--dynatrace-mcp-url",
        default=os.getenv("DYNATRACE_MCP_URL", "http://127.0.0.1:8002/mcp"),
    )
    parser.add_argument(
        "--workflow-url",
        default=os.getenv(
            "MODEL_WORKFLOW_URL", "http://127.0.0.1:8001/webhooks/alert"
        ),
    )
    parser.add_argument(
        "--metric-map", default=os.getenv("MODEL_DYNATRACE_METRICS", "")
    )
    parser.add_argument(
        "--host-dimension", default=os.getenv("MODEL_DYNATRACE_HOST_DIMENSION", "host")
    )
    parser.add_argument(
        "--poll-seconds", type=float, default=float(os.getenv("MODEL_POLL_SECONDS", "60"))
    )
    parser.add_argument(
        "--window-minutes", type=int, default=int(os.getenv("MODEL_WINDOW_MINUTES", "45"))
    )
    parser.add_argument(
        "--min-history-points",
        type=int,
        default=int(os.getenv("MODEL_MIN_HISTORY_POINTS", "6")),
    )
    parser.add_argument(
        "--alert-cooldown-minutes",
        type=int,
        default=int(os.getenv("MODEL_ALERT_COOLDOWN_MINUTES", "30")),
    )
    parser.add_argument("--once", action="store_true")
    return parser


async def run(args: argparse.Namespace) -> None:
    metric_map = parse_metric_map(args.metric_map)
    bundle = load_bundle(args.model)
    store = ModelStore(args.predictions, args.alerts, args.status)
    source: MetricSource
    if args.source == "dynatrace":
        source = DynatraceMetricSource(
            args.dynatrace_mcp_url,
            metric_map,
            args.window_minutes,
            args.host_dimension,
        )
    else:
        source = SpoolMetricSource(args.input, args.branch, args.history)
    sink = WorkflowAlertSink(args.workflow_url)
    store.save(
        status="starting",
        service="model-evaluator",
        source=source.name,
        model={
            "path": str(args.model),
            "created_at": bundle.get("created_at"),
            "feature_count": len(bundle.get("feature_columns", [])),
            "alert_threshold": bundle.get("alert_threshold"),
            "summary": bundle.get("summary", {}),
        },
        metric_map=metric_map,
        poll_seconds=args.poll_seconds,
        window_minutes=args.window_minutes,
    )
    print(
        json.dumps(
            {
                "service": "model-evaluator",
                "source": source.name,
                "poll_seconds": args.poll_seconds,
                "workflow_delivery": "direct",
            }
        ),
        flush=True,
    )
    while True:
        try:
            result = await evaluate_cycle(
                source,
                sink,
                store,
                bundle,
                metric_map,
                args.min_history_points,
                args.alert_cooldown_minutes,
            )
            print(json.dumps(result, default=str), flush=True)
        except Exception as exc:
            error = sanitize_text(f"{type(exc).__name__}: {exc}", 1200)
            store.save(
                status="degraded",
                source=source.name,
                last_poll_at=utc_now(),
                last_error=error,
                new_predictions=0,
            )
            print(json.dumps({"status": "degraded", "error": error}), flush=True)
        if args.once:
            return
        await asyncio.sleep(max(1.0, args.poll_seconds))


def main() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    asyncio.run(run(build_parser().parse_args()))


if __name__ == "__main__":
    main()
