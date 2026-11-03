"""Append-only audit log in SQLite. No update or delete paths exist in this module."""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  actor TEXT,
  dry_run INTEGER NOT NULL,
  batch_id TEXT NOT NULL,
  library TEXT,
  item_title TEXT,
  rating_key INTEGER,
  media_id INTEGER,
  version TEXT,
  part_paths TEXT,
  classification TEXT,
  disk_action TEXT,
  link_targets TEXT,
  arr_action TEXT,
  plex_result TEXT,
  http_status INTEGER,
  error TEXT
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts DESC);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""


@dataclass
class AuditEntry:
    batch_id: str
    dry_run: bool
    actor: str | None = None
    library: str | None = None
    item_title: str | None = None
    rating_key: int | None = None
    media_id: int | None = None
    version: str | None = None            # e.g. "4K · MKV · 6.1 GB"
    part_paths: list[str] = field(default_factory=list)
    classification: str | None = None
    disk_action: str | None = None
    link_targets: list[str] = field(default_factory=list)
    arr_action: str | None = None
    plex_result: str | None = None
    http_status: int | None = None
    error: str | None = None


class AuditLog:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        # Additive migrations for logs created by earlier versions (ADD COLUMN only; history is untouched).
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(audit)")}
        if "version" not in cols:
            with self._conn:
                self._conn.execute("ALTER TABLE audit ADD COLUMN version TEXT")

    def record(self, e: AuditEntry) -> None:
        row = asdict(e)
        row["ts"] = datetime.now(timezone.utc).isoformat()
        row["dry_run"] = int(e.dry_run)
        row["part_paths"] = json.dumps(e.part_paths)
        row["link_targets"] = json.dumps(e.link_targets)
        cols = ",".join(row)
        with self._lock, self._conn:
            self._conn.execute(f"INSERT INTO audit ({cols}) VALUES ({','.join('?' * len(row))})",
                               list(row.values()))

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["part_paths"] = json.loads(d["part_paths"] or "[]")
            d["link_targets"] = json.loads(d["link_targets"] or "[]")
            d["dry_run"] = bool(d["dry_run"])
            out.append(d)
        return out
