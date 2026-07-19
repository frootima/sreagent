from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


AlertSource = Literal["model", "webhook", "email", "manual"]


class AlertEnvelope(BaseModel):
    source: AlertSource = "webhook"
    alert: dict[str, Any]
    correlation_id: str | None = None

    @field_validator("alert")
    @classmethod
    def alert_must_not_be_empty(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not value:
            raise ValueError("alert payload cannot be empty")
        return value


class ChatRequest(BaseModel):
    session_id: str | None = None
    question: str = Field(min_length=2, max_length=4000)
    incident_id: str | None = None


class RemedyRecordInput(BaseModel):
    record_type: Literal["incident", "change", "work_order", "crq", "task"]
    title: str = Field(min_length=2, max_length=240)
    status: str = Field(default="open", max_length=80)
    service: str = Field(default="unknown", max_length=160)
    description: str = Field(default="", max_length=5000)
    implemented_at: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("implemented_at")
    @classmethod
    def valid_timestamp(cls, value: str | None) -> str | None:
        if not value:
            return None
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value


class FeedbackInput(BaseModel):
    rating: Literal["up", "down"]
    comment: str = Field(default="", max_length=2000)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
