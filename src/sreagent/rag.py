from __future__ import annotations

import json
import re
from typing import Any

from .database import Database


STOP_WORDS = {
    "the", "and", "for", "with", "from", "that", "this", "what", "when",
    "where", "have", "has", "was", "were", "are", "our", "about", "into",
    "any", "can", "could", "would", "should", "incident", "alert",
}


def terms(text: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9_.-]{3,}", text.lower())
        if token not in STOP_WORDS
    }


class IncidentRetriever:
    """Small agentic retriever over PostgreSQL-backed incident episodes.

    It routes broad questions to recent incidents and entity/service questions to
    lexical + metadata scoring. This is deterministic and does not require a
    separate vector database for the initial deployment.
    """

    def __init__(self, database: Database):
        self.database = database

    def retrieve(
        self,
        query: str,
        alert: dict[str, Any] | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        candidates = self.database.list_incidents(limit=200)
        query_terms = terms(query + " " + json.dumps(alert or {}, default=str))
        service = str((alert or {}).get("service") or (alert or {}).get("host") or "").lower()
        scored = []
        for incident in candidates:
            document = json.dumps(
                {
                    "service": incident.get("service"),
                    "severity": incident.get("severity"),
                    "alert": incident.get("alert", {}),
                    "rca": incident.get("rca", {}),
                },
                default=str,
            )
            document_terms = terms(document)
            overlap = len(query_terms & document_terms)
            service_bonus = 4 if service and service in document.lower() else 0
            completed_bonus = 1 if incident.get("status") in {"open", "resolved"} else 0
            score = overlap + service_bonus + completed_bonus
            if score or not query_terms:
                scored.append((score, incident))
        scored.sort(key=lambda item: (item[0], item[1].get("created_at", "")), reverse=True)
        return [
            {
                "incident_id": incident["id"],
                "service": incident.get("service"),
                "severity": incident.get("severity"),
                "status": incident.get("status"),
                "summary": incident.get("rca", {}).get("summary", ""),
                "created_at": incident.get("created_at"),
                "score": score,
            }
            for score, incident in scored[:limit]
        ]
