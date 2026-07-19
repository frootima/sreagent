from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from sreagent.database import Database
from sreagent.llm import LLMAdapter
from sreagent.service import EventBus, SREAgentService


class FakeMCP:
    async def recent_remedy(self, alert, hours=24):
        return {
            "status": "ok",
            "source": "remedy-mcp",
            "records": [
                {
                    "id": "CRQ-1001",
                    "record_type": "crq",
                    "service": alert.get("service", "unknown"),
                    "status": "implemented",
                }
            ],
        }

    async def investigate_dynatrace(self, alert):
        return {
            "status": "ok",
            "source": "dynatrace-mcp",
            "mode": "test",
            "metrics": [{"metricId": "builtin:host.cpu.usage", "data": []}],
            "problems": [],
        }


class AgentWorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        path = Path(self.temporary.name) / "agent.db"
        self.database = Database(f"sqlite:///{path}")
        self.service = SREAgentService(
            database=self.database,
            mcp=FakeMCP(),
            llm=LLMAdapter("local"),
            event_bus=EventBus(),
        )
        self.service.initialize()

    async def asyncTearDown(self):
        self.temporary.cleanup()

    async def test_ordered_rca_workflow_persists_evidence_and_episode(self):
        alert = {
            "service": "nats-streaming",
            "host": "nats-app",
            "title": "Consumer degradation",
            "severity": "HIGH",
            "metrics": {"cpu": 94, "rtt": 280},
            "timestamp": "2026-07-18T20:00:00Z",
        }
        accepted = self.service.accept_alert(alert, "model")
        self.assertEqual(accepted["status"], "accepted")
        result = await self.service.process_run(accepted["run_id"])
        self.assertEqual(result["status"], "open")

        incident = self.database.get_incident(accepted["incident_id"])
        self.assertEqual(incident["status"], "open")
        self.assertEqual(incident["rca"]["evidence_status"]["dynatrace"], "ok")
        self.assertEqual(incident["rca"]["evidence_status"]["remedy"], "ok")

        completed_nodes = [
            event["node"]
            for event in self.database.list_events(accepted["run_id"])
            if event["status"] == "completed"
        ]
        self.assertEqual(
            completed_nodes,
            [
                "validate_alert",
                "remedy_agent",
                "dynatrace_agent",
                "historical_rag",
                "llm_summary",
                "persist_incident",
            ],
        )
        memories = self.database.list_memories(memory_type="episodic")
        self.assertEqual(memories[0]["incident_id"], accepted["incident_id"])

    async def test_cross_source_deduplication(self):
        alert = {
            "service": "payments",
            "title": "Latency alert",
            "metrics": {"rtt": 500},
            "timestamp": "2026-07-18T20:04:00Z",
        }
        first = self.service.accept_alert(alert, "model")
        second = self.service.accept_alert(alert, "email")
        self.assertEqual(first["status"], "accepted")
        self.assertEqual(second["status"], "deduplicated")
        self.assertEqual(first["incident_id"], second["incident_id"])

    async def test_chat_persists_short_and_episodic_context(self):
        answer = await self.service.chat("What happened to nats-streaming?")
        self.assertTrue(answer["session_id"].startswith("CHAT-"))
        self.assertEqual(answer["evidence"]["dynatrace"]["status"], "ok")
        messages = self.database.list_messages(answer["session_id"])
        self.assertEqual([item["role"] for item in messages], ["user", "assistant"])


if __name__ == "__main__":
    unittest.main()
