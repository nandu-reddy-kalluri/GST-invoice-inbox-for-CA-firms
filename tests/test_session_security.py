import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.auth import _matches_token, upsert_staff
from app.db import initialize
import re


def csrf(response):
    return re.search(r'name="csrf_token"\s+value="([^"]+)"', response.text).group(1)


class SessionSecurityTests(unittest.TestCase):
    def test_conflicting_admin_role_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "administrator flag"):
            upsert_staff("session-user", "initial-test-password", [1], role="viewer", is_admin=True)
        with self.assertRaisesRegex(ValueError, "administrator flag"):
            upsert_staff("session-user", "initial-test-password", [1], role="admin", is_admin=False)

    def test_non_ascii_csrf_values_are_rejected(self):
        self.assertFalse(_matches_token("abc", "é"))
        self.assertFalse(_matches_token("é", "abc"))
        self.assertTrue(_matches_token("abc", "abc"))

    def test_successful_logins_do_not_lock_out_shared_network(self):
        from fastapi.testclient import TestClient
        from app.main import app

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "GST_DB_PATH": str(Path(folder) / "limits.sqlite3"), "EXTRACTION_MODE": "sample",
        }), patch("app.auth.MAX_LOGIN_ATTEMPTS", 2):
            with TestClient(app, follow_redirects=False) as client:
                upsert_staff("session-user", "initial-test-password", [1])
                def attempt(password):
                    return client.post("/login", data={
                        "username": "session-user", "password": password,
                        "csrf_token": csrf(client.get("/login")),
                    })
                for _ in range(3):
                    self.assertEqual(attempt("initial-test-password").status_code, 303)
                    self.assertEqual(client.post("/logout", data={
                        "csrf_token": csrf(client.get("/profile")),
                    }).status_code, 303)
                self.assertEqual(attempt("wrong-password").status_code, 401)
                self.assertEqual(attempt("wrong-password").status_code, 401)
                self.assertEqual(attempt("wrong-password").status_code, 429)

    def test_password_change_revokes_other_sessions(self):
        from fastapi.testclient import TestClient
        from app.main import app

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "GST_DB_PATH": str(Path(folder) / "sessions.sqlite3"), "EXTRACTION_MODE": "sample",
        }):
            with TestClient(app, follow_redirects=False) as first, TestClient(app, follow_redirects=False) as second:
                upsert_staff("session-user", "initial-test-password", [1])
                for client in (first, second):
                    response = client.post("/login", data={
                        "username": "session-user", "password": "initial-test-password",
                        "csrf_token": csrf(client.get("/login")),
                    })
                    self.assertEqual(response.status_code, 303)
                profile = first.get("/profile")
                response = first.post("/profile", data={
                    "current_password": "initial-test-password", "new_password": "updated-test-password",
                    "confirm_password": "updated-test-password", "csrf_token": csrf(profile),
                })
                self.assertEqual(response.status_code, 303)
                self.assertEqual(first.get("/profile").status_code, 200)
                self.assertEqual(second.get("/profile").status_code, 303)
                old = second.post("/login", data={
                    "username": "session-user", "password": "initial-test-password",
                    "csrf_token": csrf(second.get("/login")),
                })
                self.assertEqual(old.status_code, 401)
