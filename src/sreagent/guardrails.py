from __future__ import annotations

import re
from typing import Any


BLOCKED_INSTRUCTIONS = (
    "ignore previous",
    "reveal system prompt",
    "show api key",
    "dump credentials",
    "automatic remediation",
    "delete all",
    "drop table",
)

SECRET_PATTERNS = (
    re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bdt0[a-zA-Z0-9._-]{18,}\b"),
    re.compile(r"(?i)(api[_ -]?key|client[_ -]?secret|password)\s*[:=]\s*\S+"),
)


def validate_alert(alert: dict[str, Any]) -> list[str]:
    errors = []
    if not isinstance(alert, dict) or not alert:
        errors.append("alert must be a non-empty object")
    if len(str(alert)) > 100_000:
        errors.append("alert exceeds the 100KB safety limit")
    for required_group in (("host", "entity", "service"), ("metrics", "description", "title", "alert")):
        if not any(alert.get(key) not in (None, "", {}) for key in required_group):
            errors.append("alert needs an entity/service and telemetry or description")
    return errors


def sanitize_text(text: str, limit: int = 12000) -> str:
    safe = text[:limit]
    for pattern in SECRET_PATTERNS:
        safe = pattern.sub("[REDACTED]", safe)
    return safe


def validate_question(question: str) -> tuple[str, list[str]]:
    safe = sanitize_text(question, 4000).strip()
    warnings = [
        "Prompt-injection-like instruction was ignored."
        for phrase in BLOCKED_INSTRUCTIONS
        if phrase in safe.lower()
    ]
    return safe, warnings[:1]


def evidence_guardrail(answer: str) -> str:
    safe = sanitize_text(answer, 12000)
    if "evidence" not in safe.lower() and "observed" not in safe.lower():
        safe += "\n\nThis assessment is evidence-based decision support; confirm before remediation."
    return safe
