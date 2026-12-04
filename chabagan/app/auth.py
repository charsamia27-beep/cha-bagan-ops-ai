"""Login, sessions and role enforcement for the HTTP API (standard library only).

Why: before this, the browser sent {"actor", "role"} in the body and the server trusted it,
so anyone could type role=sre and approve a change. Now:
  * users live in config/users.json with a salted PBKDF2-SHA256 hash (never the password);
  * POST /api/auth/login returns a random session token; only its SHA-256 is stored, in the
    shared store, so every API instance behind the load balancer accepts it (HA-safe);
  * every /api call needs "Authorization: Bearer <token>"; the server writes actor and role
    from the session into the body, overwriting anything the client sent;
  * read-only roles (viewer) may GET but not change anything;
  * 5 wrong passwords lock the account for 5 minutes; every login and failure is audited.
Change a password:  python tools/set_password.py <user> <role>
"""
import hashlib
import hmac
import json
import os
import secrets
import time

ITERATIONS = 200_000
SESSION_TTL_S = 8 * 3600
MAX_FAILS = 5
LOCK_S = 300
READ_ONLY_ROLES = {"viewer"}
PUBLIC = {("GET", "/api/health"), ("GET", "/api/ready"), ("POST", "/api/auth/login")}


def hash_password(password, salt=None, iterations=ITERATIONS):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), iterations)
    return {"salt": salt, "iterations": iterations, "hash": dk.hex()}


def verify_password(password, rec):
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(rec["salt"]), int(rec["iterations"]))
    return hmac.compare_digest(dk.hex(), rec["hash"])


_DUMMY = hash_password("not-a-user")


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, store, users_path, audit=None, clock=time.time):
        self.store, self.users_path, self.audit, self.clock = store, users_path, audit, clock

    def users(self):
        with open(self.users_path, encoding="utf-8") as fh:
            return json.load(fh)["users"]

    def _audit(self, etype, actor, role, note):
        if self.audit:
            try:
                self.audit("auth", etype, actor, role, note)
            except Exception:
                pass

    def login(self, body):
        user = str(body.get("username", "")).strip().lower()
        pw = str(body.get("password", ""))
        now = self.clock()
        fails = self.store.get_doc("login_fail", user) or {"count": 0, "locked_until": 0}
        if fails.get("locked_until", 0) > now:
            self._audit("login_locked", user, None, "login refused: account temporarily locked")
            return 429, {"error": "LOCKED", "message": "too many wrong passwords; try again later",
                         "detail": f"locked for {int(fails['locked_until'] - now)} s more"}
        rec = self.users().get(user)
        # always run one PBKDF2 so a missing user takes as long as a wrong password
        if rec:
            ok = verify_password(pw, rec)
        else:
            verify_password(pw, _DUMMY)
            ok = False
        if not ok:
            fails["count"] = fails.get("count", 0) + 1
            if fails["count"] >= MAX_FAILS:
                fails.update(count=0, locked_until=now + LOCK_S)
            self.store.put_doc("login_fail", user, fails)
            self._audit("login_failed", user or "?", None, "wrong username or password")
            return 401, {"error": "UNAUTHORIZED", "message": "wrong username or password", "detail": ""}
        self.store.put_doc("login_fail", user, {"count": 0, "locked_until": 0})
        token = secrets.token_urlsafe(32)
        sess = {"user": user, "role": rec["role"], "name": rec.get("name", user),
                "created": now, "expires": now + SESSION_TTL_S}
        self.store.put_doc("session", _digest(token), sess)
        self._audit("login", user, rec["role"], "signed in")
        return 200, {"token": token, "user": user, "role": rec["role"], "name": sess["name"],
                     "expires": sess["expires"]}

    def session(self, headers):
        h = headers.get("Authorization") or ""
        if not h.startswith("Bearer "):
            return None
        s = self.store.get_doc("session", _digest(h[7:].strip()))
        if not s or s.get("revoked") or s["expires"] < self.clock():
            return None
        return s

    def logout(self, headers):
        h = headers.get("Authorization") or ""
        key = _digest(h[7:].strip()) if h.startswith("Bearer ") else None
        s = self.store.get_doc("session", key) if key else None
        if s:
            s["revoked"] = True
            self.store.put_doc("session", key, s)
            self._audit("logout", s["user"], s["role"], "signed out")
        return 200, {"logged_out": bool(s)}

    def guard(self, method, path, headers, body):
        """None = allowed (body now carries the real actor/role); else (status, error payload)."""
        if not path.startswith("/api/") or (method, path) in PUBLIC:
            return None
        s = self.session(headers)
        if not s:
            return 401, {"error": "UNAUTHORIZED", "message": "sign in first",
                         "detail": "send Authorization: Bearer <token> from POST /api/auth/login"}
        if method != "GET" and s["role"] in READ_ONLY_ROLES and path != "/api/auth/logout":
            self._audit("forbidden", s["user"], s["role"], f"{method} {path} refused for read-only role")
            return 403, {"error": "FORBIDDEN", "message": f"role '{s['role']}' is read-only",
                         "detail": f"{method} {path}"}
        body["actor"], body["role"] = s["user"], s["role"]   # never trust the client's claim
        return None
