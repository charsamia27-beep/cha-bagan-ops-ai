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
CREATE TABLE IF NOT EXISTS docs (kind TEXT, key TEXT, json TEXT, updated_at REAL, PRIMARY KEY (kind, key));
CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, kind TEXT, payload TEXT,
                                   status TEXT, claimed_by TEXT, claimed_at REAL, attempts INTEGER DEFAULT 0,
                                   created_at REAL, done_at REAL, result TEXT);
CREATE TABLE IF NOT EXISTS meta_spans (seq INTEGER PRIMARY KEY AUTOINCREMENT, trace_id TEXT, name TEXT, kind TEXT,
                                       start REAL, ms REAL, ok INTEGER, attrs TEXT);
CREATE TABLE IF NOT EXISTS meta_logs (seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, level TEXT, msg TEXT, attrs TEXT);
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
            for t in ("fixtures", "incidents", "events", "idempotency", "settings", "counters",
                      "docs", "outbox", "meta_spans", "meta_logs"):
                c.execute(f"DELETE FROM {t}")

    # ---------------------------------------------------------------- Part II
    def next_id(self, name, prefix):
        with self._lock, self._conn() as c:
            c.execute("INSERT OR IGNORE INTO counters VALUES (?, 0)", (name,))
            c.execute("UPDATE counters SET value = value + 1 WHERE name=?", (name,))
            n = c.execute("SELECT value FROM counters WHERE name=?", (name,)).fetchone()[0]
        return f"{prefix}-{n:03d}"

    def put_doc(self, kind, key, doc):
        with self._lock, self._conn() as c:
            c.execute("INSERT OR REPLACE INTO docs VALUES (?,?,?,?)", (kind, key, json.dumps(doc, default=str), time.time()))

    def get_doc(self, kind, key):
        with self._conn() as c:
            row = c.execute("SELECT json FROM docs WHERE kind=? AND key=?", (kind, key)).fetchone()
        return json.loads(row[0]) if row else None

    def list_docs(self, kind):
        with self._conn() as c:
            rows = c.execute("SELECT json FROM docs WHERE kind=? ORDER BY updated_at DESC", (kind,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    # transactional outbox (R17): API instances enqueue, the worker claims with a lease
    def outbox_put(self, key, kind, payload):
        """Idempotent: the same key is enqueued once, whichever API instance sends it."""
        with self._lock, self._conn() as c:
            cur = c.execute("INSERT OR IGNORE INTO outbox (key, kind, payload, status, created_at) VALUES (?,?,?,?,?)",
                            (key, kind, json.dumps(payload, default=str), "pending", time.time()))
            return cur.rowcount == 1

    def outbox_claim(self, worker, lease_s=30):
        now = time.time()
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            c.execute("BEGIN IMMEDIATE")           # one writer at a time across processes
            row = c.execute("SELECT id, key, kind, payload, attempts FROM outbox WHERE status='pending' "
                            "OR (status='claimed' AND claimed_at < ?) ORDER BY id LIMIT 1", (now - lease_s,)).fetchone()
            if not row:
                c.execute("COMMIT")
                return None
            c.execute("UPDATE outbox SET status='claimed', claimed_by=?, claimed_at=?, attempts=attempts+1 WHERE id=?",
                      (worker, now, row[0]))
            c.execute("COMMIT")
        finally:
            c.close()
        return {"id": row[0], "key": row[1], "kind": row[2], "payload": json.loads(row[3]), "attempts": row[4] + 1}

    def outbox_done(self, job_id, result, status="done"):
        with self._lock, self._conn() as c:
            c.execute("UPDATE outbox SET status=?, done_at=?, result=? WHERE id=?",
                      (status, time.time(), json.dumps(result, default=str), job_id))

    def outbox_list(self, limit=50):
        with self._conn() as c:
            rows = c.execute("SELECT id, key, kind, status, claimed_by, attempts, created_at, done_at FROM outbox "
                             "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(zip(("id", "key", "kind", "status", "claimed_by", "attempts", "created_at", "done_at"), r)) for r in rows]

    def outbox_oldest_pending_age(self):
        with self._conn() as c:
            row = c.execute("SELECT MIN(created_at) FROM outbox WHERE status IN ('pending','claimed')").fetchone()
        return (time.time() - row[0]) if row and row[0] else 0.0

    # own telemetry (R13)
    def meta_span(self, trace_id, name, kind, start, ms, ok, attrs):
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO meta_spans (trace_id, name, kind, start, ms, ok, attrs) VALUES (?,?,?,?,?,?,?)",
                      (trace_id, name, kind, start, ms, 1 if ok else 0, json.dumps(attrs or {}, default=str)))

    def meta_spans(self, limit=500, trace_id=None):
        with self._conn() as c:
            q = "SELECT trace_id, name, kind, start, ms, ok, attrs FROM meta_spans"
            rows = (c.execute(q + " WHERE trace_id=? ORDER BY seq", (trace_id,)) if trace_id else
                    c.execute(q + " ORDER BY seq DESC LIMIT ?", (limit,))).fetchall()
        return [{"trace_id": r[0], "name": r[1], "kind": r[2], "start": r[3], "ms": r[4], "ok": bool(r[5]),
                 "attrs": json.loads(r[6])} for r in rows]

    def meta_log(self, level, msg, attrs=None):
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO meta_logs (at, level, msg, attrs) VALUES (?,?,?,?)",
                      (time.time(), level, msg, json.dumps(attrs or {}, default=str)))

    def meta_logs(self, limit=100):
        with self._conn() as c:
            rows = c.execute("SELECT at, level, msg, attrs FROM meta_logs ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [{"at": r[0], "level": r[1], "msg": r[2], "attrs": json.loads(r[3])} for r in rows]
