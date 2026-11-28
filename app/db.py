from __future__ import annotations

import base64
import hashlib
import os
import secrets
import sqlite3
import string
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from .config import settings

AMBIGUOUS = set("O0I1")
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _fernet() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.app_secret.encode("utf-8")).digest())
    return Fernet(key)


def _hash(value: str) -> str:
    return hashlib.sha256((settings.app_secret + ":" + value).encode("utf-8")).hexdigest()


def _make_code() -> str:
    raw = "".join(secrets.choice(ALPHABET) for _ in range(12))
    return "-".join((raw[:4], raw[4:8], raw[8:]))


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.database_path, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    return conn


@contextmanager
def db() -> Any:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    Path(settings.database_path).parent.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS leases (
                id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL UNIQUE,
                buyer TEXT NOT NULL DEFAULT '',
                minutes INTEGER NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 1,
                description TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                code_hash TEXT NOT NULL,
                code_ciphertext TEXT NOT NULL,
                revoked_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                lease_id TEXT NOT NULL REFERENCES leases(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                revoked_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lease_id TEXT NOT NULL REFERENCES leases(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK(role IN ('user','assistant')),
                content TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_lease ON sessions(lease_id);
            CREATE INDEX IF NOT EXISTS idx_messages_lease ON messages(lease_id, id);
            """
        )


def _row_lease(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def create_lease(
    *, order_id: str, buyer: str, minutes: int, quantity: int = 1,
    description: str = "", expires_at: int | None = None,
) -> dict[str, Any]:
    if not order_id or len(order_id) > 160:
        raise ValueError("order_id is required and must be at most 160 chars")
    if not 1 <= int(minutes) <= 525600:
        raise ValueError("minutes must be between 1 and 525600")
    now = int(time.time())
    expiry = int(expires_at or (now + int(minutes) * 60))
    if expiry <= now:
        raise ValueError("expires_at must be in the future")
    qty = max(1, min(1000, int(quantity)))

    with db() as conn:
        existing = conn.execute("SELECT * FROM leases WHERE order_id=?", (order_id,)).fetchone()
        if existing and existing["status"] == "active" and existing["expires_at"] > now:
            try:
                code = _fernet().decrypt(existing["code_ciphertext"].encode()).decode()
            except (InvalidToken, ValueError):
                code = _make_code()
                conn.execute(
                    "UPDATE leases SET code_hash=?, code_ciphertext=? WHERE id=?",
                    (_hash(code), _fernet().encrypt(code.encode()).decode(), existing["id"]),
                )
            return {"lease_id": existing["id"], "access_code": code, "expires_at": existing["expires_at"], "created": False}

        lease_id = "lease_" + uuid.uuid4().hex
        code = _make_code()
        conn.execute(
            """INSERT INTO leases
            (id,order_id,buyer,minutes,quantity,description,created_at,expires_at,status,code_hash,code_ciphertext)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(order_id) DO UPDATE SET
              id=excluded.id,buyer=excluded.buyer,minutes=excluded.minutes,quantity=excluded.quantity,
              description=excluded.description,created_at=excluded.created_at,expires_at=excluded.expires_at,
              status='active',code_hash=excluded.code_hash,code_ciphertext=excluded.code_ciphertext,revoked_at=NULL
            """,
            (lease_id, order_id, buyer[:160], int(minutes), qty, description[:1000], now, expiry,
             "active", _hash(code), _fernet().encrypt(code.encode()).decode()),
        )
        return {"lease_id": lease_id, "access_code": code, "expires_at": expiry, "created": True}


def revoke_lease(lease_id: str, reason: str = "manual") -> bool:
    now = int(time.time())
    with db() as conn:
        row = conn.execute("SELECT id FROM leases WHERE id=?", (lease_id,)).fetchone()
        if not row:
            return False
        conn.execute("UPDATE leases SET status='revoked', revoked_at=? WHERE id=?", (now, lease_id))
        conn.execute("UPDATE sessions SET revoked_at=? WHERE lease_id=? AND revoked_at IS NULL", (now, lease_id))
        return True


def revoke_expired() -> int:
    now = int(time.time())
    with db() as conn:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM leases WHERE status='active' AND expires_at<=?", (now,)
        ).fetchall()]
        if ids:
            conn.executemany("UPDATE leases SET status='expired' WHERE id=?", [(x,) for x in ids])
            conn.executemany("UPDATE sessions SET revoked_at=? WHERE lease_id=? AND revoked_at IS NULL", [(now, x) for x in ids])
        return len(ids)


def redeem_code(code: str) -> tuple[str, dict[str, Any]] | None:
    normalized = "".join(ch for ch in code.upper() if ch.isalnum())
    if len(normalized) != 12:
        return None
    formatted = "-".join((normalized[:4], normalized[4:8], normalized[8:]))
    now = int(time.time())
    with db() as conn:
        row = conn.execute("SELECT * FROM leases WHERE code_hash=?", (_hash(formatted),)).fetchone()
        if not row or row["status"] != "active" or row["expires_at"] <= now:
            return None
        # One active browser session per lease. A new successful login invalidates the old one.
        conn.execute("UPDATE sessions SET revoked_at=? WHERE lease_id=? AND revoked_at IS NULL", (now, row["id"]))
        token = secrets.token_urlsafe(36)
        conn.execute(
            "INSERT INTO sessions(id,lease_id,token_hash,created_at,expires_at) VALUES(?,?,?,?,?)",
            (uuid.uuid4().hex, row["id"], _hash(token), now, row["expires_at"]),
        )
        return token, {"lease_id": row["id"], "expires_at": row["expires_at"], "buyer": row["buyer"]}


def get_session(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    now = int(time.time())
    with db() as conn:
        row = conn.execute(
            """SELECT s.id AS session_id, s.lease_id, s.expires_at AS session_expires_at,
                      l.expires_at, l.status, l.buyer
               FROM sessions s JOIN leases l ON l.id=s.lease_id
               WHERE s.token_hash=? AND s.revoked_at IS NULL""",
            (_hash(token),),
        ).fetchone()
        if not row or row["status"] != "active" or row["expires_at"] <= now or row["session_expires_at"] <= now:
            return None
        return dict(row)


def logout_session(token: str | None) -> None:
    if not token:
        return
    with db() as conn:
        conn.execute("UPDATE sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL", (int(time.time()), _hash(token)))


def add_message(lease_id: str, role: str, content: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO messages(lease_id,role,content,created_at) VALUES(?,?,?,?)",
            (lease_id, role, content[:12000], int(time.time())),
        )
        # Retain only the latest 30 entries per lease.
        conn.execute(
            "DELETE FROM messages WHERE lease_id=? AND id NOT IN (SELECT id FROM messages WHERE lease_id=? ORDER BY id DESC LIMIT 30)",
            (lease_id, lease_id),
        )


def get_history(lease_id: str, limit: int = 20) -> list[dict[str, str]]:
    with db() as conn:
        rows = conn.execute(
            "SELECT role,content FROM messages WHERE lease_id=? ORDER BY id DESC LIMIT ?",
            (lease_id, max(1, min(30, limit))),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def clear_history(lease_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM messages WHERE lease_id=?", (lease_id,))


def list_active_leases(limit: int = 30) -> list[dict[str, Any]]:
    now = int(time.time())
    revoke_expired()
    with db() as conn:
        rows = conn.execute(
            "SELECT id,order_id,buyer,minutes,created_at,expires_at,status FROM leases WHERE status='active' ORDER BY expires_at LIMIT ?",
            (max(1, min(100, limit)),),
        ).fetchall()
    return [dict(r) for r in rows if r["expires_at"] > now]


def stats() -> dict[str, int]:
    revoke_expired()
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM leases").fetchone()["c"]
        active = conn.execute("SELECT COUNT(*) c FROM leases WHERE status='active'").fetchone()["c"]
        expired = conn.execute("SELECT COUNT(*) c FROM leases WHERE status='expired'").fetchone()["c"]
        revoked = conn.execute("SELECT COUNT(*) c FROM leases WHERE status='revoked'").fetchone()["c"]
    return {"total": total, "active": active, "expired": expired, "revoked": revoked}


def get_lease(lease_id: str) -> dict[str, Any] | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
    return dict(row) if row else None
