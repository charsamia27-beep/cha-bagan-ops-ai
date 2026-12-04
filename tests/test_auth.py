"""Login and role enforcement: the server, not the browser, decides who is acting."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from chabagan.adapters.sqlite_store import SqliteStore  # noqa: E402
from chabagan.app.auth import Auth, MAX_FAILS, LOCK_S, hash_password  # noqa: E402

USERS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "users.json")


class Clock:
    t = 1_000_000.0

    def __call__(self):
        return self.t


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = SqliteStore(os.path.join(self.tmp, "a.db"))
        self.events, self.clock = [], Clock()
        self.auth = Auth(self.store, USERS, audit=lambda *a: self.events.append(a), clock=self.clock)

    def login(self, u, p):
        return self.auth.login({"username": u, "password": p})

    def test_users_file_holds_only_hashes(self):
        raw = open(USERS, encoding="utf-8").read()
        self.assertNotIn("Rafi@2026", raw)
        self.assertNotEqual(hash_password("x")["salt"], hash_password("x")["salt"])

    def test_no_token_means_401_but_health_is_public(self):
        self.assertEqual(self.auth.guard("GET", "/api/incidents", {}, {})[0], 401)
        self.assertIsNone(self.auth.guard("GET", "/api/health", {}, {}))
        self.assertIsNone(self.auth.guard("GET", "/advanced", {}, {}))

    def test_server_overwrites_claimed_role(self):
        code, s = self.login("guest", "Guest@2026")
        self.assertEqual(code, 200)
        body = {"actor": "rafi", "role": "sre"}           # a viewer pretending to be an SRE
        code, err = self.auth.guard("POST", "/api/advanced/incidents/ADV-001/approve",
                                    {"Authorization": "Bearer " + s["token"]}, body)
        self.assertEqual(code, 403)
        self.assertEqual(err["error"], "FORBIDDEN")
        code, s = self.login("rafi", "Rafi@2026")
        body = {"actor": "someone-else", "role": "platform"}
        self.assertIsNone(self.auth.guard("POST", "/api/live/inject", {"Authorization": "Bearer " + s["token"]}, body))
        self.assertEqual((body["actor"], body["role"]), ("rafi", "sre"))

    def test_wrong_password_and_lockout(self):
        for _ in range(MAX_FAILS):
            self.assertEqual(self.login("rafi", "nope")[0], 401)
        self.assertEqual(self.login("rafi", "Rafi@2026")[0], 429)    # locked even with the right password
        self.clock.t += LOCK_S + 1
        self.assertEqual(self.login("rafi", "Rafi@2026")[0], 200)
        self.assertTrue(any(e[1] == "login_failed" for e in self.events))
        self.assertEqual(self.login("nobody", "x")[0], 401)

    def test_expiry_and_logout(self):
        _, s = self.login("rahim", "Rahim@2026")
        h = {"Authorization": "Bearer " + s["token"]}
        self.assertIsNotNone(self.auth.session(h))
        self.auth.logout(h)
        self.assertIsNone(self.auth.session(h))
        _, s = self.login("rahim", "Rahim@2026")
        h = {"Authorization": "Bearer " + s["token"]}
        self.clock.t += 9 * 3600
        self.assertEqual(self.auth.guard("GET", "/api/status", h, {})[0], 401)

    def test_session_shared_by_every_instance(self):
        _, s = self.login("mitu", "Mitu@2026")
        other = Auth(SqliteStore(os.path.join(self.tmp, "a.db")), USERS, clock=self.clock)  # api-2, same DB
        self.assertEqual(other.session({"Authorization": "Bearer " + s["token"]})["role"], "manager")


if __name__ == "__main__":
    unittest.main()
