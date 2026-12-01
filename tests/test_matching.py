"""Run Match Me against an isolated PostgreSQL schema."""

import os
import re
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import create_app
from app.matching import run_matching


ROOT = Path(__file__).resolve().parents[1]
TOKEN = re.compile(rb'name="csrf_token" value="([^"]+)"')


@pytest.fixture
def match_db():
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL")
    schema = "test_match_" + secrets.token_hex(6)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            conninfo = make_conninfo(dsn, options=f"-c search_path={schema}")
            with psycopg.connect(conninfo, autocommit=True, row_factory=dict_row) as db:
                for migration in sorted((ROOT / "migrations").glob("*.sql")):
                    db.execute(migration.read_text(encoding="utf-8"))
                yield db, conninfo
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def add_user(db, username):
    return db.execute(
        "INSERT INTO users (username, password_hash) VALUES (%s, 'hash') RETURNING id",
        (username,),
    ).fetchone()["id"]


def queue_user(db, username, arm, window, category="study"):
    user_id = add_user(db, username)
    db.execute(
        "INSERT INTO match_preferences (user_id, category, check_in_window, arm, queued_at) "
        "VALUES (%s, %s, %s, %s, clock_timestamp())",
        (user_id, category, window, arm),
    )
    return user_id


def app_for(dsn):
    return create_app({
        "TESTING": True, "SECRET_KEY": "match-me-test", "DATABASE_URL": dsn,
        "SESSION_COOKIE_SECURE": False, "PUBLIC_BASE_URL": "",
    })


def signed_in(app, user_id, username):
    client = app.test_client()
    with client.session_transaction() as state:
        state.update(user_id=user_id, username=username)
    return client


def create_match(db, owner_id, partner_id, age_hours=0):
    return db.execute(
        "INSERT INTO partnerships (goal, creator_id, partner_id, status, invite_token, "
        "activated_at, source, match_rule, match_category) "
        "VALUES ('Study', %s, %s, 'active', %s, "
        "clock_timestamp() - %s * interval '1 hour', 'match', 'A', 'study') "
        "RETURNING id, invite_token",
        (owner_id, partner_id, secrets.token_urlsafe(32), age_hours),
    ).fetchone()


def test_empty_and_odd_pools_log_both_seats_and_keep_arms(match_db):
    db, _ = match_db
    empty = run_matching(db)
    assert (empty["pairs"], empty["waiting"]) == (0, 0)
    assert db.execute("SELECT 1 FROM events").fetchone() is None

    first = queue_user(db, "early_bird", "A", "morning")
    second = queue_user(db, "sunrise", "A", "morning")
    waiting = queue_user(db, "night_owl", "A", "night")
    run = run_matching(db)
    assert (run["pairs"], run["waiting"]) == (1, 1)
    pair = db.execute(
        "SELECT creator_id, partner_id, source, match_rule, match_category, forfeit_text "
        "FROM partnerships"
    ).fetchone()
    assert pair == {"creator_id": first, "partner_id": second, "source": "match",
                    "match_rule": "A", "match_category": "study", "forfeit_text": None}
    created = db.execute(
        "SELECT payload FROM events WHERE event_type = 'match_created'"
    ).fetchone()
    assert created["payload"]["arm"] == "A"

    follow_up = run_matching(db)
    assert (follow_up["pairs"], follow_up["waiting"]) == (0, 1)
    events = db.execute(
        "SELECT user_id, partnership_id, payload FROM events "
        "WHERE event_type = 'match_attempted' ORDER BY id"
    ).fetchall()
    assert [row["user_id"] for row in events] == [first, second, waiting, waiting]
    assert [row["payload"]["arm"] for row in events] == ["A"] * 4
    assert [row["payload"]["outcome"] for row in events] == [
        "paired", "paired", "waiting", "waiting",
    ]
    assert [row["payload"]["run_id"] for row in events] == [run["run_id"]] * 3 + [follow_up["run_id"]]
    assert events[0]["partnership_id"] == events[1]["partnership_id"]


def test_b_can_pair_different_windows_and_concurrent_runs_do_not_double_match(match_db):
    db, dsn = match_db
    owner = queue_user(db, "fitness_first", "B", "morning", "fitness")
    partner = queue_user(db, "fitness_late", "B", "evening", "fitness")
    queue_user(db, "study_only", "B", "morning")
    queue_user(db, "other_arm", "A", "evening", "fitness")

    def run():
        with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
            return run_matching(conn)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert sorted(result["pairs"] for result in results) == [0, 1]
    assert db.execute(
        "SELECT creator_id, partner_id, match_rule FROM partnerships"
    ).fetchall() == [{"creator_id": owner, "partner_id": partner, "match_rule": "B"}]

    # The same user cannot enter a second active match, even in the opposite seat.
    new_user = add_user(db, "another_user")
    with pytest.raises(errors.UniqueViolation):
        create_match(db, new_user, owner)


def test_settings_opt_out_and_rejoin_keep_original_assignment(match_db, monkeypatch):
    db, dsn = match_db
    user_id = add_user(db, "volunteer")
    client = signed_in(app_for(dsn), user_id, "volunteer")
    choices = iter(("A", "B"))
    monkeypatch.setattr("app.matching.secrets.choice", lambda options: next(choices))
    endpoint = "/settings/match"
    token = TOKEN.search(client.get(endpoint).data).group(1).decode()
    form = {"csrf_token": token, "category": "placement", "check_in_window": "night"}

    assert client.post(endpoint, data={**form, "find_partner": "yes"}).status_code == 302
    assert b"on the waiting list" in client.get(endpoint).data
    assert client.post(endpoint, data=form).status_code == 302
    assert db.execute(
        "SELECT arm, queued_at FROM match_preferences WHERE user_id = %s", (user_id,),
    ).fetchone() == {"arm": "A", "queued_at": None}
    assert client.post(endpoint, data={**form, "find_partner": "yes"}).status_code == 302
    assert run_matching(db)["waiting"] == 1
    assert db.execute(
        "SELECT payload ->> 'arm' AS arm FROM events WHERE event_type = 'match_attempted'"
    ).fetchone()["arm"] == "A"
    assert next(choices) == "B"


def test_member_can_leave_once_within_48_hours_and_no_debt(match_db):
    db, dsn = match_db
    creator_id = add_user(db, "leaver")
    partner_id = add_user(db, "teammate")
    outsider_id = add_user(db, "outsider")
    match = create_match(db, creator_id, partner_id, age_hours=47)
    app = app_for(dsn)
    client = signed_in(app, partner_id, "teammate")
    outsider = signed_in(app, outsider_id, "outsider")
    path = f"/partnerships/{match['id']}/leave"

    def leave(actor):
        csrf = TOKEN.search(actor.get("/settings/match").data).group(1).decode()
        return actor.post(path, data={"csrf_token": csrf})

    assert outsider.get(f"/invite/{match['invite_token']}").status_code == 404
    assert client.post(path, data={}).status_code == 400
    assert leave(outsider).status_code == 404
    assert leave(client).status_code == 302
    assert leave(client).status_code == 302
    row = db.execute(
        "SELECT status, ended_at, end_reason FROM partnerships WHERE id = %s", (match["id"],),
    ).fetchone()
    assert (row["status"], row["end_reason"]) == ("ended", "match_left")
    assert row["ended_at"] is not None
    assert db.execute("SELECT 1 FROM active_match_members").fetchone() is None
    assert db.execute("SELECT 1 FROM ledger").fetchone() is None
    events = db.execute("SELECT user_id FROM events WHERE event_type = 'match_left'").fetchall()
    assert events == [{"user_id": partner_id}]
    page = client.get("/dashboard")
    assert b"This goal has ended" in page.data
    assert b"Not yet today" not in page.data
    assert b"day shared streak" not in page.data
    assert b"best streak" in page.data

    match = create_match(db, creator_id, partner_id, age_hours=48)
    path = f"/partnerships/{match['id']}/leave"
    assert leave(client).status_code == 409
    assert db.execute("SELECT count(*) AS total FROM active_match_members").fetchone()["total"] == 2


def test_operator_cli_requires_correct_token(match_db):
    _, dsn = match_db
    env = {**os.environ, "DATABASE_URL": dsn, "MATCH_ADMIN_TOKEN": "test-match-token"}
    args = [sys.executable, "-m", "scripts.match_me", "--token-stdin"]
    bad = subprocess.run(args, cwd=ROOT, env=env, input="incorrect\n", text=True, capture_output=True)
    assert bad.returncode != 0
    assert "Incorrect Match Me" in bad.stderr
    good = subprocess.run(args, cwd=ROOT, env=env, input="test-match-token\n", text=True,
                          capture_output=True)
    assert good.returncode == 0, good.stderr
    assert "0 new pairs, 0 still waiting" in good.stdout
