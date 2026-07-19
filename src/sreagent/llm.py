from __future__ import annotations

import json
import os
from typing import Any

from .config import settings
from .guardrails import evidence_guardrail, sanitize_text
from .telemetry import metrics, span


def _compact(value: Any, budget: int | None = None) -> str:
    budget = budget or settings.prompt_char_budget
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, separators=(",", ":"), default=str)
    if len(text) <= budget:
        return text
    head = int(budget * 0.72)
    tail = budget - head
    return text[:head] + "...[context compressed]..." + text[-tail:]


class LLMAdapter:
    def __init__(self, provider: str | None = None):
        self.provider = (provider or settings.llm_provider).lower()

    def _groq(self, system: str, prompt: str, max_tokens: int) -> str:
        from groq import Groq

        client = Groq(api_key=os.environ["GROQ_API_KEY"])
        response = client.chat.completions.create(
            model=settings.groq_model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_completion_tokens=max_tokens,
            top_p=0.9,
        )
        return response.choices[0].message.content or "No answer returned."

    def complete(self, system: str, prompt: str, fallback: str, max_tokens: int = 700) -> str:
        safe_prompt = sanitize_text(_compact(prompt), settings.prompt_char_budget)
        metrics.increment("llm.requests")
        metrics.increment("llm.prompt_chars", len(safe_prompt))
        with span("llm.complete", provider=self.provider):
            if self.provider == "groq" and os.getenv("GROQ_API_KEY"):
                return evidence_guardrail(self._groq(system, safe_prompt, max_tokens))
            return evidence_guardrail(fallback)

    def summarize_rca(
        self,
        alert: dict[str, Any],
        remedy: dict[str, Any],
        dynatrace: dict[str, Any],
        similar: list[dict[str, Any]],
    ) -> str:
        evidence = {
            "alert": alert,
            "remedy_last_24h": remedy,
            "dynatrace": dynatrace,
            "similar_incidents": similar,
        }
        changes = remedy.get("records", [])
        problems = dynatrace.get("problems", [])
        metric_count = len(dynatrace.get("metrics", []))
        fallback = (
            f"Observed an alert for {alert.get('service') or alert.get('host') or alert.get('entity') or 'unknown service'}. "
            f"Dynatrace returned {metric_count} metric result set(s) and {len(problems)} related problem(s). "
            f"Remedy returned {len(changes)} record(s) from the last 24 hours; "
            f"{len(similar)} similar historical incident(s) were retrieved. "
            "No causal relationship is confirmed without matching timestamps and entity evidence."
        )
        return self.complete(
            "You are an evidence-only SRE RCA analyst. Do not invent evidence, expose secrets, or execute remediation. Clearly separate observations, likely correlation, uncertainty, and next safe validation steps.",
            "Create a concise RCA from this compressed evidence:\n" + _compact(evidence),
            fallback,
        )

    def answer_chat(
        self,
        question: str,
        short_memory: list[dict[str, Any]],
        long_memory: str,
        episodes: list[dict[str, Any]],
        dynatrace: dict[str, Any],
        remedy: dict[str, Any],
    ) -> str:
        context = {
            "question": question,
            "short_term_messages": short_memory,
            "long_term_summary": long_memory,
            "episodic_incidents": episodes,
            "live_dynatrace_evidence": dynatrace,
            "recent_remedy_records": remedy,
        }
        fallback = (
            f"I checked the available SRE evidence for: {question}\n\n"
            f"Dynatrace status: {dynatrace.get('status', 'unknown')}; "
            f"related historical incidents: {len(episodes)}; "
            f"recent Remedy records: {len(remedy.get('records', []))}. "
            "The available evidence does not establish a confirmed root cause."
        )
        return self.complete(
            "You are SREBot. Answer only from supplied Dynatrace, Remedy, incident, and conversation evidence. Cite incident IDs when useful. State uncertainty. Never execute or claim remediation.",
            _compact(context),
            fallback,
            max_tokens=800,
        )
