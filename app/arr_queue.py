"""Background queue for the Radarr/Sonarr follow-up (refresh, and optionally monitor + search).

Removals happen immediately in the run the user confirmed. Only the slow Radarr/Sonarr step is queued
here, one task per title (movie, or show in one library). A worker in the app works through the queue;
tasks survive restarts (a task that was running when the app stopped is queued again).

Merging: a title that is already waiting is not queued twice. Its episodes/seasons are added to the
waiting task and re-download is switched on if either request asked for it, so several runs on the
same show become one Sonarr refresh.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Optional

STATUSES = ("queued", "running", "done", "attention", "failed", "cancelled")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    status TEXT NOT NULL,
    library TEXT,
    top_key INTEGER,
    kind TEXT,
    title TEXT,
    arr TEXT,
    redownload INTEGER NOT NULL DEFAULT 0,
    target TEXT,
    seasons TEXT,
    episodes TEXT,
    files INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    batch_id TEXT,
    log TEXT
);
CREATE INDEX IF NOT EXISTS ix_tasks_status ON tasks(status, id);
"""


class ArrQueue:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    # ── helpers ──
    @staticmethod
    def _row(r: sqlite3.Row) -> dict:
        d = dict(r)
        for k in ("target", "seasons", "episodes"):
            d[k] = json.loads(d[k]) if d.get(k) else ([] if k != "target" else {})
        d["redownload"] = bool(d["redownload"])
        d.pop("log", None)
        return d

    def _get(self, task_id: int) -> Optional[dict]:
        r = self._db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row(r) if r else None

    # ── producer ──
    def enqueue(self, *, library: str, top_key: int, kind: str, title: str, arr: str, redownload: bool,
                target: dict, seasons: list, episodes: list, files: int, batch_id: str = "") -> tuple[int, bool]:
        """Returns (task id, merged into an already waiting task)."""
        now = time.time()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                r = self._db.execute(
                    "SELECT * FROM tasks WHERE status = 'queued' AND library IS ? AND top_key = ? ORDER BY id LIMIT 1",
                    (library, int(top_key))).fetchone()
                if r is not None:
                    old = self._row(r)
                    s = sorted(set(old["seasons"]) | set(seasons))
                    e = sorted({tuple(x) for x in old["episodes"]} | {tuple(x) for x in episodes})
                    self._db.execute(
                        "UPDATE tasks SET updated=?, redownload=?, seasons=?, episodes=?, files=files+?, target=? WHERE id=?",
                        (now, int(old["redownload"] or redownload), json.dumps(s), json.dumps([list(x) for x in e]),
                         int(files), json.dumps(target or old["target"]), old["id"]))
                    self._db.execute("COMMIT")
                    return old["id"], True
                cur = self._db.execute(
                    "INSERT INTO tasks (created, updated, status, library, top_key, kind, title, arr, redownload, "
                    "target, seasons, episodes, files, batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (now, now, "queued", library, int(top_key), kind, title, arr, int(bool(redownload)),
                     json.dumps(target), json.dumps(sorted(set(seasons))),
                     json.dumps(sorted({tuple(x) for x in episodes})), int(files), batch_id))
                self._db.execute("COMMIT")
                return int(cur.lastrowid), False
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    # ── worker ──
    def claim(self, limit: int = 25) -> list[dict]:
        """Mark up to `limit` waiting tasks as running (oldest first) and return them."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            rows = self._db.execute("SELECT * FROM tasks WHERE status = 'queued' ORDER BY id LIMIT ?",
                                    (int(limit),)).fetchall()
            ids = [r["id"] for r in rows]
            if ids:
                self._db.execute(
                    f"UPDATE tasks SET status='running', updated=?, attempts=attempts+1 WHERE id IN ({','.join('?' * len(ids))})",
                    (time.time(), *ids))
            self._db.execute("COMMIT")
        return [self._get(i) for i in ids]

    def finish(self, task_id: int, status: str, note: str, log: str = "") -> None:
        assert status in STATUSES
        with self._lock:
            self._db.execute("UPDATE tasks SET status=?, note=?, log=?, updated=? WHERE id=?",
                             (status, note, log[-20000:], time.time(), int(task_id)))

    def requeue_interrupted(self) -> int:
        with self._lock:
            return self._db.execute("UPDATE tasks SET status='queued', updated=? WHERE status='running'",
                                    (time.time(),)).rowcount

    # ── UI ──
    def ahead_of(self, task_id: int) -> int:
        r = self._db.execute("SELECT COUNT(*) FROM tasks WHERE (status='queued' AND id < ?) OR status='running'",
                             (int(task_id),)).fetchone()
        return int(r[0])

    def counts(self) -> dict:
        out = {s: 0 for s in STATUSES}
        for r in self._db.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status"):
            out[r[0]] = r[1]
        return out

    def list(self, limit: int = 100) -> list[dict]:
        rows = self._db.execute(
            "SELECT * FROM tasks ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, "
            "CASE WHEN status IN ('running','queued') THEN id END ASC, updated DESC LIMIT ?", (int(limit),)).fetchall()
        return [self._row(r) for r in rows]

    def log_of(self, task_id: int) -> str:
        r = self._db.execute("SELECT log FROM tasks WHERE id=?", (int(task_id),)).fetchone()
        return (r[0] or "") if r else ""

    def retry(self, task_id: int) -> bool:
        with self._lock:
            return self._db.execute(
                "UPDATE tasks SET status='queued', note=NULL, updated=? WHERE id=? AND status IN ('failed','cancelled','attention')",
                (time.time(), int(task_id))).rowcount == 1

    def cancel(self, task_id: int) -> bool:
        with self._lock:
            return self._db.execute("UPDATE tasks SET status='cancelled', note='Cancelled', updated=? "
                                    "WHERE id=? AND status='queued'", (time.time(), int(task_id))).rowcount == 1

    def clear_finished(self) -> int:
        with self._lock:
            return self._db.execute("DELETE FROM tasks WHERE status IN ('done','cancelled')").rowcount

    def get(self, task_id: int) -> Optional[dict]:
        return self._get(task_id)

    def summary(self) -> dict[str, Any]:
        c = self.counts()
        return {"queued": c["queued"], "running": c["running"], "failed": c["failed"], "attention": c["attention"]}
