"""Save eligibility, concurrency, and streak behavior on PostgreSQL."""

import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.errors import CheckViolation
from psycopg.rows import dict_row

from app import create_app
from app.stakes import reconcile_breaks
from scripts.migrate import migration_files


@pytest.fixture(scope="module")
def database():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL")
    schema = "test_saves_" + secrets.token_hex(6)
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            for _, path in migration_files():
                db.execute(path.read_text(encoding="utf-8"))
            yield db, make_conninfo(url, options=f"-c search_path={schema}")
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def pair(database):
    db, _ = database
    suffix = secrets.token_hex(5)
    users = [db.execute(
        "INSERT INTO users (username, password_hash) VALUES (%s, 'hash') RETURNING id, username",
        (name + suffix,),
    ).fetchone() for name in ("creator", "partner", "outsider")]
    partner_id = db.execute(
        """
        INSERT INTO partnerships (goal, creator_id, partner_id, status, invite_token,
                                  activated_at, forfeit_text)
        VALUES ('Study SQL', %s, %s, 'active', %s, '2025-01-01T00:00:00+05:30', 'One chai')
        RETURNING id
        """,
        (users[0]["id"], users[1]["id"], secrets.token_urlsafe(32)),
    ).fetchone()["id"]
    return partner_id, users


def check_in(db, pair_id, user_id, day):
    db.execute(
        "INSERT INTO check_ins (partnership_id, user_id, checked_in_at) "
        "VALUES (%s, %s, (%s::date + time '12:00') AT TIME ZONE app_timezone())",
        (pair_id, user_id, day),
    )


def insert_save(db, pair_id, user_id, day, when):
    return db.execute(
        "INSERT INTO saves (partnership_id, used_by, covered_date, created_at) "
        "VALUES (%s, %s, %s, %s) RETURNING covered_month, quota_slot",
        (pair_id, user_id, day, when),
    ).fetchone()


def test_save_at_month_boundary_and_monthly_cap(database, pair):
    db, _ = database
    pair_id, (creator, _, _) = pair
    user_id = creator["id"]
    for day in ("2026-01-28", "2026-01-29", "2026-01-31", "2026-02-01"):
        check_in(db, pair_id, user_id, day)

    assert insert_save(db, pair_id, user_id, "2026-01-28", "2026-01-29T12:00:00+05:30")["quota_slot"] == 1
    assert insert_save(db, pair_id, user_id, "2026-01-31", "2026-02-01T00:01:00+05:30") == {
        "covered_month": date(2026, 1, 1), "quota_slot": 2,
    }
    with pytest.raises(CheckViolation) as exc:
        insert_save(db, pair_id, user_id, "2026-01-29", "2026-01-30T12:00:00+05:30")
    assert exc.value.diag.constraint_name == "save_month_quota"
    assert insert_save(db, pair_id, user_id, "2026-02-01", "2026-02-02T12:00:00+05:30") == {
        "covered_month": date(2026, 2, 1), "quota_slot": 1,
    }


def test_only_following_day_and_sole_checker_may_save(database, pair):
    db, _ = database
    pair_id, (creator, partner, _) = pair
    check_in(db, pair_id, creator["id"], "2026-01-31")
    with pytest.raises(CheckViolation) as exc:
        insert_save(db, pair_id, creator["id"], "2026-01-31", "2026-02-02T00:01:00+05:30")
    assert exc.value.diag.constraint_name == "save_following_day"
    with pytest.raises(CheckViolation) as exc:
        insert_save(db, pair_id, partner["id"], "2026-01-31", "2026-02-01T23:59:00+05:30")
    assert exc.value.diag.constraint_name == "save_requires_sole_check_in"
    check_in(db, pair_id, partner["id"], "2026-01-31")
    with pytest.raises(CheckViolation) as exc:
        insert_save(db, pair_id, creator["id"], "2026-01-31", "2026-02-01T23:59:00+05:30")
    assert exc.value.diag.constraint_name == "save_requires_sole_check_in"


def test_last_quota_slot_is_claimed_once(database, pair):
    db, connection = database
    pair_id, (creator, _, _) = pair
    user_id = creator["id"]
    for day in ("2026-01-27", "2026-01-28", "2026-01-29"):
        check_in(db, pair_id, user_id, day)
    insert_save(db, pair_id, user_id, "2026-01-27", "2026-01-28T08:00:00+05:30")
    start = Barrier(2)

    def compete(day):
        with psycopg.connect(connection, autocommit=True, row_factory=dict_row) as competing_db:
            next_day = date.fromisoformat(day) + timedelta(days=1)
            start.wait(timeout=10)
            try:
                return insert_save(competing_db, pair_id, user_id, day,
                                   f"{next_day}T08:00:00+05:30")["quota_slot"]
            except CheckViolation as exc:
                return exc.diag.constraint_name

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(compete, ("2026-01-28", "2026-01-29")))
    assert 2 in results and "save_month_quota" in results
    assert db.execute("SELECT count(*) AS n FROM saves WHERE partnership_id = %s",
                      (pair_id,)).fetchone()["n"] == 2


def test_dashboard_save_keeps_the_run_without_faking_a_check_in(database, pair):
    db, connection = database
    pair_id, (creator, partner, outsider) = pair
    yesterday = db.execute("SELECT app_local_date(now()) - 1 AS day").fetchone()["day"]
    for offset in range(1, 4):
        for user in (creator, partner):
            check_in(db, pair_id, user["id"], yesterday - timedelta(days=offset))
    check_in(db, pair_id, creator["id"], yesterday)

    app = create_app({"TESTING": True, "SECRET_KEY": "saves-test", "DATABASE_URL": connection,
                      "SESSION_COOKIE_SECURE": False})

    def client_for(user):
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=user["id"], username=user["username"], csrf_token="save-csrf")
        return client

    creator_client = client_for(creator)
    partner_client = client_for(partner)
    route = f"/partnerships/{pair_id}/save"
    form = {"covered_date": yesterday.isoformat(), "csrf_token": "save-csrf"}
    assert b"Save yesterday" in creator_client.get("/dashboard").data
    waiting = partner_client.get("/dashboard").data
    assert b"Your partner can still" in waiting and b"Save yesterday" not in waiting
    assert client_for(outsider).post(route, data=form).status_code == 404
    assert partner_client.post(route, data=form).status_code == 302
    assert creator_client.post(route, data={**form, "csrf_token": "bad"}).status_code == 400
    assert creator_client.post(route, data=form).status_code == 302
    assert creator_client.post(route, data=form).status_code == 302
    page = creator_client.get("/dashboard").data
    assert b"A save covered yesterday" in page and b"Check in today" in page

    assert db.execute("SELECT current_streak FROM streak_stats WHERE partnership_id = %s",
                      (pair_id,)).fetchone()["current_streak"] == 4
    assert db.execute("SELECT count(*) AS n FROM check_ins WHERE partnership_id = %s AND local_date = %s",
                      (pair_id, yesterday)).fetchone()["n"] == 1
    assert db.execute("SELECT count(*) AS n FROM events WHERE partnership_id = %s AND event_type = 'save_used'",
                      (pair_id,)).fetchone()["n"] == 1

    # Advance to the first instant the saved date would have been finalized.
    with app.app_context(), db.transaction():
        locked = db.execute("SELECT * FROM partnerships WHERE id = %s FOR UPDATE", (pair_id,)).fetchone()
        later = db.execute("SELECT (%s::date + 2)::timestamp AT TIME ZONE app_timezone() AS at",
                           (yesterday,)).fetchone()["at"]
        reconcile_breaks(db, locked, later)
    assert db.execute("SELECT count(*) AS n FROM ledger WHERE partnership_id = %s",
                      (pair_id,)).fetchone()["n"] == 0
    assert db.execute("SELECT count(*) AS n FROM events WHERE partnership_id = %s AND event_type = 'streak_broken'",
                      (pair_id,)).fetchone()["n"] == 0


def test_saved_day_joins_runs_and_only_the_next_break_creates_a_debt(database, pair):
    db, connection = database
    pair_id, (creator, partner, _) = pair
    for day in ("2026-01-27", "2026-01-28", "2026-01-29", "2026-01-31", "2026-02-01", "2026-02-02"):
        for user in (creator, partner):
            check_in(db, pair_id, user["id"], day)
    check_in(db, pair_id, creator["id"], "2026-01-30")
    check_in(db, pair_id, partner["id"], "2026-02-03")

    runs = "SELECT days FROM streak_runs WHERE partnership_id = %s ORDER BY first_day"
    assert db.execute(runs, (pair_id,)).fetchall() == [{"days": 3}, {"days": 3}]
    insert_save(db, pair_id, creator["id"], "2026-01-30", "2026-01-31T23:59:00+05:30")
    assert db.execute(runs, (pair_id,)).fetchall() == [{"days": 7}]

    app = create_app({"TESTING": True, "SECRET_KEY": "saves-test", "DATABASE_URL": connection,
                      "SESSION_COOKIE_SECURE": False})
    with app.app_context(), db.transaction():
        locked = db.execute("SELECT * FROM partnerships WHERE id = %s FOR UPDATE", (pair_id,)).fetchone()
        after_window = db.execute("SELECT '2026-02-05T00:01:00+05:30'::timestamptz AS at").fetchone()["at"]
        reconcile_breaks(db, locked, after_window)
        reconcile_breaks(db, locked, after_window)

    assert db.execute("SELECT broken_on, owed_by, owed_to FROM ledger WHERE partnership_id = %s",
                      (pair_id,)).fetchall() == [{"broken_on": date(2026, 2, 3),
                                                  "owed_by": creator["id"], "owed_to": partner["id"]}]
    assert db.execute("SELECT broken_on FROM events WHERE partnership_id = %s AND event_type = 'streak_broken'",
                      (pair_id,)).fetchall() == [{"broken_on": date(2026, 2, 3)}]
