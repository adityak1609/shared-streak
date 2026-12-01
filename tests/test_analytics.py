"""Exercise the published analytics queries with known PostgreSQL cohorts."""

import os
import secrets
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def analytics_db():
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL")
    schema = "test_analytics_" + secrets.token_hex(6)
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            for migration in sorted((ROOT / "migrations").glob("*.sql")):
                db.execute(migration.read_text(encoding="utf-8"))
            yield db
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def add_user(db, username):
    return db.execute(
        "INSERT INTO users (username, password_hash) VALUES (%s, 'test') RETURNING id",
        (username,),
    ).fetchone()["id"]


def add_pair(db, creator, partner, rule=None):
    return db.execute(
        "INSERT INTO partnerships (goal, creator_id, partner_id, status, invite_token, activated_at, "
        "source, match_rule, match_category) "
        "VALUES ('Study', %s, %s, 'active', %s, '2020-01-01 08:30+05:30', %s, %s, %s) "
        "RETURNING id",
        (creator, partner, secrets.token_urlsafe(32), "match" if rule else "invite", rule,
         "study" if rule else None),
    ).fetchone()["id"]


def add_event(db, event_type, user, partnership=None, payload=None):
    db.execute(
        "INSERT INTO events (event_type, user_id, partnership_id, payload) VALUES (%s, %s, %s, %s)",
        (event_type, user, partnership, Jsonb(payload or {})),
    )


def check_in_days(db, partnership, user, first_day, last_day):
    db.execute(
        "INSERT INTO check_ins (partnership_id, user_id, checked_in_at) "
        "SELECT %s, %s, (day::date + time '12:00') AT TIME ZONE app_timezone() "
        "FROM generate_series(%s::timestamp, %s::timestamp, interval '1 day') dates(day)",
        (partnership, user, first_day, last_day),
    )


def results(db, name):
    query = (ROOT / "sql" / "analytics" / name).read_text(encoding="utf-8")
    return db.execute(query).fetchall()


def test_analytics_cohorts_distinguish_saves_responses_and_early_exits(analytics_db):
    db = analytics_db
    inviter, invitee, a1, a2, b1, b2 = [
        add_user(db, name) for name in ("inviter", "invitee", "team_a1", "team_a2", "team_b1", "team_b2")
    ]
    invited = add_pair(db, inviter, invitee)
    add_event(db, "invite_created", inviter, invited)
    add_event(db, "invite_opened", invitee, invited)
    add_event(db, "invite_opened", invitee, invited)
    add_event(db, "invite_accepted", invitee, invited)
    add_event(db, "signup", inviter)
    add_event(db, "signup", invitee, invited, {"ref": "group"})
    add_event(db, "signup", a1, invited, {"ref": "recap_1"})

    check_in_days(db, invited, inviter, "2020-01-01", "2020-01-14")
    check_in_days(db, invited, invitee, "2020-01-03", "2020-01-14")
    db.execute(
        "INSERT INTO saves (partnership_id, covered_date, used_by, created_at) "
        "VALUES (%s, '2020-01-01', %s, '2020-01-02 09:00+05:30')",
        (invited, inviter),
    )
    # Two windows overlap at midnight. The response goes to the newer nudge.
    db.execute(
        "INSERT INTO nudges (partnership_id, from_user, to_user, sent_at, tone) VALUES "
        "(%s, %s, %s, '2020-01-01 23:50+05:30', 'hype'), "
        "(%s, %s, %s, '2020-01-02 00:05+05:30', 'neutral')",
        (invited, inviter, invitee, invited, inviter, invitee),
    )
    db.execute(
        "INSERT INTO check_ins (partnership_id, user_id, checked_in_at) "
        "VALUES (%s, %s, '2020-01-02 00:30+05:30')", (invited, invitee),
    )

    solo = db.execute(
        "INSERT INTO partnerships (goal, creator_id, invite_token) VALUES ('Read', %s, %s) RETURNING id",
        (inviter, secrets.token_urlsafe(32)),
    ).fetchone()["id"]
    check_in_days(db, solo, inviter, "2019-12-31", "2020-01-01")

    match_a = add_pair(db, a1, a2, "A")
    check_in_days(db, match_a, a1, "2020-01-01", "2020-01-14")
    check_in_days(db, match_a, a2, "2020-01-01", "2020-01-14")
    match_b = add_pair(db, b1, b2, "B")
    check_in_days(db, match_b, b1, "2020-01-01", "2020-01-01")
    check_in_days(db, match_b, b2, "2020-01-01", "2020-01-01")
    db.execute(
        "UPDATE partnerships SET status = 'ended', ended_at = '2020-01-02 10:00+05:30', "
        "end_reason = 'match_left' WHERE id = %s", (match_b,),
    )

    funnel = results(db, "01_invite_funnel.sql")[0]
    assert funnel["links_created"] == funnel["links_opened"] == funnel["invites_accepted"] == 1
    assert funnel["day_one_eligible"] == funnel["day_14_eligible"] == 1
    assert funnel["both_done_day_one"] == 0
    assert funnel["streak_alive_day_14"] == 1

    survival = results(db, "02_match_survival.sql")
    assert len(survival) == 28
    assert all(row["eligible_pairs"] == 1 for row in survival)
    assert [row["surviving_pairs"] for row in survival if row["match_rule"] == "A"] == [1] * 14
    assert [row["surviving_pairs"] for row in survival if row["match_rule"] == "B"] == [1] + [0] * 13

    responses = results(db, "03_nudge_response.sql")
    assert [(row["tone"], row["nudges"], row["check_ins_within_two_hours"]) for row in responses] == [
        ("hype", 1, 0), ("neutral", 1, 1),
    ]
    assert results(db, "04_signup_sources.sql") == [
        {"ref": "group", "signups": 1}, {"ref": "recap_1", "signups": 1}, {"ref": None, "signups": 1},
    ]
    activity = results(db, "05_paired_solo_activity.sql")
    assert [(row["mode"], row["active_user_days"], row["active_users"]) for row in activity] == [
        ("paired", 57, 6), ("solo", 1, 1),
    ]
