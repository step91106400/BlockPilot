"""SQLite persistence for jobs, job events and agent notes, so long tasks survive restarts and context resets."""
import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    params TEXT NOT NULL,
    state TEXT NOT NULL,
    progress TEXT NOT NULL DEFAULT '{}',
    message TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER,
    time REAL NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS warehouse (
    sub INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    item TEXT NOT NULL,
    count INTEGER NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    contents TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (sub, slot)
);
CREATE TABLE IF NOT EXISTS warehouse_subs (
    sub INTEGER PRIMARY KEY,
    slots INTEGER NOT NULL,
    scanned REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    tool TEXT NOT NULL,
    params TEXT NOT NULL,
    result TEXT NOT NULL,
    ok INTEGER NOT NULL,
    ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notes (
    key TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    updated REAL NOT NULL
);
"""


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            # Anything still "running" belongs to a previous process.
            self._db.execute("UPDATE jobs SET state='interrupted', message='runtime restarted' "
                             "WHERE state IN ('running','paused','queued')")
            self._db.commit()

    def _exec(self, sql, args=()):
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _query(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    # jobs
    def create_job(self, kind: str, params: dict) -> int:
        now = time.time()
        return self._exec("INSERT INTO jobs(kind, params, state, created, updated) VALUES (?,?,?,?,?)",
                          (kind, json.dumps(params), "queued", now, now)).lastrowid

    def update_job(self, job_id: int, *, state=None, progress=None, message=None):
        sets, args = ["updated=?"], [time.time()]
        if state is not None:
            sets.append("state=?"); args.append(state)
        if progress is not None:
            sets.append("progress=?"); args.append(json.dumps(progress, ensure_ascii=False))
        if message is not None:
            sets.append("message=?"); args.append(message)
        args.append(job_id)
        self._exec(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", args)

    def get_job(self, job_id: int) -> dict | None:
        rows = self._query("SELECT * FROM jobs WHERE id=?", (job_id,))
        return self._decode(rows[0]) if rows else None

    def latest_job(self) -> dict | None:
        rows = self._query("SELECT * FROM jobs ORDER BY id DESC LIMIT 1")
        return self._decode(rows[0]) if rows else None

    UNFINISHED = ("running", "queued", "paused", "blocked", "interrupted")
    MAIN_KINDS = ("build", "extend", "dismantle")

    def current_job_id(self, window=30) -> int | None:
        """What "the job" means when no id is given: one still running, else the newest unfinished build /
        extend / dismantle among the last `window` jobs, else the newest job. Helper jobs started to fix a
        blocked build (fly_to, deposit, warehouse_scan) finish or get abandoned; the build is still the
        one to resume or wait for."""
        rows = self._query("SELECT id, kind, state FROM jobs ORDER BY id DESC LIMIT ?", (window,))
        return next((r["id"] for r in rows if r["state"] in ("running", "queued")),
                    next((r["id"] for r in rows if r["kind"] in self.MAIN_KINDS and r["state"] in self.UNFINISHED),
                         rows[0]["id"] if rows else None))

    def recent_jobs(self, limit=5) -> list[dict]:
        return [self._decode(r) for r in self._query("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))]

    @staticmethod
    def _decode(row: dict) -> dict:
        row["params"] = json.loads(row["params"])
        row["progress"] = json.loads(row["progress"])
        return row

    # events
    def log(self, job_id: int | None, text: str):
        self._exec("INSERT INTO events(job_id, time, text) VALUES (?,?,?)", (job_id, time.time(), text))

    def events(self, job_id: int | None = None, limit=10) -> list[dict]:
        if job_id is None:
            rows = self._query("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = self._query("SELECT * FROM events WHERE job_id=? ORDER BY id DESC LIMIT ?", (job_id, limit))
        return list(reversed(rows))

    # warehouse index
    def replace_warehouse_sub(self, sub: int, slots: int, items: list[dict]):
        with self._lock:
            self._db.execute("DELETE FROM warehouse WHERE sub=?", (sub,))
            self._db.executemany(
                "INSERT INTO warehouse(sub, slot, item, count, name, contents) VALUES (?,?,?,?,?,?)",
                [(sub, it["slot"], it["id"], it["count"], it.get("name", ""), json.dumps(it.get("contents") or {}))
                 for it in items])
            self._db.execute("INSERT OR REPLACE INTO warehouse_subs(sub, slots, scanned) VALUES (?,?,?)",
                             (sub, slots, time.time()))
            self._db.commit()

    def warehouse_rows(self) -> list[dict]:
        rows = self._query("SELECT * FROM warehouse ORDER BY sub, slot")
        for r in rows:
            r["contents"] = json.loads(r["contents"])
        return rows

    def warehouse_subs(self) -> dict[int, dict]:
        return {r["sub"]: r for r in self._query("SELECT * FROM warehouse_subs")}

    # agent tool calls (for reviewing how an agent drove a task)
    def log_tool_call(self, tool: str, params: dict, result, ok: bool, ms: int):
        def clip(v, n):
            s = json.dumps(v, ensure_ascii=False, default=str)
            return s if len(s) <= n else s[:n] + "...(truncated)"
        self._exec("INSERT INTO tool_calls(time, tool, params, result, ok, ms) VALUES (?,?,?,?,?,?)",
                   (time.time(), tool, clip(params, 2000), clip(result, 4000), int(ok), ms))

    # notes
    def set_note(self, key: str, text: str | None):
        if text:
            self._exec("INSERT OR REPLACE INTO notes(key, text, updated) VALUES (?,?,?)", (key, text, time.time()))
        else:
            self._exec("DELETE FROM notes WHERE key=?", (key,))

    def notes(self) -> dict[str, str]:
        return {r["key"]: r["text"] for r in self._query("SELECT key, text FROM notes ORDER BY key")}
