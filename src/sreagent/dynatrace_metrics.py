from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any


DEFAULT_MODEL_METRIC_MAP = {
    "cpu": "sreagent.nats.cpu",
    "memory": "sreagent.nats.memory",
    "rtt": "sreagent.nats.rtt",
    "pending_bytes": "sreagent.nats.pending_bytes",
    "throughput": "sreagent.nats.throughput",
}

_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]{1,254}$")
_ALIAS = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


def parse_metric_map(value: str | None) -> dict[str, str]:
    """Parse JSON or ``alias=metric.key`` configuration into a safe map."""
    if not value:
        return dict(DEFAULT_MODEL_METRIC_MAP)
    value = value.strip()
    if value.startswith("{"):
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            raise ValueError("MODEL_DYNATRACE_METRICS JSON must be an object")
        pairs = parsed.items()
    else:
        pairs = []
        for item in value.split(","):
            if not item.strip():
                continue
            if "=" not in item:
                raise ValueError(
                    "MODEL_DYNATRACE_METRICS entries must use alias=metric.key"
                )
            pairs.append(item.split("=", 1))
    result: dict[str, str] = {}
    for raw_alias, raw_key in pairs:
        alias = str(raw_alias).strip()
        key = str(raw_key).strip()
        if not _ALIAS.fullmatch(alias):
            raise ValueError(f"Unsafe model metric alias: {alias!r}")
        if not _KEY.fullmatch(key):
            raise ValueError(f"Unsafe Dynatrace metric key: {key!r}")
        result[alias] = key
    if not result:
        raise ValueError("MODEL_DYNATRACE_METRICS cannot be empty")
    return result


def dql_identifier(value: str) -> str:
    if not _KEY.fullmatch(value):
        raise ValueError(f"Unsafe DQL identifier: {value!r}")
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", value):
        return value
    return f"`{value}`"


def model_metric_dql(
    metric_key: str,
    window_minutes: int,
    host_dimension: str = "host",
) -> str:
    metric = dql_identifier(metric_key)
    dimension = dql_identifier(host_dimension)
    window = max(6, min(int(window_minutes), 1440))
    return (
        f"timeseries value = avg({metric}), from:now()-{window}m, to:now(), "
        f"interval:1m, by:{{{dimension}}} | limit 500"
    )


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        instant = datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
        return instant.isoformat()
    text = str(value)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(
            timezone.utc
        ).isoformat()
    except ValueError:
        return None


def _series_timestamps(record: dict[str, Any], size: int) -> list[str | None]:
    supplied = record.get("timestamps")
    if isinstance(supplied, list) and len(supplied) == size:
        return [_iso(item) for item in supplied]
    timeframe = record.get("timeframe") or {}
    start_text = _iso(timeframe.get("start"))
    end_text = _iso(timeframe.get("end"))
    if not start_text or not end_text or size < 1:
        single = _iso(record.get("timestamp"))
        return [single] * size
    start = datetime.fromisoformat(start_text)
    end = datetime.fromisoformat(end_text)
    step = (end - start) / max(size, 1)
    if step <= timedelta(0):
        return [start.isoformat()] * size
    return [(start + step * index).isoformat() for index in range(size)]


def normalize_grail_records(
    alias: str,
    records: list[dict[str, Any]],
    host_dimension: str = "host",
) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for record in records:
        host = (
            record.get(host_dimension)
            or record.get("host")
            or record.get("host.name")
            or record.get("entity.name")
            or record.get("dt.entity.host")
            or "global"
        )
        values = record.get("value")
        if not isinstance(values, list):
            values = [values]
        timestamps = _series_timestamps(record, len(values))
        for timestamp, value in zip(timestamps, values):
            if timestamp is None or value is None:
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            points.append(
                {
                    "timestamp": timestamp,
                    "host": str(host),
                    "metric": alias,
                    "value": numeric,
                }
            )
    return points


def normalize_classic_payload(
    alias: str,
    payload: dict[str, Any],
    host_dimension: str = "host",
) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for result in payload.get("result", []):
        dimension_keys = result.get("dimensionMap") or result.get("dimensions") or []
        if isinstance(dimension_keys, dict):
            dimension_names = list(dimension_keys)
        else:
            dimension_names = [str(item) for item in dimension_keys]
        for series in result.get("data", []):
            dimension_values = series.get("dimensions") or []
            mapped = dict(zip(dimension_names, dimension_values))
            host = (
                mapped.get(host_dimension)
                or mapped.get("host")
                or mapped.get("dt.entity.host")
                or next((item for item in dimension_values if item), "global")
            )
            for timestamp, value in zip(
                series.get("timestamps", []), series.get("values", [])
            ):
                normalized_timestamp = _iso(timestamp)
                if normalized_timestamp is None or value is None:
                    continue
                try:
                    numeric = float(value)
                except (TypeError, ValueError):
                    continue
                points.append(
                    {
                        "timestamp": normalized_timestamp,
                        "host": str(host),
                        "metric": alias,
                        "value": numeric,
                    }
                )
    return points
