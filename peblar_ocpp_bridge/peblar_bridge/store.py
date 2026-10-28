"""SQLite persistence: settings, transactions and the outbox of OCPP messages.

Transaction messages must survive both a lost CSMS connection and a restart
of the bridge, otherwise sessions (and their kWh) disappear from the CSMS.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transactions (
    local_id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id INTEGER,
    id_tag TEXT NOT NULL,
    meter_start INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    stopped INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    payload TEXT NOT NULL,
    local_tx INTEGER
);
"""


@dataclass(slots=True)
class Transaction:
    """A transaction as known locally."""

    local_id: int
    transaction_id: int | None
    id_tag: str
    meter_start: int
    started_at: str


@dataclass(slots=True)
class OutboxMessage:
    """A queued CP-initiated OCPP call."""

    id: int
    action: str
    payload: dict[str, Any]
    local_tx: int | None


class Store:
    """Small synchronous SQLite wrapper; every write commits immediately."""

    def __init__(self, path: str) -> None:
        self._db = sqlite3.connect(path)
        self._db.executescript(SCHEMA)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def get(self, key: str, default: Any = None) -> Any:
        row = self._db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value: Any) -> None:
        self._db.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )
        self._db.commit()

    def open_transaction(self, id_tag: str, meter_start: int, started_at: str) -> int:
        cursor = self._db.execute(
            "INSERT INTO transactions (id_tag, meter_start, started_at) VALUES (?, ?, ?)",
            (id_tag, meter_start, started_at),
        )
        self._db.commit()
        return int(cursor.lastrowid)

    def active_transaction(self) -> Transaction | None:
        row = self._db.execute(
            "SELECT local_id, transaction_id, id_tag, meter_start, started_at "
            "FROM transactions WHERE stopped = 0 ORDER BY local_id DESC LIMIT 1"
        ).fetchone()
        return Transaction(*row) if row else None

    def close_transaction(self, local_id: int) -> None:
        self._db.execute(
            "UPDATE transactions SET stopped = 1 WHERE local_id = ?", (local_id,)
        )
        self._db.commit()

    def set_transaction_id(self, local_id: int, transaction_id: int) -> None:
        self._db.execute(
            "UPDATE transactions SET transaction_id = ? WHERE local_id = ?",
            (transaction_id, local_id),
        )
        self._db.commit()

    def transaction_id(self, local_id: int) -> int | None:
        row = self._db.execute(
            "SELECT transaction_id FROM transactions WHERE local_id = ?", (local_id,)
        ).fetchone()
        return row[0] if row else None

    def local_id_for(self, transaction_id: int) -> int | None:
        row = self._db.execute(
            "SELECT local_id FROM transactions WHERE transaction_id = ?",
            (transaction_id,),
        ).fetchone()
        return row[0] if row else None

    def enqueue(self, action: str, payload: dict[str, Any], local_tx: int | None) -> None:
        self._db.execute(
            "INSERT INTO outbox (action, payload, local_tx) VALUES (?, ?, ?)",
            (getattr(action, "value", action), json.dumps(payload), local_tx),
        )
        self._db.commit()

    def outbox_peek(self) -> OutboxMessage | None:
        row = self._db.execute(
            "SELECT id, action, payload, local_tx FROM outbox ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return OutboxMessage(row[0], row[1], json.loads(row[2]), row[3])

    def outbox_size(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])

    def outbox_delete(self, message_id: int) -> None:
        self._db.execute("DELETE FROM outbox WHERE id = ?", (message_id,))
        self._db.commit()
