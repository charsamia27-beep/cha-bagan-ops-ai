"""PERSON 4 — SQLite audit store. Survives refresh and restart.
History is append-only (event table), incidents are JSON documents.
WAL mode lets two API instances share one file."""
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

from chabagan.core.ports import AuditStorePort

SCHEMA = """
CREATE TABLE IF NOT EXISTS fixtures (scenario TEXT PRIMARY KEY, source TEXT, json TEXT, loaded_at REAL);
CREATE TABLE IF NOT EXISTS incidents (id TEXT PRIMARY KEY, scenario TEXT, status TEXT, doc TEXT,
                                      created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, entity_id TEXT, event_type TEXT,
                                   actor TEXT, role TEXT, timestamp REAL, note TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS events_entity ON events(entity_id);
CREATE TABLE IF NOT EXISTS idempotency (key TEXT PRIMARY KEY, incident_id TEXT, action_id TEXT,
                                        result TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER);
"""


class SqliteStore(AuditStorePort):
    def __init__(self, path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        try:
            c.execute("PRAGMA journal_mode=WAL")
            yield c
            c.commit()
        finally:
            c.close()

    def ping(self):
        with self._conn() as c:
            c.execute("SELECT 1").fetchone()
        return True

    # fixtures (stored telemetry -> recompute without re-ingest)
    def save_fixture(self, scenario_id, source, raw_json):
        with self._lock, self._conn() as c:
            c.execute("INSERT OR REPLACE INTO fixtures VALUES (?,?,?,?)", (scenario_id, source, raw_json, time.time()))

    def get_fixture(self, scenario_id):
        with self._conn() as c:
            row = c.execute("SELECT source, json FROM fixtures WHERE scenario=?", (scenario_id,)).fetchone()
        return {"source": row[0], "json": row[1]} if row else None

    # incidents
    def next_incident_id(self):
        with self._lock, self._conn() as c:
            c.execute("INSERT OR IGNORE INTO counters VALUES ('incident', 0)")
            c.execute("UPDATE counters SET value = value + 1 WHERE name='incident'")
            n = c.execute("SELECT value FROM counters WHERE name='incident'").fetchone()[0]
        return f"INC-{n:03d}"

    def save_incident(self, inc):
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute("""INSERT INTO incidents VALUES (?,?,?,?,?,?)
                         ON CONFLICT(id) DO UPDATE SET status=excluded.status, doc=excluded.doc,
                         updated_at=excluded.updated_at""",
                      (inc["id"], inc["scenario"], inc["status"], json.dumps(inc), inc.get("created_at", now), now))

    def get_incident(self, incident_id):
        with self._conn() as c:
            row = c.execute("SELECT doc FROM incidents WHERE id=?", (incident_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def list_incidents(self):
        with self._conn() as c:
            rows = c.execute("SELECT doc FROM incidents ORDER BY created_at DESC").fetchall()
        return [json.loads(r[0]) for r in rows]

    # history (append-only)
    def append_event(self, ev):
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO events (entity_id, event_type, actor, role, timestamp, note, data) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (ev["entity_id"], ev["event_type"], ev.get("actor"), ev.get("role"),
                       ev["timestamp"], ev.get("note"), json.dumps(ev.get("data") or {}, default=str)))

    def events_for(self, entity_id):
        with self._conn() as c:
            rows = c.execute("SELECT seq, entity_id, event_type, actor, role, timestamp, note, data FROM events "
                             "WHERE entity_id=? ORDER BY seq", (entity_id,)).fetchall()
        return [{"id": f"EVT-{r[0]:05d}", "entity_id": r[1], "event_type": r[2], "actor": r[3], "role": r[4],
                 "timestamp": r[5], "note": r[6], "data": json.loads(r[7] or "{}")} for r in rows]

    # idempotency
    def get_idempotent(self, key):
        with self._conn() as c:
            row = c.execute("SELECT result FROM idempotency WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put_idempotent(self, key, incident_id, action_id, result):
        with self._lock, self._conn() as c:
            c.execute("INSERT OR IGNORE INTO idempotency VALUES (?,?,?,?,?)",
                      (key, incident_id, action_id, json.dumps(result, default=str), time.time()))

    # settings overrides (SLO, autonomy, kill switch)
    def get_setting(self, key):
        with self._conn() as c:
            row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put_setting(self, key, value):
        with self._lock, self._conn() as c:
            c.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def reset_all(self):
        with self._lock, self._conn() as c:
            for t in ("fixtures", "incidents", "events", "idempotency", "settings", "counters"):
                c.execute(f"DELETE FROM {t}")
