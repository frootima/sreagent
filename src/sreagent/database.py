from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import settings
from .contracts import utc_now


SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL,
    service TEXT NOT NULL,
    alert_json TEXT NOT NULL,
    rca_json TEXT NOT NULL DEFAULT '{}',
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_runs (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    current_node TEXT NOT NULL,
    state_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    completed_at TEXT,
    FOREIGN KEY (incident_id) REFERENCES incidents(id)
);
CREATE TABLE IF NOT EXISTS workflow_events (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    incident_id TEXT NOT NULL,
    node TEXT NOT NULL,
    status TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES workflow_runs(id)
);
CREATE TABLE IF NOT EXISTS remedy_records (
    id TEXT PRIMARY KEY,
    record_type TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    service TEXT NOT NULL,
    description TEXT NOT NULL,
    implemented_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    short_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES chat_sessions(id)
);
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    incident_id TEXT,
    memory_type TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback (
    id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    rating TEXT NOT NULL,
    comment TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_incidents_created ON incidents(created_at);
CREATE INDEX IF NOT EXISTS idx_events_run_created ON workflow_events(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_remedy_service_time ON remedy_records(service, implemented_at);
CREATE INDEX IF NOT EXISTS idx_messages_session_time ON chat_messages(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_memories_type_time ON memories(memory_type, created_at);
"""


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    decoded = dict(row)
    for key in list(decoded):
        if key.endswith("_json"):
            target = key.removesuffix("_json")
            try:
                decoded[target] = json.loads(decoded.pop(key) or "{}")
            except (TypeError, json.JSONDecodeError):
                decoded[target] = decoded.pop(key)
    return decoded


class Database:
    def __init__(self, url: str | None = None):
        self.url = url or settings.database_url
        self.postgres = self.url.startswith(("postgres://", "postgresql://"))

    @contextmanager
    def connection(self) -> Iterator[Any]:
        if self.postgres:
            import psycopg
            from psycopg.rows import dict_row

            connection = psycopg.connect(self.url, row_factory=dict_row)
        else:
            path = self.url.removeprefix("sqlite:///")
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(path, timeout=30)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA journal_mode=WAL")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.postgres else sql

    def initialize(self) -> None:
        with self.connection() as connection:
            if self.postgres:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        connection.execute(statement)
            else:
                connection.executescript(SCHEMA)

    def execute(self, sql: str, values: tuple[Any, ...] = ()) -> None:
        with self.connection() as connection:
            connection.execute(self._sql(sql), values)

    def fetch_one(self, sql: str, values: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self.connection() as connection:
            row = connection.execute(self._sql(sql), values).fetchone()
            return _decode(dict(row)) if row else None

    def fetch_all(self, sql: str, values: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.connection() as connection:
            rows = connection.execute(self._sql(sql), values).fetchall()
            return [_decode(dict(row)) for row in rows]

    def create_incident(
        self,
        fingerprint: str,
        source: str,
        severity: str,
        service: str,
        alert: dict[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        existing = self.fetch_one(
            "SELECT * FROM incidents WHERE fingerprint=?", (fingerprint,)
        )
        if existing:
            self.execute(
                "UPDATE incidents SET duplicate_count=duplicate_count+1, updated_at=? WHERE id=?",
                (utc_now(), existing["id"]),
            )
            existing["duplicate_count"] = int(existing.get("duplicate_count", 0)) + 1
            return existing, False
        incident_id = "INC-" + uuid.uuid4().hex[:12].upper()
        now = utc_now()
        self.execute(
            """INSERT INTO incidents
            (id,fingerprint,source,severity,status,service,alert_json,rca_json,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                incident_id,
                fingerprint,
                source,
                severity,
                "investigating",
                service,
                json.dumps(alert, default=str),
                "{}",
                now,
                now,
            ),
        )
        return self.get_incident(incident_id) or {}, True

    def get_incident(self, incident_id: str) -> dict[str, Any] | None:
        return self.fetch_one("SELECT * FROM incidents WHERE id=?", (incident_id,))

    def list_incidents(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.fetch_all(
            "SELECT * FROM incidents ORDER BY created_at DESC LIMIT ?", (limit,)
        )

    def complete_incident(self, incident_id: str, rca: dict[str, Any], status: str) -> None:
        self.execute(
            "UPDATE incidents SET rca_json=?,status=?,updated_at=? WHERE id=?",
            (json.dumps(rca, default=str), status, utc_now(), incident_id),
        )

    def create_run(self, incident_id: str, source: str) -> dict[str, Any]:
        run_id = "RUN-" + uuid.uuid4().hex[:12].upper()
        now = utc_now()
        self.execute(
            """INSERT INTO workflow_runs
            (id,incident_id,source,status,current_node,state_json,started_at)
            VALUES(?,?,?,?,?,?,?)""",
            (run_id, incident_id, source, "running", "queued", "{}", now),
        )
        return self.get_run(run_id) or {}

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        return self.fetch_one("SELECT * FROM workflow_runs WHERE id=?", (run_id,))

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.fetch_all(
            "SELECT * FROM workflow_runs ORDER BY started_at DESC LIMIT ?", (limit,)
        )

    def update_run(
        self,
        run_id: str,
        node: str,
        status: str = "running",
        state: dict[str, Any] | None = None,
    ) -> None:
        completed = utc_now() if status in {"completed", "failed"} else None
        self.execute(
            """UPDATE workflow_runs SET current_node=?,status=?,state_json=?,completed_at=?
            WHERE id=?""",
            (node, status, json.dumps(state or {}, default=str), completed, run_id),
        )

    def add_event(
        self,
        run_id: str,
        incident_id: str,
        node: str,
        status: str,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event_id = "EVT-" + uuid.uuid4().hex[:16].upper()
        created = utc_now()
        self.execute(
            """INSERT INTO workflow_events
            (id,run_id,incident_id,node,status,detail_json,created_at)
            VALUES(?,?,?,?,?,?,?)""",
            (
                event_id,
                run_id,
                incident_id,
                node,
                status,
                json.dumps(detail or {}, default=str),
                created,
            ),
        )
        return {
            "id": event_id,
            "run_id": run_id,
            "incident_id": incident_id,
            "node": node,
            "status": status,
            "detail": detail or {},
            "created_at": created,
        }

    def list_events(self, run_id: str) -> list[dict[str, Any]]:
        return self.fetch_all(
            "SELECT * FROM workflow_events WHERE run_id=? ORDER BY created_at", (run_id,)
        )

    def create_remedy_record(self, record: dict[str, Any]) -> dict[str, Any]:
        record_id = record.get("id") or f"{record['record_type'].upper()}-" + uuid.uuid4().hex[:8].upper()
        now = utc_now()
        self.execute(
            """INSERT INTO remedy_records
            (id,record_type,title,status,service,description,implemented_at,metadata_json,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                record_id,
                record["record_type"],
                record["title"],
                record.get("status", "open"),
                record.get("service", "unknown"),
                record.get("description", ""),
                record.get("implemented_at"),
                json.dumps(record.get("metadata", {}), default=str),
                now,
                now,
            ),
        )
        return self.fetch_one("SELECT * FROM remedy_records WHERE id=?", (record_id,)) or {}

    def list_remedy_records(
        self,
        hours: int = 24,
        service: str = "",
        record_type: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        rows = self.fetch_all(
            "SELECT * FROM remedy_records ORDER BY COALESCE(implemented_at,created_at) DESC LIMIT ?",
            (limit,),
        )
        from datetime import datetime, timedelta, timezone

        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        filtered = []
        for row in rows:
            stamp = row.get("implemented_at") or row.get("created_at")
            try:
                instant = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
            if instant < cutoff:
                continue
            if service and service.lower() not in str(row.get("service", "")).lower():
                continue
            if record_type and row.get("record_type") != record_type:
                continue
            filtered.append(row)
        return filtered

    def ensure_session(self, session_id: str, title: str) -> dict[str, Any]:
        existing = self.fetch_one("SELECT * FROM chat_sessions WHERE id=?", (session_id,))
        if existing:
            return existing
        now = utc_now()
        self.execute(
            "INSERT INTO chat_sessions(id,title,short_summary,created_at,updated_at) VALUES(?,?,?,?,?)",
            (session_id, title[:120], "", now, now),
        )
        return self.fetch_one("SELECT * FROM chat_sessions WHERE id=?", (session_id,)) or {}

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        message_id = "MSG-" + uuid.uuid4().hex[:16].upper()
        created = utc_now()
        self.execute(
            """INSERT INTO chat_messages(id,session_id,role,content,metadata_json,created_at)
            VALUES(?,?,?,?,?,?)""",
            (
                message_id,
                session_id,
                role,
                content,
                json.dumps(metadata or {}, default=str),
                created,
            ),
        )
        self.execute(
            "UPDATE chat_sessions SET updated_at=? WHERE id=?", (created, session_id)
        )
        return {
            "id": message_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "metadata": metadata or {},
            "created_at": created,
        }

    def list_messages(self, session_id: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.fetch_all(
            """SELECT * FROM chat_messages WHERE session_id=?
            ORDER BY created_at DESC LIMIT ?""",
            (session_id, limit),
        )
        return list(reversed(rows))

    def list_sessions(self, limit: int = 30) -> list[dict[str, Any]]:
        return self.fetch_all(
            "SELECT * FROM chat_sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
        )

    def update_session_summary(self, session_id: str, summary: str) -> None:
        self.execute(
            "UPDATE chat_sessions SET short_summary=?,updated_at=? WHERE id=?",
            (summary, utc_now(), session_id),
        )

    def add_memory(
        self,
        memory_type: str,
        content: str,
        session_id: str | None = None,
        incident_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        memory_id = "MEM-" + uuid.uuid4().hex[:16].upper()
        created = utc_now()
        self.execute(
            """INSERT INTO memories
            (id,session_id,incident_id,memory_type,content,metadata_json,created_at)
            VALUES(?,?,?,?,?,?,?)""",
            (
                memory_id,
                session_id,
                incident_id,
                memory_type,
                content,
                json.dumps(metadata or {}, default=str),
                created,
            ),
        )
        return {
            "id": memory_id,
            "memory_type": memory_type,
            "content": content,
            "created_at": created,
        }

    def list_memories(
        self,
        session_id: str | None = None,
        memory_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        rows = self.fetch_all("SELECT * FROM memories ORDER BY created_at DESC LIMIT ?", (limit,))
        return [
            row
            for row in rows
            if (not session_id or row.get("session_id") == session_id)
            and (not memory_type or row.get("memory_type") == memory_type)
        ]


database = Database()
