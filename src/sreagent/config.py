from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    database_url: str
    dynatrace_mcp_url: str
    remedy_mcp_url: str
    llm_provider: str
    groq_model: str
    mcp_timeout_seconds: float
    dedup_window_minutes: int
    short_memory_messages: int
    rag_limit: int
    prompt_char_budget: int
    dynatrace_mock: bool
    remedy_mock: bool
    remedy_seed_demo: bool

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.getenv(
                "SREAGENT_DB_URL",
                "sqlite:///data/sreagent_workflow.db",
            ),
            dynatrace_mcp_url=os.getenv(
                "DYNATRACE_MCP_URL", "http://127.0.0.1:8002/mcp"
            ),
            remedy_mcp_url=os.getenv(
                "REMEDY_MCP_URL", "http://127.0.0.1:8003/mcp"
            ),
            llm_provider=os.getenv("SREAGENT_LLM_PROVIDER", "local").lower(),
            groq_model=os.getenv("GROQ_MODEL", "llama-3.1-8b-instant"),
            mcp_timeout_seconds=float(os.getenv("MCP_TIMEOUT_SECONDS", "20")),
            dedup_window_minutes=int(os.getenv("DEDUP_WINDOW_MINUTES", "30")),
            short_memory_messages=int(os.getenv("SHORT_MEMORY_MESSAGES", "12")),
            rag_limit=int(os.getenv("RAG_LIMIT", "5")),
            prompt_char_budget=int(os.getenv("PROMPT_CHAR_BUDGET", "12000")),
            dynatrace_mock=_bool("DYNATRACE_MOCK_MODE", False),
            remedy_mock=_bool("REMEDY_MOCK_MODE", True),
            remedy_seed_demo=_bool("REMEDY_SEED_DEMO", False),
        )


settings = Settings.from_env()
