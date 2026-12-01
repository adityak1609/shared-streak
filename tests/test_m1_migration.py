"""An existing v1 database keeps its rows when migration 004 is applied."""

import os
import secrets
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")
def test_m1_migration_preserves_legacy_breaks():
    schema = "test_m1_migration_" + secrets.token_hex(6)
    with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True,
                         row_factory=dict_row) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            for name in ("001_auth.sql", "002_partnerships.sql", "003_auth_limits.sql"):
                db.execute((ROOT / "migrations" / name).read_text(encoding="utf-8"))
            creator = db.execute(
                "INSERT INTO users (username, password_hash) "
                "VALUES ('legacycreator', 'hash') RETURNING id"
            ).fetchone()["id"]
            partner = db.execute(
                "INSERT INTO users (username, password_hash) "
                "VALUES ('legacypartner', 'hash') RETURNING id"
            ).fetchone()["id"]
            partnership = db.execute(
                "INSERT INTO partnerships "
                "(goal, creator_id, partner_id, status, invite_token, activated_at) "
                "VALUES ('Study SQL', %s, %s, 'active', %s, now()) RETURNING id",
                (creator, partner, secrets.token_urlsafe(32)),
            ).fetchone()["id"]
            event = db.execute(
                "INSERT INTO events (event_type, partnership_id, payload) "
                "VALUES ('streak_broken', %s, '{\"missed_date\":\"2026-01-30\"}') "
                "RETURNING id", (partnership,),
            ).fetchone()["id"]

            db.execute((ROOT / "migrations" / "004_chai_stakes.sql").read_text(
                encoding="utf-8"
            ))

            row = db.execute(
                "SELECT broken_on, payload FROM events WHERE id = %s", (event,)
            ).fetchone()
            assert row["broken_on"].isoformat() == "2026-01-30"
            assert row["payload"]["rule_version"] == "v1"
            assert db.execute(
                "SELECT goal, forfeit_text FROM partnerships WHERE id = %s",
                (partnership,),
            ).fetchone() == {"goal": "Study SQL", "forfeit_text": None}
            assert db.execute("SELECT count(*) AS total FROM ledger").fetchone()["total"] == 0
        finally:
            db.execute("SET search_path TO public")
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
