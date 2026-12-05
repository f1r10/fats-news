"""Share server-mandated cooldown deadlines across separate CLI processes."""
import math
import os
import sqlite3
import time
from pathlib import Path


def state_path():
    configured = os.getenv("FAST_NEWS_COOLDOWN_DB")
    if configured:
        return Path(configured).expanduser()
    base = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "fast-news" / "cooldowns.sqlite3"


class CooldownStore:
    def __init__(self, path):
        self.path = Path(path)

    def remaining(self, key, *, now=None):
        now = time.time() if now is None else now
        if not self.path.exists():
            return 0.0
        with sqlite3.connect(self.path, timeout=2.0) as db:
            try:
                row = db.execute(
                    "SELECT deadline FROM cooldowns WHERE host=?", (key,)
                ).fetchone()
            except sqlite3.OperationalError as exc:
                # Another process may just have created the file.
                if "no such table" not in str(exc).lower():
                    raise
                return 0.0
        return max(0.0, row[0] - now) if row else 0.0

    def record(self, key, delay, *, now=None):
        now = time.time() if now is None else now
        if not math.isfinite(delay) or delay <= 0:
            raise ValueError("Invalid cooldown delay")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path, timeout=2.0) as db:
            db.execute("CREATE TABLE IF NOT EXISTS cooldowns (host TEXT PRIMARY KEY, deadline REAL NOT NULL)")
            db.execute("DELETE FROM cooldowns WHERE deadline <= ?", (now,))
            db.execute("INSERT INTO cooldowns(host, deadline) VALUES (?, ?) "
                       "ON CONFLICT(host) DO UPDATE SET deadline=max(deadline, excluded.deadline)",
                       (key, now + delay))
