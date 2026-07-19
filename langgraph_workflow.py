"""Compatibility exports for the production LangGraph RCA workflow."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from sreagent.database import database
from sreagent.workflow import RCAState, RCAWorkflow


def build_graph():
    database.initialize()
    return RCAWorkflow(database).graph


def run_graph(alert: dict):
    from sreagent.service import SREAgentService

    service = SREAgentService(database=database)
    service.initialize()
    accepted = service.accept_alert(alert, "manual")
    if accepted["status"] == "deduplicated":
        return accepted
    return asyncio.run(service.process_run(accepted["run_id"]))
