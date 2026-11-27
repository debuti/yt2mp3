"""SQLite persistence: per-user config, encrypted credentials, job queue and history."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    name TEXT,
    config TEXT NOT NULL DEFAULT '{}',
    active INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS creds (
    user_id INTEGER NOT NULL,
    provider TEXT NOT NULL,
    blob BLOB NOT NULL,
    PRIMARY KEY (user_id, provider)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    video_id TEXT NOT NULL,
    title TEXT,
    source TEXT NOT NULL DEFAULT 'chat',
    playlist_item_id TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    error TEXT,
    location TEXT,
    created REAL NOT NULL,
    finished REAL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS history (
    user_id INTEGER NOT NULL,
    video_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT,
    location TEXT,
    done_at REAL NOT NULL,
    PRIMARY KEY (user_id, video_id, kind)
);
"""


def _load_key(data_dir: Path) -> bytes:
    env = os.environ.get("SECRET_KEY")
    if env:
        return env.encode()
    path = data_dir / "secret.key"
    if path.exists():
        return path.read_bytes().strip()
    key = Fernet.generate_key()
    path.write_bytes(key)
    path.chmod(0o600)
    return key


class Store:
    def __init__(self, data_dir: Path, path: Path | None = None):
        data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path or data_dir / "yt2mp3.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._fernet = Fernet(_load_key(data_dir))
        # Jobs left running by a previous process go back to the queue.
        self._exec("UPDATE jobs SET status='queued' WHERE status='running'")

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # users -------------------------------------------------------------
    def ensure_user(self, uid: int, chat_id: int, name: str | None) -> None:
        self._exec(
            "INSERT INTO users(id, chat_id, name) VALUES(?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET chat_id=excluded.chat_id, name=excluded.name",
            (uid, chat_id, name),
        )

    def chat_id(self, uid: int) -> int | None:
        row = self._one("SELECT chat_id FROM users WHERE id=?", (uid,))
        return row["chat_id"] if row else None

    def config(self, uid: int) -> dict[str, Any]:
        row = self._one("SELECT config FROM users WHERE id=?", (uid,))
        return json.loads(row["config"]) if row else {}

    def set_config(self, uid: int, cfg: dict[str, Any]) -> None:
        self._exec("UPDATE users SET config=? WHERE id=?", (json.dumps(cfg), uid))

    def update_config(self, uid: int, **changes: Any) -> dict[str, Any]:
        cfg = self.config(uid)
        cfg.update(changes)
        self.set_config(uid, cfg)
        return cfg

    def is_active(self, uid: int) -> bool:
        row = self._one("SELECT active FROM users WHERE id=?", (uid,))
        return bool(row and row["active"])

    def set_active(self, uid: int, active: bool) -> None:
        self._exec("UPDATE users SET active=? WHERE id=?", (int(active), uid))

    def active_users(self) -> list[int]:
        return [r["id"] for r in self._all("SELECT id FROM users WHERE active=1")]

    # credentials (encrypted at rest) -----------------------------------
    def set_cred(self, uid: int, provider: str, data: dict) -> None:
        blob = self._fernet.encrypt(json.dumps(data).encode())
        self._exec(
            "INSERT INTO creds(user_id, provider, blob) VALUES(?,?,?) "
            "ON CONFLICT(user_id, provider) DO UPDATE SET blob=excluded.blob",
            (uid, provider, blob),
        )

    def cred(self, uid: int, provider: str) -> dict | None:
        row = self._one("SELECT blob FROM creds WHERE user_id=? AND provider=?", (uid, provider))
        return json.loads(self._fernet.decrypt(row["blob"])) if row else None

    def del_cred(self, uid: int, provider: str) -> None:
        self._exec("DELETE FROM creds WHERE user_id=? AND provider=?", (uid, provider))

    # jobs --------------------------------------------------------------
    def enqueue(self, uid: int, video_id: str, title: str | None, source: str = "chat",
                playlist_item_id: str | None = None) -> int | None:
        """Queue a video unless it is already pending for this user. Returns the job id."""
        if self._one("SELECT 1 FROM jobs WHERE user_id=? AND video_id=? AND status IN ('queued','running')",
                     (uid, video_id)):
            return None
        cur = self._exec(
            "INSERT INTO jobs(user_id, video_id, title, source, playlist_item_id, created) VALUES(?,?,?,?,?,?)",
            (uid, video_id, title, source, playlist_item_id, time.time()),
        )
        return cur.lastrowid

    def next_job(self) -> sqlite3.Row | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if row:
                self._db.execute("UPDATE jobs SET status='running' WHERE id=?", (row["id"],))
                self._db.commit()
            return row

    def finish_job(self, job_id: int, ok: bool, error: str | None = None, location: str | None = None,
                   title: str | None = None) -> None:
        self._exec(
            "UPDATE jobs SET status=?, error=?, location=?, title=COALESCE(?, title), finished=? WHERE id=?",
            ("done" if ok else "failed", error, location, title, time.time(), job_id),
        )

    def pending(self, uid: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM jobs WHERE user_id=? AND status IN ('queued','running') ORDER BY id", (uid,))

    def recent(self, uid: int, limit: int = 10) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM jobs WHERE user_id=? AND status IN ('done','failed') "
                         "ORDER BY finished DESC LIMIT ?", (uid, limit))

    def cancel_pending(self, uid: int) -> int:
        return self._exec("DELETE FROM jobs WHERE user_id=? AND status='queued'", (uid,)).rowcount

    # history -----------------------------------------------------------
    def add_history(self, uid: int, video_id: str, kind: str, title: str | None, location: str | None) -> None:
        self._exec(
            "INSERT OR REPLACE INTO history(user_id, video_id, kind, title, location, done_at) VALUES(?,?,?,?,?,?)",
            (uid, video_id, kind, title, location, time.time()),
        )

    def has_history(self, uid: int, video_id: str, kind: str) -> bool:
        return self._one("SELECT 1 FROM history WHERE user_id=? AND video_id=? AND kind=?",
                         (uid, video_id, kind)) is not None
