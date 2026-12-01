"""End-to-end route tests against an isolated PostgreSQL schema."""

import re
import secrets
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

import os

from app import create_app


ROOT = Path(__file__).resolve().parents[1]
TOKEN = re.compile(rb'name="csrf_token" value="([^"]+)"')


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL")
class FlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row)
        cls.schema = "test_flow_" + secrets.token_hex(6)
        cls.db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)))
        cls.db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(cls.schema)))
        for name in ("001_auth.sql", "002_partnerships.sql", "003_auth_limits.sql"):
            cls.db.execute((ROOT / "migrations" / name).read_text(encoding="utf-8"))
        cls.db.execute("CREATE TABLE schema_migrations (version integer PRIMARY KEY)")
        cls.db.execute("INSERT INTO schema_migrations (version) VALUES (3)")
        cls.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "isolated-flow-test-secret",
            "DATABASE_URL": make_conninfo(
                os.environ["TEST_DATABASE_URL"], options=f"-c search_path={cls.schema}"
            ),
            "SESSION_COOKIE_SECURE": False,
            "PUBLIC_BASE_URL": "https://streak.example",
        })

    @classmethod
    def tearDownClass(cls):
        cls.db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(cls.schema)))
        cls.db.close()

    def setUp(self):
        self.a = self.app.test_client()
        self.b = self.app.test_client()
        self.c = self.app.test_client()
        self.suffix = secrets.token_hex(4)

    def csrf(self, response):
        match = TOKEN.search(response.data)
        self.assertIsNotNone(match)
        return match.group(1).decode()

    def signup(self, client, prefix, next_path=""):
        page = client.get("/signup", query_string={"next": next_path})
        username = prefix + self.suffix
        response = client.post("/signup", data={
            "csrf_token": self.csrf(page), "next": next_path,
            "username": username, "password": "strong-password-123",
        })
        self.assertEqual(response.status_code, 302)
        return username

    def new_goal(self, client, ref="", goal="Study SQL daily"):
        page = client.get("/goals/new")
        response = client.post("/goals/new", data={
            "csrf_token": self.csrf(page), "goal": goal, "ref": ref,
        })
        self.assertEqual(response.status_code, 302)
        path = response.headers["Location"]
        self.assertTrue(path.startswith("/invite/"))
        return path, path.removeprefix("/invite/")

    def partnership_id(self, token):
        return self.db.execute(
            "SELECT id FROM partnerships WHERE invite_token = %s", (token,)
        ).fetchone()["id"]

    def accept(self, client, path):
        page = client.get(path)
        return client.post(path + "/accept", data={"csrf_token": self.csrf(page)})

    def post_action(self, client, partnership_id, action):
        page = client.get("/dashboard")
        return client.post(
            f"/partnerships/{partnership_id}/{action}",
            data={"csrf_token": self.csrf(page)},
        )

    def test_health_and_public_invite_origin(self):
        self.assertEqual(self.a.get("/health").status_code, 200)
        self.signup(self.a, "owner")
        path, _ = self.new_goal(self.a)
        page = self.a.get(path)
        self.assertIn(("https://streak.example" + path).encode(), page.data)
        self.assertEqual(page.headers["Referrer-Policy"], "no-referrer")
        secure_app = create_app({
            "TESTING": True, "SECRET_KEY": "cookie-test-secret",
            "DATABASE_URL": self.app.config["DATABASE_URL"],
            "SESSION_COOKIE_SECURE": True,
            "PUBLIC_BASE_URL": "https://streak.example",
        })
        cookie = secure_app.test_client().get("/signup").headers["Set-Cookie"]
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)

    def test_secure_cookie_environment_values(self):
        config = {
            "TESTING": True,
            "SECRET_KEY": "cookie-env-test-secret",
            "DATABASE_URL": self.app.config["DATABASE_URL"],
            "PUBLIC_BASE_URL": "https://streak.example",
        }
        with patch.dict(os.environ, {"SESSION_COOKIE_SECURE": "1"}):
            app = create_app(config)
            self.assertTrue(app.config["SESSION_COOKIE_SECURE"])
            self.assertIn("Secure", app.test_client().get("/signup").headers["Set-Cookie"])
        with patch.dict(os.environ, {"SESSION_COOKIE_SECURE": "invalid"}):
            with self.assertRaisesRegex(RuntimeError, "SESSION_COOKIE_SECURE"):
                create_app(config)

    def test_pending_solo_check_in_and_multiple_partnerships(self):
        self.signup(self.a, "owner")
        self.signup(self.b, "guest")
        self.signup(self.c, "other")
        first_path, first_token = self.new_goal(self.a, goal="Read every day")
        first_id = self.partnership_id(first_token)
        self.assertEqual(self.post_action(self.a, first_id, "check-in").status_code, 302)
        self.assertEqual(self.db.execute(
            "SELECT current_streak FROM streak_stats WHERE partnership_id = %s", (first_id,)
        ).fetchone()["current_streak"], 0)
        self.accept(self.b, first_path)
        self.assertEqual(self.post_action(self.b, first_id, "check-in").status_code, 302)
        self.assertEqual(self.db.execute(
            "SELECT current_streak FROM streak_stats WHERE partnership_id = %s", (first_id,)
        ).fetchone()["current_streak"], 1)

        second_path, _ = self.new_goal(self.a, goal="Practice Python daily")
        self.accept(self.c, second_path)
        self.assertIn(b"Read every day", self.a.get("/dashboard").data)
        self.assertIn(b"Practice Python daily", self.a.get("/dashboard").data)
        self.assertNotIn(b"Practice Python daily", self.b.get("/dashboard").data)
        self.assertNotIn(b"Read every day", self.c.get("/dashboard").data)

    def test_signup_invite_attribution_and_events(self):
        self.signup(self.a, "owner")
        path, token = self.new_goal(self.a, "default-source")
        self.b.get(path, query_string={"ref": "whatsapp-group"})
        self.signup(self.b, "guest", path)
        self.assertEqual(self.accept(self.b, path).status_code, 302)
        partnership_id = self.partnership_id(token)
        events = self.db.execute(
            "SELECT event_type, payload FROM events WHERE partnership_id = %s ORDER BY id",
            (partnership_id,),
        ).fetchall()
        self.assertEqual([row["event_type"] for row in events], [
            "invite_created", "invite_opened", "signup", "invite_opened", "invite_accepted"
        ])
        self.assertEqual(events[2]["payload"]["ref"], "whatsapp-group")
        self.assertEqual(events[3]["payload"]["ref"], "whatsapp-group")
        self.assertEqual(events[4]["payload"]["ref"], "whatsapp-group")

    def test_login_preserves_invite_source(self):
        self.signup(self.a, "owner")
        guest = self.signup(self.b, "guest")
        page = self.b.get("/dashboard")
        self.b.post("/logout", data={"csrf_token": self.csrf(page)})
        path, token = self.new_goal(self.a, "default-source")
        self.b.get(path, query_string={"ref": "college-chat"})
        page = self.b.get("/login", query_string={"next": path})
        response = self.b.post("/login", data={
            "csrf_token": self.csrf(page), "next": path,
            "username": guest, "password": "strong-password-123",
        })
        self.assertEqual(response.headers["Location"], path)
        self.accept(self.b, path)
        event = self.db.execute(
            "SELECT payload FROM events WHERE partnership_id = %s "
            "AND event_type = 'invite_accepted'", (self.partnership_id(token),),
        ).fetchone()
        self.assertEqual(event["payload"]["ref"], "college-chat")

    def test_ip_limit_serializes_different_usernames(self):
        address = "192.0.2.123"
        self.db.execute(
            "INSERT INTO login_attempts (username, remote_ip) "
            "SELECT %s, %s::inet FROM generate_series(1, 29)",
            ("seed" + self.suffix, address),
        )
        csrf_b = self.csrf(self.b.get("/login"))
        csrf_c = self.csrf(self.c.get("/login"))
        barrier = threading.Barrier(2)

        def attempt(item):
            client, csrf, username = item
            barrier.wait()
            return client.post("/login", data={
                "csrf_token": csrf, "username": username, "password": "wrong-password",
            }, environ_overrides={"REMOTE_ADDR": address})

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(attempt, (
                (self.b, csrf_b, "unknowna" + self.suffix),
                (self.c, csrf_c, "unknownb" + self.suffix),
            )))
        self.assertEqual(sorted(response.status_code for response in responses), [401, 429])
        self.assertEqual(self.db.execute(
            "SELECT count(*) AS total FROM login_attempts WHERE remote_ip = %s::inet",
            (address,),
        ).fetchone()["total"], 30)

    def test_check_in_nudge_and_membership(self):
        self.signup(self.a, "owner")
        self.signup(self.b, "guest")
        self.signup(self.c, "other")
        path, token = self.new_goal(self.a)
        self.assertEqual(self.accept(self.b, path).status_code, 302)
        partnership_id = self.partnership_id(token)
        self.assertEqual(self.post_action(self.c, partnership_id, "check-in").status_code, 404)
        self.assertEqual(self.post_action(self.c, partnership_id, "nudge").status_code, 404)
        self.assertNotIn(b"Study SQL daily", self.c.get("/dashboard").data)

        self.assertEqual(self.post_action(self.a, partnership_id, "check-in").status_code, 302)
        self.assertEqual(self.post_action(self.a, partnership_id, "check-in").status_code, 302)
        self.assertEqual(self.post_action(self.a, partnership_id, "nudge").status_code, 302)
        self.assertEqual(self.post_action(self.a, partnership_id, "nudge").status_code, 302)
        self.assertIn(b"nudged you", self.b.get("/dashboard").data)
        self.assertEqual(self.post_action(self.b, partnership_id, "check-in").status_code, 302)
        self.assertNotIn(
            f'action="/partnerships/{partnership_id}/nudge"'.encode(),
            self.a.get("/dashboard").data,
        )
        stats = self.db.execute(
            "SELECT current_streak, best_streak FROM streak_stats WHERE partnership_id = %s",
            (partnership_id,),
        ).fetchone()
        self.assertEqual(stats, {"current_streak": 1, "best_streak": 1})
        counts = self.db.execute(
            "SELECT event_type, count(*) AS total FROM events WHERE partnership_id = %s "
            "AND event_type IN ('check_in', 'nudge_sent') GROUP BY event_type",
            (partnership_id,),
        ).fetchall()
        self.assertEqual({row["event_type"]: row["total"] for row in counts},
                         {"check_in": 2, "nudge_sent": 1})

    def test_creator_and_second_acceptance_are_rejected(self):
        self.signup(self.a, "owner")
        self.signup(self.b, "guest")
        self.signup(self.c, "other")
        path, token = self.new_goal(self.a)
        self.assertEqual(self.accept(self.a, path).status_code, 403)
        self.assertEqual(self.accept(self.b, path).status_code, 302)
        self.assertEqual(self.accept(self.c, path).status_code, 409)
        self.assertEqual(self.accept(self.b, path).status_code, 302)
        self.assertEqual(self.db.execute(
            "SELECT count(*) AS total FROM events WHERE partnership_id = %s "
            "AND event_type = 'invite_accepted'", (self.partnership_id(token),),
        ).fetchone()["total"], 1)

    def test_concurrent_accepts_have_one_winner(self):
        self.signup(self.a, "owner")
        self.signup(self.b, "guest")
        self.signup(self.c, "other")
        path, _ = self.new_goal(self.a)
        csrf_b = self.csrf(self.b.get(path))
        csrf_c = self.csrf(self.c.get(path))
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(
                lambda item: item[0].post(path + "/accept", data={"csrf_token": item[1]}),
                ((self.b, csrf_b), (self.c, csrf_c)),
            ))
        self.assertEqual(sorted(r.status_code for r in responses), [302, 409])

    def test_broken_streak_logs_once_and_can_restart(self):
        self.signup(self.a, "owner")
        self.signup(self.b, "guest")
        path, token = self.new_goal(self.a)
        self.accept(self.b, path)
        partnership_id = self.partnership_id(token)
        users = self.db.execute(
            "SELECT creator_id, partner_id FROM partnerships WHERE id = %s", (partnership_id,)
        ).fetchone()
        for user_id in (users["creator_id"], users["partner_id"]):
            self.db.execute(
                "INSERT INTO check_ins (partnership_id, user_id, checked_in_at) "
                "VALUES (%s, %s, ((app_local_date(now()) - 2) + time '12:00') "
                "AT TIME ZONE app_timezone())",
                (partnership_id, user_id),
            )
        page = self.a.get("/dashboard")
        self.assertIn(b"state-broken", page.data)
        self.assertIn(f'/partnerships/{partnership_id}/restart'.encode(), page.data)
        self.b.get("/dashboard")
        self.assertEqual(self.db.execute(
            "SELECT count(*) AS total FROM events WHERE partnership_id = %s "
            "AND event_type = 'streak_broken'", (partnership_id,),
        ).fetchone()["total"], 1)
        self.assertEqual(self.post_action(self.a, partnership_id, "restart").status_code, 302)
        self.assertEqual(self.post_action(self.b, partnership_id, "check-in").status_code, 302)
        self.assertEqual(self.db.execute(
            "SELECT current_streak FROM streak_stats WHERE partnership_id = %s",
            (partnership_id,),
        ).fetchone()["current_streak"], 1)

    def test_restart_records_break_without_dashboard_visit(self):
        self.signup(self.a, "owner")
        self.signup(self.b, "guest")
        path, token = self.new_goal(self.a)
        self.accept(self.b, path)
        partnership_id = self.partnership_id(token)
        page = self.a.get("/goals/new")
        users = self.db.execute(
            "SELECT creator_id, partner_id FROM partnerships WHERE id = %s", (partnership_id,)
        ).fetchone()
        for user_id in (users["creator_id"], users["partner_id"]):
            self.db.execute(
                "INSERT INTO check_ins (partnership_id, user_id, checked_in_at) "
                "VALUES (%s, %s, ((app_local_date(now()) - 2) + time '12:00') "
                "AT TIME ZONE app_timezone())", (partnership_id, user_id),
            )
        response = self.a.post(
            f"/partnerships/{partnership_id}/restart", data={"csrf_token": self.csrf(page)}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.db.execute(
            "SELECT count(*) AS total FROM events WHERE partnership_id = %s "
            "AND event_type = 'streak_broken'", (partnership_id,),
        ).fetchone()["total"], 1)

    def test_csrf_login_limit_and_safe_redirect(self):
        username = self.signup(self.a, "owner")
        self.assertEqual(self.b.post("/goals/new", data={"goal": "No CSRF"}).status_code, 400)
        page = self.a.get("/dashboard")
        self.a.post("/logout", data={"csrf_token": self.csrf(page)})
        for _ in range(5):
            page = self.a.get("/login")
            response = self.a.post("/login", data={
                "csrf_token": self.csrf(page), "username": username, "password": "incorrect",
            })
            self.assertEqual(response.status_code, 401)
        page = self.a.get("/login")
        response = self.a.post("/login", data={
            "csrf_token": self.csrf(page), "username": username,
            "password": "strong-password-123",
        })
        self.assertEqual(response.status_code, 429)
        self.db.execute(
            "UPDATE login_attempts SET attempted_at = now() - interval '16 minutes' "
            "WHERE username = %s", (username,),
        )
        page = self.a.get("/login", query_string={"next": "//evil.example"})
        response = self.a.post("/login", data={
            "csrf_token": self.csrf(page), "next": "//evil.example",
            "username": username, "password": "strong-password-123",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/dashboard")

    def test_malformed_logins_are_rate_limited(self):
        remote = {"REMOTE_ADDR": "192.0.2.124"}
        for _ in range(5):
            page = self.a.get("/login", environ_overrides=remote)
            response = self.a.post("/login", data={
                "csrf_token": self.csrf(page),
                "username": "bad username" + ("x" * 200),
                "password": "incorrect",
            }, environ_overrides=remote)
            self.assertEqual(response.status_code, 401)
        page = self.a.get("/login", environ_overrides=remote)
        response = self.a.post("/login", data={
            "csrf_token": self.csrf(page),
            "username": "bad username",
            "password": "incorrect",
        }, environ_overrides=remote)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.db.execute(
            "SELECT count(*) AS total FROM login_attempts "
            "WHERE remote_ip = %s::inet AND username = %s",
            ("192.0.2.124", "<invalid>"),
        ).fetchone()["total"], 5)


if __name__ == "__main__":
    unittest.main()
