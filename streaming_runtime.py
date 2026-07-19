"""Streaming NATS -> Dynatrace -> model runtime.

The NATS and Dynatrace integrations are deliberately environment-driven.  No
credentials are stored in source.  Run with ``--help`` for the branch layout.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.request
import urllib.parse
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent / "src"))

from sreagent.dynatrace_metrics import parse_metric_map


@dataclass
class DynatraceConfig:
    base_url: str
    token: str = ""
    client_id: str = ""
    client_secret: str = ""
    account_urn: str = ""
    _access_token: str = field(default="", init=False, repr=False)
    _expires_at: float = field(default=0.0, init=False, repr=False)

    @classmethod
    def from_env(cls) -> "DynatraceConfig":
        enabled = os.environ.get("DYNATRACE_EXPORT_ENABLED", "false").lower()
        if enabled not in {"1", "true", "yes"}:
            raise RuntimeError("Dynatrace metric export is explicitly disabled")
        url = os.environ.get("DYNATRACE_URL", "").rstrip("/")
        token = os.environ.get("DYNATRACE_INGEST_API_TOKEN", "")
        client_id = os.environ.get("DYNATRACE_INGEST_CLIENT_ID", "")
        client_secret = os.environ.get("DYNATRACE_INGEST_CLIENT_SECRET", "")
        account_urn = os.environ.get("DYNATRACE_ACCOUNT_URN", "")
        if not url or not (token or (client_id and client_secret)):
            raise RuntimeError(
                "Set DYNATRACE_URL plus a dedicated ingest token or ingest OAuth client"
            )
        if client_id and client_secret and not account_urn:
            raise RuntimeError("Set DYNATRACE_ACCOUNT_URN for ingest OAuth")
        return cls(url, token, client_id, client_secret, account_urn)

    @classmethod
    def optional_from_env(cls) -> "DynatraceConfig | None":
        try:
            return cls.from_env()
        except RuntimeError:
            return None

    def access_token(self) -> str:
        if self.token:
            return self.token
        if self._access_token and time.monotonic() < self._expires_at:
            return self._access_token
        payload = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": os.environ.get("DYNATRACE_INGEST_OAUTH_SCOPE", "metrics.ingest"),
            "resource": self.account_urn,
        }).encode()
        request = urllib.request.Request(
            "https://sso.dynatrace.com/sso/oauth2/token",
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            response_payload = json.loads(response.read())
        self._access_token = response_payload["access_token"]
        lifetime = max(60, int(response_payload.get("expires_in", 300)))
        self._expires_at = time.monotonic() + lifetime - 30
        return self._access_token

    def authorization(self) -> str:
        return f"Api-Token {self.token}" if self.token else f"Bearer {self.access_token()}"


def _dimension_value(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _timestamp_millis(value: Any) -> int | None:
    if not value:
        return None
    try:
        instant = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(instant.timestamp() * 1000)


def to_dynatrace_line(
    event: dict[str, Any], metric_map: dict[str, str] | None = None
) -> str:
    """Convert one event to Dynatrace Metrics v2 line protocol."""
    aliases = metric_map or parse_metric_map(
        os.getenv("MODEL_DYNATRACE_METRICS")
    )
    source_metric = str(event.get("metric", "application_metric"))
    metric = str(event.get("dynatrace_metric") or aliases.get(source_metric) or source_metric)
    value = float(event["value"])
    dimensions = {
        "host": str(event.get("host", "nats")),
        "service": str(event.get("service", "unknown")),
        "branch": str(event.get("branch", "default")),
    }
    dimensions.update({str(k): str(v) for k, v in event.get("dimensions", {}).items()})
    safe_dimensions = {
        key: val
        for key, val in dimensions.items()
        if re.fullmatch(r"[a-z][a-z0-9_.:-]{0,99}", key)
    }
    dim_text = ",".join(
        f'{key}="{_dimension_value(val)}"' for key, val in safe_dimensions.items()
    )
    timestamp = _timestamp_millis(event.get("timestamp"))
    point = f"gauge,{value}" + (f" {timestamp}" if timestamp is not None else "")
    return f"{metric},{dim_text} {point}"


def publish_to_dynatrace(config: DynatraceConfig, lines: list[str]) -> dict[str, Any]:
    payload = ("\n".join(lines) + "\n").encode()
    request = urllib.request.Request(
        f"{config.base_url}/api/v2/metrics/ingest",
        data=payload,
        headers={"Authorization": config.authorization(), "Content-Type": "text/plain; version=1.0"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        if response.status >= 300:
            raise RuntimeError(f"Dynatrace ingest failed: HTTP {response.status}")
        return {"http_status": response.status, "lines": len(lines)}


def write_jsonl(event: dict[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, separators=(",", ":")) + "\n")


async def consume_nats(subject: str, branches: list[str], output: Path, config: DynatraceConfig | None) -> None:
    try:
        import nats  # type: ignore
    except ImportError as exc:
        raise RuntimeError("Install nats-py to use --nats") from exc
    connection = await nats.connect(os.environ.get("NATS_URL", "nats://127.0.0.1:4222"))
    exported_count = 0
    async def handler(message: Any) -> None:
        nonlocal exported_count
        try:
            event = json.loads(message.data.decode())
            float(event["value"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(f"discarded invalid NATS metric: {exc}", flush=True)
            return
        event.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
        for branch in branches:
            branched = {**event, "branch": branch}
            write_jsonl(branched, output)
        if config and "export" in branches:
            exported = {**event, "branch": "export"}
            try:
                result = await asyncio.to_thread(
                    publish_to_dynatrace, config, [to_dynatrace_line(exported)]
                )
                exported_count += 1
                if exported_count == 1 or exported_count % 25 == 0:
                    print(
                        json.dumps(
                            {
                                "dynatrace_export": "accepted",
                                "http_status": result["http_status"],
                                "exported_points": exported_count,
                            }
                        ),
                        flush=True,
                    )
            except Exception as exc:
                print(f"Dynatrace export failed; event remains spooled: {exc}", flush=True)
    await connection.subscribe(subject, cb=handler)
    print(f"consuming {subject} with branches={branches}")
    while True:
        await asyncio.sleep(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="NATS multi-branch metrics exporter")
    parser.add_argument("--nats", action="store_true", help="consume NATS instead of only validating config")
    parser.add_argument("--subject", default="nats.metrics.>")
    parser.add_argument("--branches", default="export,alert,audit", help="comma-separated consumer branches")
    parser.add_argument("--spool", type=Path, default=Path("data/stream/metrics.jsonl"))
    parser.add_argument("--dry-run", action="store_true", help="spool locally; do not call Dynatrace")
    parser.add_argument(
        "--offline-if-unconfigured",
        action="store_true",
        help="spool locally when Dynatrace credentials are absent; export automatically once configured",
    )
    parser.add_argument("--demo", action="store_true", help="publish one synthetic event through every branch")
    args = parser.parse_args()
    if args.demo:
        event = {"metric": "nats.demo.throughput", "value": 1.0, "host": "demo-host", "branch": "source", "timestamp": datetime.now(timezone.utc).isoformat()}
        branches = [x.strip() for x in args.branches.split(",") if x.strip()]
        for branch in branches:
            branched = {**event, "branch": branch}
            write_jsonl(branched, args.spool)
        print(json.dumps({"demo": True, "branches_written": branches, "spool": str(args.spool), "dynatrace": False}))
        return
    if args.dry_run:
        config = None
    elif args.offline_if_unconfigured:
        config = DynatraceConfig.optional_from_env()
        if config is None:
            print(
                "Dynatrace export is disabled or write credentials are absent; "
                "running in explicit spool-only mode",
                flush=True,
            )
    else:
        config = DynatraceConfig.from_env()
    if args.nats:
        asyncio.run(consume_nats(args.subject, [x.strip() for x in args.branches.split(",") if x.strip()], args.spool, config))
    else:
        print(json.dumps({"branches": args.branches.split(","), "spool": str(args.spool), "dynatrace": bool(config)}))


if __name__ == "__main__":
    main()
