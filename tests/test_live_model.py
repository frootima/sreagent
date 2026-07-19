from __future__ import annotations

import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from dashboard import read_jsonl_tail, read_status
from live_evaluator import (
    ModelStore,
    evaluate_cycle,
    evaluate_points,
    model_alert,
)
from sreagent.dynatrace_metrics import (
    model_metric_dql,
    normalize_classic_payload,
    normalize_grail_records,
    parse_metric_map,
)
from streaming_runtime import to_dynatrace_line


class FakeClassifier:
    def predict_proba(self, values):
        return np.column_stack((np.full(len(values), 0.1), np.full(len(values), 0.9)))


class FakeTransform:
    def transform(self, values):
        return np.nan_to_num(np.asarray(values, dtype=float))


class FakeIsolation:
    def score_samples(self, values):
        return np.full(len(values), -0.5)


def fake_bundle():
    return {
        "created_at": "2026-07-18T00:00:00+00:00",
        "feature_columns": ["cpu_current"],
        "lgbm_model": FakeClassifier(),
        "isolation_imputer": FakeTransform(),
        "isolation_scaler": FakeTransform(),
        "isolation_model": FakeIsolation(),
        "isolation_reference_scores": np.array([0.1, 0.2, 0.3]),
        "alert_threshold": 0.7,
        "summary": {"production_validated": False},
    }


def metric_points(count: int = 8):
    return [
        {
            "timestamp": f"2026-07-18T20:{minute:02d}:00+00:00",
            "host": "nats-app",
            "metric": "cpu",
            "value": 40 + minute,
        }
        for minute in range(count)
    ]


class FakeSource:
    name = "dynatrace"

    async def fetch(self):
        points = metric_points()
        return points, {"mode": "test-grail", "point_count": len(points), "metric_errors": []}


class FakeSink:
    def __init__(self):
        self.alerts = []

    async def send(self, alert):
        self.alerts.append(alert)
        return {"status": "accepted", "incident_id": "INC-TEST", "run_id": "RUN-TEST"}


class DynatraceMetricTest(unittest.TestCase):
    def test_metric_configuration_and_dql_are_bounded(self):
        mapping = parse_metric_map("cpu=sreagent.nats.cpu,rtt=sreagent.nats.rtt")
        self.assertEqual(mapping["cpu"], "sreagent.nats.cpu")
        query = model_metric_dql(mapping["cpu"], 45, "host")
        self.assertIn("timeseries value = avg(sreagent.nats.cpu)", query)
        self.assertIn("by:{host}", query)
        with self.assertRaises(ValueError):
            parse_metric_map("cpu=good.metric; fetch logs")

    def test_normalizes_grail_timeseries_records(self):
        records = [
            {
                "host": "nats-app",
                "timeframe": {
                    "start": "2026-07-18T20:00:00Z",
                    "end": "2026-07-18T20:03:00Z",
                },
                "value": [41.0, None, 43.0],
            }
        ]
        points = normalize_grail_records("cpu", records)
        self.assertEqual([item["value"] for item in points], [41.0, 43.0])
        self.assertEqual({item["host"] for item in points}, {"nats-app"})

    def test_normalizes_classic_metric_response(self):
        payload = {
            "result": [
                {
                    "dimensions": ["host"],
                    "data": [
                        {
                            "dimensions": ["nats-app"],
                            "timestamps": [1784404800000, 1784404860000],
                            "values": [55.0, 56.0],
                        }
                    ],
                }
            ]
        }
        points = normalize_classic_payload("memory", payload)
        self.assertEqual(len(points), 2)
        self.assertEqual(points[0]["metric"], "memory")
        self.assertEqual(points[0]["host"], "nats-app")

    def test_export_uses_namespaced_key_dimensions_and_timestamp(self):
        line = to_dynatrace_line(
            {
                "metric": "cpu",
                "value": 45.5,
                "host": "nats-app",
                "service": "nats-streaming",
                "branch": "export",
                "timestamp": "2026-07-18T20:00:00Z",
            },
            {"cpu": "sreagent.nats.cpu"},
        )
        self.assertTrue(line.startswith("sreagent.nats.cpu,"))
        self.assertIn('host="nats-app"', line)
        self.assertIn("gauge,45.5 1784404800000", line)


class LiveEvaluationTest(unittest.IsolatedAsyncioTestCase):
    async def test_scores_dynatrace_points_and_delivers_workflow_alert(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            store = ModelStore(
                directory / "predictions.jsonl",
                directory / "alerts.jsonl",
                directory / "status.json",
            )
            sink = FakeSink()
            result = await evaluate_cycle(
                FakeSource(),
                sink,
                store,
                fake_bundle(),
                {"cpu": "sreagent.nats.cpu"},
                min_history_points=6,
                alert_cooldown_minutes=30,
            )
            self.assertEqual(result["status"], "healthy")
            self.assertEqual(result["new_predictions"], 1)
            self.assertEqual(len(sink.alerts), 1)
            self.assertEqual(sink.alerts[0]["alert_type"], "hybrid_model_degradation")
            self.assertEqual(store.state["alerts_delivered"], 1)
            predictions = read_jsonl_tail(directory / "predictions.jsonl")
            self.assertEqual(len(predictions), 1)
            self.assertTrue(predictions[0]["alert"])
            self.assertEqual(read_status(directory / "status.json")["source"], "dynatrace")

    async def test_same_dynatrace_bucket_is_not_scored_twice(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            store = ModelStore(
                directory / "predictions.jsonl",
                directory / "alerts.jsonl",
                directory / "status.json",
            )
            sink = FakeSink()
            first = await evaluate_cycle(
                FakeSource(), sink, store, fake_bundle(), {"cpu": "sreagent.nats.cpu"}, 6, 30
            )
            second = await evaluate_cycle(
                FakeSource(), sink, store, fake_bundle(), {"cpu": "sreagent.nats.cpu"}, 6, 30
            )
            self.assertEqual(first["new_predictions"], 1)
            self.assertEqual(second["new_predictions"], 0)
            self.assertEqual(len(sink.alerts), 1)

    def test_alert_contains_dynatrace_evidence_selectors(self):
        prediction = {
            "host": "nats-app",
            "timestamp": "2026-07-18T20:07:00+00:00",
            "metrics": {"cpu": 88.0},
            "known_risk_probability": 0.9,
            "novelty_percentile": 0.5,
            "known_pattern_alert": True,
            "novel_pattern_alert": False,
            "source": "dynatrace",
        }
        alert = model_alert(
            prediction, fake_bundle(), {"cpu": "sreagent.nats.cpu"}
        )
        self.assertEqual(alert["metric_selectors"], ["sreagent.nats.cpu"])
        self.assertEqual(alert["model"]["metric_source"], "dynatrace")
        self.assertIn("rolling Dynatrace metric window", alert["description"])


if __name__ == "__main__":
    unittest.main()
