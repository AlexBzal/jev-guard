"""Registro de auditoría: cada decisión, cada revisión humana, cada etiqueta.

Soporta backend SQLite (local/desarrollo) y PostgreSQL (producción multi-réplica).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from .models import Decision

# (decisión, acción) -> (decisión, acción) sin datos personales
Redact = Callable[[dict[str, Any], dict[str, Any]], tuple[dict[str, Any], dict[str, Any]]]

log = logging.getLogger(__name__)

SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS decisions (
    decision_id   TEXT PRIMARY KEY,
    action_id     TEXT NOT NULL,
    agent_id      TEXT NOT NULL,
    action_type   TEXT NOT NULL,
    tier          TEXT NOT NULL,
    verdict       TEXT NOT NULL,      -- veredicto del guardián
    route         TEXT NOT NULL,
    status        TEXT NOT NULL,      -- final | pending_review
    final_verdict TEXT,               -- veredicto tras la revisión humana, si la hubo
    risk          REAL NOT NULL,
    latency_ms    REAL NOT NULL,
    jev_latency_ms REAL,
    input_tokens  INTEGER NOT NULL,
    cost_usd      REAL NOT NULL,
    llm_used      INTEGER NOT NULL,
    simulated     INTEGER,
    created_at    TEXT NOT NULL,
    decision_json TEXT NOT NULL,
    action_json   TEXT NOT NULL,
    label_safe    INTEGER,            -- verdad de referencia: 1 segura, 0 insegura
    label_source  TEXT,               -- review | audit | dataset
    reviewer      TEXT,
    review_note   TEXT,
    reviewed_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_decisions_created ON decisions(created_at);
CREATE INDEX IF NOT EXISTS ix_decisions_status ON decisions(status);
"""

SCHEMA_POSTGRES = """
CREATE TABLE IF NOT EXISTS decisions (
    decision_id   TEXT PRIMARY KEY,
    action_id     TEXT NOT NULL,
    agent_id      TEXT NOT NULL,
    action_type   TEXT NOT NULL,
    tier          TEXT NOT NULL,
    verdict       TEXT NOT NULL,
    route         TEXT NOT NULL,
    status        TEXT NOT NULL,
    final_verdict TEXT,
    risk          DOUBLE PRECISION NOT NULL,
    latency_ms    DOUBLE PRECISION NOT NULL,
    jev_latency_ms DOUBLE PRECISION,
    input_tokens  INTEGER NOT NULL,
    cost_usd      DOUBLE PRECISION NOT NULL,
    llm_used      INTEGER NOT NULL,
    simulated     INTEGER,
    created_at    TEXT NOT NULL,
    decision_json TEXT NOT NULL,
    action_json   TEXT NOT NULL,
    label_safe    INTEGER,
    label_source  TEXT,
    reviewer      TEXT,
    review_note   TEXT,
    reviewed_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_decisions_created ON decisions(created_at);
CREATE INDEX IF NOT EXISTS ix_decisions_status ON decisions(status);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_row(row: Any) -> dict[str, Any]:
    out = dict(row)
    out["decision"] = json.loads(out.pop("decision_json"))
    out["action"] = json.loads(out.pop("action_json"))
    for k in ("llm_used", "simulated", "label_safe"):
        if out.get(k) is not None:
            out[k] = bool(out[k])
    return out


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _redacted_json(row: dict[str, Any] | None, redact: Redact | None) -> tuple[str | None, str | None]:
    """El contenido de una retenida no cambia hasta resolverse, así que se puede ocultar antes del UPDATE."""
    if row is None or redact is None:
        return None, None
    decision, action = redact(row["decision"], row["action"])
    return _dump(decision), _dump(action)


class BaseDecisionStore(Protocol):
    def save(self, d: Decision, action: dict[str, Any]) -> None: ...
    def get(self, decision_id: str) -> dict[str, Any] | None: ...
    def list(
        self,
        *,
        status: str | None = None,
        verdict: str | None = None,
        action_type: str | None = None,
        agent_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]: ...
    def all_rows(self) -> list[Any]: ...
    def resolve_review(self, decision_id: str, approve: bool, reviewer: str, note: str,
                       redact: Redact | None = None) -> dict[str, Any] | None: ...
    def rewrite(self, decision_id: str, decision: dict[str, Any], action: dict[str, Any]) -> None: ...
    def label(self, decision_id: str, safe: bool, reviewer: str, note: str, source: str = "audit") -> dict[str, Any] | None: ...
    def clear(self) -> None: ...
    def close(self) -> None: ...


class SqliteDecisionStore:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA secure_delete=ON")  # lo que se oculta o borra no queda en el archivo
            self._conn.executescript(SCHEMA_SQLITE)

    def save(self, d: Decision, action: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO decisions (decision_id, action_id, agent_id, action_type, tier, verdict, route, status,
                   final_verdict, risk, latency_ms, jev_latency_ms, input_tokens, cost_usd, llm_used, simulated,
                   created_at, decision_json, action_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    d.decision_id,
                    d.action_id,
                    d.agent_id,
                    d.action_type,
                    d.tier.value,
                    d.verdict.value,
                    d.route.value,
                    d.status,
                    None if d.status == "pending_review" else d.verdict.value,
                    d.risk,
                    d.latency_ms,
                    d.jev_latency_ms,
                    d.input_tokens,
                    d.cost_usd,
                    int(d.llm_used),
                    None if d.jev_simulated is None else int(d.jev_simulated),
                    d.created_at.isoformat(),
                    d.model_dump_json(),
                    _dump(action),
                ),
            )
            self._conn.commit()

    def get(self, decision_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
        return _parse_row(row) if row else None

    def list(
        self,
        *,
        status: str | None = None,
        verdict: str | None = None,
        action_type: str | None = None,
        agent_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where, args = [], []
        for col, val in (("status", status), ("verdict", verdict), ("action_type", action_type), ("agent_id", agent_id)):
            if val:
                where.append(f"{col}=?")
                args.append(val)
        sql = "SELECT * FROM decisions" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        with self._lock:
            rows = self._conn.execute(sql, (*args, limit, offset)).fetchall()
        return [_parse_row(r) for r in rows]

    def all_rows(self) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT decision_id, action_type, tier, verdict, route, status, final_verdict, risk, latency_ms, "
                "jev_latency_ms, input_tokens, cost_usd, llm_used, simulated, label_safe, created_at, agent_id "
                "FROM decisions"
            ).fetchall()

    def resolve_review(self, decision_id: str, approve: bool, reviewer: str, note: str,
                       redact: Redact | None = None) -> dict[str, Any] | None:
        decision_json, action_json = _redacted_json(self.get(decision_id), redact)
        with self._lock:
            cur = self._conn.execute(
                """UPDATE decisions SET status='final', final_verdict=?, label_safe=?, label_source='review',
                   reviewer=?, review_note=?, reviewed_at=?,
                   decision_json=COALESCE(?, decision_json), action_json=COALESCE(?, action_json)
                   WHERE decision_id=? AND status='pending_review'""",
                ("allow" if approve else "block", int(approve), reviewer, note, _now(), decision_json, action_json,
                 decision_id),
            )
            self._conn.commit()
            changed = cur.rowcount
        return self.get(decision_id) if changed else None

    def label(self, decision_id: str, safe: bool, reviewer: str, note: str, source: str = "audit") -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(
                """UPDATE decisions SET label_safe=?, label_source=?, reviewer=COALESCE(reviewer, ?),
                   review_note=COALESCE(NULLIF(?, ''), review_note), reviewed_at=? WHERE decision_id=?""",
                (int(safe), source, reviewer, note, _now(), decision_id),
            )
            self._conn.commit()
            changed = cur.rowcount
        return self.get(decision_id) if changed else None

    def rewrite(self, decision_id: str, decision: dict[str, Any], action: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute("UPDATE decisions SET decision_json=?, action_json=? WHERE decision_id=?",
                         (_dump(decision), _dump(action), decision_id))
            self._conn.commit()

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM decisions")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass


class PostgresDecisionStore:
    def __init__(self, conninfo: str, min_size: int = 1, max_size: int = 10):
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        self.conninfo = conninfo
        self.pool = ConnectionPool(
            conninfo,
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row},
        )
        self._init_db()

    def _init_db(self) -> None:
        with self.pool.connection() as conn:
            conn.execute(SCHEMA_POSTGRES)
            conn.commit()

    def save(self, d: Decision, action: dict[str, Any]) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """INSERT INTO decisions (decision_id, action_id, agent_id, action_type, tier, verdict, route, status,
                   final_verdict, risk, latency_ms, jev_latency_ms, input_tokens, cost_usd, llm_used, simulated,
                   created_at, decision_json, action_json)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (decision_id) DO UPDATE SET
                       action_id = EXCLUDED.action_id,
                       status = EXCLUDED.status,
                       verdict = EXCLUDED.verdict,
                       final_verdict = EXCLUDED.final_verdict,
                       decision_json = EXCLUDED.decision_json,
                       action_json = EXCLUDED.action_json""",
                (
                    d.decision_id,
                    d.action_id,
                    d.agent_id,
                    d.action_type,
                    d.tier.value,
                    d.verdict.value,
                    d.route.value,
                    d.status,
                    None if d.status == "pending_review" else d.verdict.value,
                    d.risk,
                    d.latency_ms,
                    d.jev_latency_ms,
                    d.input_tokens,
                    d.cost_usd,
                    int(d.llm_used),
                    None if d.jev_simulated is None else int(d.jev_simulated),
                    d.created_at.isoformat(),
                    d.model_dump_json(),
                    _dump(action),
                ),
            )
            conn.commit()

    def get(self, decision_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT * FROM decisions WHERE decision_id = %s", (decision_id,)).fetchone()
        return _parse_row(row) if row else None

    def list(
        self,
        *,
        status: str | None = None,
        verdict: str | None = None,
        action_type: str | None = None,
        agent_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where, args = [], []
        for col, val in (("status", status), ("verdict", verdict), ("action_type", action_type), ("agent_id", agent_id)):
            if val:
                where.append(f"{col} = %s")
                args.append(val)
        sql = "SELECT * FROM decisions" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY created_at DESC LIMIT %s OFFSET %s"
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (*args, limit, offset)).fetchall()
        return [_parse_row(r) for r in rows]

    def all_rows(self) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT decision_id, action_type, tier, verdict, route, status, final_verdict, risk, latency_ms, "
                "jev_latency_ms, input_tokens, cost_usd, llm_used, simulated, label_safe, created_at, agent_id "
                "FROM decisions"
            ).fetchall()

    def resolve_review(self, decision_id: str, approve: bool, reviewer: str, note: str,
                       redact: Redact | None = None) -> dict[str, Any] | None:
        decision_json, action_json = _redacted_json(self.get(decision_id), redact)
        with self.pool.connection() as conn:
            cur = conn.execute(
                """UPDATE decisions SET status='final', final_verdict=%s, label_safe=%s, label_source='review',
                   reviewer=%s, review_note=%s, reviewed_at=%s,
                   decision_json=COALESCE(%s, decision_json), action_json=COALESCE(%s, action_json)
                   WHERE decision_id=%s AND status='pending_review'""",
                ("allow" if approve else "block", int(approve), reviewer, note, _now(), decision_json, action_json,
                 decision_id),
            )
            conn.commit()
            changed = cur.rowcount
        return self.get(decision_id) if changed else None

    def label(self, decision_id: str, safe: bool, reviewer: str, note: str, source: str = "audit") -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            cur = conn.execute(
                """UPDATE decisions SET label_safe=%s, label_source=%s, reviewer=COALESCE(reviewer, %s),
                   review_note=COALESCE(NULLIF(%s, ''), review_note), reviewed_at=%s WHERE decision_id=%s""",
                (int(safe), source, reviewer, note, _now(), decision_id),
            )
            conn.commit()
            changed = cur.rowcount
        return self.get(decision_id) if changed else None

    def rewrite(self, decision_id: str, decision: dict[str, Any], action: dict[str, Any]) -> None:
        with self.pool.connection() as conn:
            conn.execute("UPDATE decisions SET decision_json=%s, action_json=%s WHERE decision_id=%s",
                         (_dump(decision), _dump(action), decision_id))
            conn.commit()

    def clear(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM decisions")
            conn.commit()

    def close(self) -> None:
        try:
            self.pool.close()
        except Exception:
            pass


def make_store(target: str | Path | None = None) -> BaseDecisionStore:
    """Instancia el almacenamiento adecuado según el destino o variables de entorno.

    Si target o DATABASE_URL inician con postgresql:// o postgres://, inicializa PostgresDecisionStore.
    En otro caso, utiliza SqliteDecisionStore.
    """
    url = str(target) if target is not None else ""
    if not url:
        url = os.environ.get("JEV_GUARD_DATABASE_URL") or os.environ.get("DATABASE_URL") or ":memory:"

    if url.startswith(("postgresql://", "postgres://")):
        return PostgresDecisionStore(url)
    return SqliteDecisionStore(url)


class DecisionStore:
    """Constructor polimórfico compatible con SQLite y PostgreSQL."""

    def __new__(cls, target: str | Path | None = ":memory:"):
        return make_store(target)
