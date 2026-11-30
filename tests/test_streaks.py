"""PostgreSQL streak integration tests; set TEST_DATABASE_URL to run."""

import os
import secrets
import unittest
from datetime import date, timedelta
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL")
class StreakTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row)
        cls.schema = "test_streak_" + secrets.token_hex(6)
        cls.db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)))
        cls.db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(cls.schema)))
        for name in ("001_auth.sql", "002_partnerships.sql"):
            cls.db.execute((ROOT / "migrations" / name).read_text(encoding="utf-8"))
        cls.today = cls.db.execute("SELECT app_local_date(now()) AS day").fetchone()["day"]

    @classmethod
    def tearDownClass(cls):
        cls.db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(cls.schema)))
        cls.db.close()

    def setUp(self):
        suffix = secrets.token_hex(5)
        self.a = self.db.execute(
            "INSERT INTO users (username, password_hash) VALUES (%s, 'hash') RETURNING id",
            ("a" + suffix,),
        ).fetchone()["id"]
        self.b = self.db.execute(
            "INSERT INTO users (username, password_hash) VALUES (%s, 'hash') RETURNING id",
            ("b" + suffix,),
        ).fetchone()["id"]
        self.p = self.db.execute(
            "INSERT INTO partnerships (goal, creator_id, partner_id, status, invite_token, activated_at) "
            "VALUES ('Test', %s, %s, 'active', %s, now()) RETURNING id",
            (self.a, self.b, secrets.token_urlsafe(32)),
        ).fetchone()["id"]

    def check_in(self, user, day):
        return self.db.execute(
            "INSERT INTO check_ins (partnership_id, user_id, checked_in_at) "
            "VALUES (%s, %s, (%s::date + time '12:00') AT TIME ZONE app_timezone()) "
            "ON CONFLICT DO NOTHING RETURNING local_date", (self.p, user, day),
        ).fetchone()

    def complete(self, day):
        self.check_in(self.a, day)
        self.check_in(self.b, day)

    def stats(self):
        return self.db.execute(
            "SELECT current_streak, best_streak FROM streak_stats WHERE partnership_id = %s",
            (self.p,),
        ).fetchone()

    def test_no_check_ins(self):
        self.assertEqual(self.stats(), {"current_streak": 0, "best_streak": 0})

    def test_one_partner_only(self):
        self.check_in(self.a, self.today)
        self.assertEqual(self.stats(), {"current_streak": 0, "best_streak": 0})

    def test_gap_day(self):
        self.complete(self.today - timedelta(days=4))
        self.complete(self.today - timedelta(days=3))
        self.complete(self.today - timedelta(days=1))
        self.assertEqual(self.stats(), {"current_streak": 1, "best_streak": 2})

    def test_today_incomplete(self):
        self.complete(self.today - timedelta(days=1))
        self.check_in(self.a, self.today)
        self.assertEqual(self.stats(), {"current_streak": 1, "best_streak": 1})

    def test_yesterday_incomplete(self):
        self.complete(self.today - timedelta(days=2))
        self.check_in(self.a, self.today - timedelta(days=1))
        self.assertEqual(self.stats(), {"current_streak": 0, "best_streak": 1})

    def test_month_boundary(self):
        self.complete(date(2026, 1, 31))
        self.complete(date(2026, 2, 1))
        self.assertEqual(self.stats()["best_streak"], 2)

    def test_duplicate_check_in(self):
        self.complete(self.today)
        self.assertIsNone(self.check_in(self.a, self.today))
        self.assertEqual(self.stats(), {"current_streak": 1, "best_streak": 1})

    def test_ist_midnight_boundary(self):
        for timestamp in ("2026-01-31 23:59:00+05:30", "2026-02-01 00:01:00+05:30"):
            for user in (self.a, self.b):
                self.db.execute(
                    "INSERT INTO check_ins (partnership_id, user_id, checked_in_at) "
                    "VALUES (%s, %s, %s::timestamptz)", (self.p, user, timestamp),
                )
        rows = self.db.execute(
            "SELECT local_date FROM complete_days WHERE partnership_id = %s ORDER BY local_date",
            (self.p,),
        ).fetchall()
        self.assertEqual([row["local_date"] for row in rows], [date(2026, 1, 31), date(2026, 2, 1)])
        self.assertEqual(self.stats()["best_streak"], 2)


if __name__ == "__main__":
    unittest.main()
