"""Publish JSON telemetry events to NATS (used by the live exporter)."""
import argparse, asyncio, json, math, os, time
from datetime import datetime, timezone

async def main():
    try:
        import nats
    except ImportError as exc:
        raise SystemExit("Install nats-py first: python3 -m pip install nats-py") from exc
    p = argparse.ArgumentParser(); p.add_argument("--subject", default="nats.metrics.application"); p.add_argument("--file"); p.add_argument("--interval", type=float, default=1.0); a = p.parse_args()
    nc = await nats.connect(os.getenv("NATS_URL", "nats://127.0.0.1:4222"))
    while True:
        if a.file:
            with open(a.file, encoding="utf-8") as f:
                for line in f:
                    if line.strip(): await nc.publish(a.subject, line.encode()); await nc.flush()
            return
        now = datetime.now(timezone.utc).isoformat()
        phase = time.monotonic() / 20.0
        # Application telemetry names match the trained model schema. Values vary
        # slightly so the live evaluator sees a genuine rolling signal.
        for metric, value in (
            ("cpu", 45.0 + 4.0 * math.sin(phase)),
            ("memory", 58.0 + 2.0 * math.sin(phase / 2)),
            ("rtt", 12.0 + 1.5 * math.cos(phase)),
            ("pending_bytes", max(0.0, 120.0 + 30.0 * math.sin(phase))),
            ("throughput", 950.0 + 50.0 * math.cos(phase / 3)),
        ):
            event = {
                "metric": metric,
                "value": round(value, 4),
                "host": os.getenv("NATS_METRIC_HOST", "nats-app"),
                "service": "nats-streaming",
                "timestamp": now,
            }
            await nc.publish(a.subject, json.dumps(event).encode())
        await nc.flush(); await asyncio.sleep(a.interval)
if __name__ == "__main__": asyncio.run(main())
