"""Compatibility facade for callers from the original SREAgent prototype."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent / "src"))

from sreagent.database import database
from sreagent.service import SREAgentService


_service = SREAgentService(database=database)
_service.initialize()


def run_rca(alert: dict[str, Any], source: str = "model") -> dict[str, Any]:
    accepted = _service.accept_alert(alert, source)
    if accepted["status"] == "deduplicated":
        return accepted
    state = asyncio.run(_service.process_run(accepted["run_id"]))
    return {
        "incident_id": accepted["incident_id"],
        "run_id": accepted["run_id"],
        "status": state.get("status"),
        "rca": state.get("rca", {}),
    }


def chat(session_id: str, question: str) -> dict[str, Any]:
    return asyncio.run(_service.chat(question, session_id))


def incidents(limit: int = 50) -> list[dict[str, Any]]:
    return database.list_incidents(limit)
