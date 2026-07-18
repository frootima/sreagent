from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from sreagent.data import build_host_minute_table, load_exports, read_export
from sreagent.features import build_features
from sreagent.model import load_bundle, score_bundle, train_hybrid_model


def _write_export(path: Path, values: dict[str, np.ndarray], unit: str = "") -> None:
    rows = []
    times = pd.date_range("2026-06-16 09:00:00", periods=45, freq="min", tz="UTC")
    for host, host_values in values.items():
        for timestamp, value in zip(times, host_values):
            rows.append(
                {
                    "dimension-1": host,
                    "series": host,
                    "unit": unit,
                    "start": timestamp.isoformat().replace("+00:00", "Z"),
                    "end": (timestamp + pd.Timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                    "value": value,
                }
            )
    pd.DataFrame(rows).to_csv(path, index=False)


class PipelineTest(unittest.TestCase):
    def test_concatenated_dynatrace_text(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "cpu.txt"
            path.write_text(
                "dimension-1 series unit start end value"
                "host-a host-a percent 2026-06-16T09:00:00.000Z "
                "2026-06-16T09:01:00.000Z 12.5"
                "host-a host-a percent 2026-06-16T09:01:00.000Z "
                "2026-06-16T09:02:00.000Z 13.5",
                encoding="utf-8",
            )
            metric, frame = read_export(path, "cpu")
            self.assertEqual(metric, "cpu")
            self.assertEqual(len(frame), 2)
            self.assertEqual(frame["host"].nunique(), 1)
            self.assertEqual(frame.iloc[0]["host"], "host-a")

    def test_hybrid_training_and_scoring(self) -> None:
        rng = np.random.default_rng(42)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            hosts = [f"host-{number}" for number in range(4)]
            degraded = np.array([22, 23, 27, 28])
            cpu: dict[str, np.ndarray] = {}
            memory: dict[str, np.ndarray] = {}
            rtt: dict[str, np.ndarray] = {}
            for index, host in enumerate(hosts):
                cpu[host] = 10 + index + rng.normal(0, 0.5, 45)
                memory[host] = 35 + index + rng.normal(0, 0.2, 45)
                rtt[host] = 1000 * (index + 1) + rng.normal(0, 30, 45)
                cpu[host][degraded] += 15
                rtt[host][degraded] *= 5

            _write_export(directory / "cpu.csv", cpu, "percent")
            _write_export(directory / "memory.csv", memory, "percent")
            _write_export(directory / "rtt.csv", rtt)
            availability = np.ones(45)
            availability[degraded] = 0.928571429
            _write_export(
                directory / "pending_bytes.csv",
                {"avg(nats.endtoend.availability)": availability},
            )

            exports = load_exports(directory)
            self.assertIn("availability", exports)
            self.assertNotIn("pending_bytes", exports)
            table = build_host_minute_table(exports)
            features, columns = build_features(table)
            model_path = directory / "model.joblib"
            summary = train_hybrid_model(features, columns, model_path)
            self.assertEqual(summary.positive_timestamps, 4)
            self.assertTrue(model_path.exists())

            predictions = score_bundle(load_bundle(model_path), features)
            self.assertEqual(len(predictions), len(features))
            self.assertIn("novelty_percentile", predictions)
            self.assertIn("known_risk_probability", predictions)


if __name__ == "__main__":
    unittest.main()
