"""Real PostgreSQL recap generation, privacy gates, and attribution."""

import io
import os
import re
import secrets
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from PIL import Image
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import create_app
from app.recaps import ensure_recaps, validated_recap_source


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")


@pytest.fixture
def env():
    schema = "test_recaps_" + secrets.token_hex(6)
    db = psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row)
    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        for path in sorted((ROOT / "migrations").glob("*.sql")):
            db.execute(path.read_text(encoding="utf-8"))
        app = create_app({"TESTING": True, "SECRET_KEY": "recap-test-secret",
                          "DATABASE_URL": make_conninfo(os.environ["TEST_DATABASE_URL"], options=f"-c search_path={schema}"),
                          "SESSION_COOKIE_SECURE": False, "PUBLIC_BASE_URL": "https://pairs.example"})
        users = [db.execute(
            "INSERT INTO users (username, password_hash) VALUES (%s, 'hash') RETURNING id",
            (name,),
        ).fetchone()["id"] for name in ("alpha", "beta", "outsider")]
        today = db.execute("SELECT app_local_date(now()) AS day").fetchone()["day"]
        yield db, app, users, today
    finally:
        db.execute("SET search_path TO public")
        db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        db.close()


def pair(db, users, start):
    return db.execute(
        "INSERT INTO partnerships (goal, creator_id, partner_id, status, invite_token, activated_at) "
        "VALUES ('Practice SQL for twenty minutes', %s, %s, 'active', %s, "
        "(%s::date + time '00:00') AT TIME ZONE app_timezone()) RETURNING id",
        (users[0], users[1], secrets.token_urlsafe(32), start),
    ).fetchone()["id"]


def complete(db, pid, users, start, count, late=False):
    for index, user in enumerate(users[:2]):
        db.execute(
            "INSERT INTO check_ins (partnership_id, user_id, checked_in_at) "
            "SELECT %s, %s, (day::date + %s::time) AT TIME ZONE app_timezone() "
            "FROM generate_series(%s::date, %s::date, interval '1 day') day",
            (pid, user, "23:00" if late and index == 0 else "12:00", start, start + timedelta(days=count - 1)),
        )


def member(app, user_id, name):
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=user_id, username=name, csrf_token="test-csrf")
    return client


def approve(client, card):
    path = f"/partnerships/{card['partnership_id']}/recaps/{card['id']}"
    page = client.get(path)
    assert page.status_code == 200
    snapshot = re.search(rb'name="snapshot_hash" value="([^"]+)"', page.data).group(1).decode()
    assert client.post(path + "/consent", data={"csrf_token": "test-csrf", "decision": "allow",
                                               "snapshot_hash": snapshot}).status_code == 302
    return snapshot


def generated(db, pid, today):
    with db.transaction():
        ensure_recaps(db, pid, datetime.combine(today, time(12), timezone.utc))
    return db.execute("SELECT * FROM recap_cards WHERE partnership_id = %s ORDER BY period_end", (pid,)).fetchall()


def test_historical_milestones_and_completed_ist_weeks(env):
    db, app, users, today = env
    start = today - timedelta(days=110)
    pid = pair(db, users, start)
    complete(db, pid, users, start, 100)
    cards = generated(db, pid, today)
    milestones = [c for c in cards if c["kind"] == "milestone"]
    assert [c["milestone"] for c in milestones] == [7, 30, 100]
    assert [c["metrics"]["current_streak"] for c in milestones] == [7, 30, 100]
    assert all(c["period_end"] == start + timedelta(days=c["milestone"] - 1) for c in milestones)
    weekly = [c for c in cards if c["kind"] == "weekly"]
    assert weekly and all(c["period_start"].weekday() == 0 and c["period_end"].weekday() == 6 for c in weekly)
    assert all(c["period_end"] < today for c in weekly)
    assert len(generated(db, pid, today)) == len(cards)
    assert db.execute("SELECT count(*) AS n FROM events WHERE event_type='recap_created'").fetchone()["n"] == len(cards)


def test_dual_consent_png_and_revocation(env):
    db, app, users, today = env
    pid = pair(db, users, today - timedelta(days=10))
    complete(db, pid, users, today - timedelta(days=9), 7)
    card = next(c for c in generated(db, pid, today) if c["kind"] == "milestone")
    a, b, stranger = [member(app, user, name) for user, name in zip(users, ("alpha", "beta", "outsider"))]
    public = app.test_client()
    path = f"/recap/{card['token']}"
    private = f"/partnerships/{pid}/recaps/{card['id']}"
    assert a.get(private).status_code == 200
    assert stranger.get(private).status_code == 404
    assert public.get(path).status_code == public.get(path + ".png").status_code == 404
    approve(a, card)
    assert a.get(path + ".png").status_code == 404
    approve(b, card)
    assert public.get(path).status_code == 200
    png = public.get(path + ".png")
    assert png.status_code == 200 and png.mimetype == "image/png"
    image = Image.open(io.BytesIO(png.data))
    assert image.size == (1200, 630) and len(image.getcolors(1200 * 630)) > 20
    assert "no-store" in png.headers["Cache-Control"]
    assert stranger.post(private + "/consent", data={"csrf_token": "test-csrf", "decision": "revoke"}).status_code == 404
    assert a.post(private + "/consent", data={"csrf_token": "test-csrf", "decision": "revoke"}).status_code == 302
    assert public.get(path).status_code == a.get(path + ".png").status_code == 404


def test_weekly_metrics_and_changes_require_new_approvals(env):
    db, app, users, today = env
    monday = today - timedelta(days=today.weekday() + 7)
    pid = pair(db, users, monday)
    complete(db, pid, users, monday, 7, late=True)
    card = next(c for c in generated(db, pid, today) if c["kind"] == "weekly")
    assert card["metrics"] == {"creator": "alpha", "partner": "beta", "goal": "Practice SQL for twenty minutes",
                                "current_streak": 7, "best_weekday": "Monday", "late_checkin_percent": 50,
                                "check_in_count": 14, "shared_days": 7}
    a, b = member(app, users[0], "alpha"), member(app, users[1], "beta")
    old_hash = approve(a, card)
    approve(b, card)
    db.execute("UPDATE check_ins SET checked_in_at = checked_in_at - interval '1 hour' "
               "WHERE partnership_id = %s AND user_id = %s AND local_date = %s", (pid, users[0], monday))
    assert app.test_client().get(f"/recap/{card['token']}").status_code == 404
    row = db.execute("SELECT creator_consent_at, partner_consent_at FROM recap_cards WHERE id = %s", (card["id"],)).fetchone()
    assert row == {"creator_consent_at": None, "partner_consent_at": None}
    assert a.post(f"/partnerships/{pid}/recaps/{card['id']}/consent", data={
        "csrf_token": "test-csrf", "decision": "allow", "snapshot_hash": old_hash}).status_code == 409


def test_signup_attribution_requires_visited_live_shared_card(env):
    db, app, users, today = env
    pid = pair(db, users, today - timedelta(days=10))
    complete(db, pid, users, today - timedelta(days=9), 7)
    card = next(c for c in generated(db, pid, today) if c["kind"] == "milestone")
    approve(member(app, users[0], "alpha"), card)
    approve(member(app, users[1], "beta"), card)
    ref = f"recap_{pid}"
    assert validated_recap_source(db, ref, None) is None
    visitor = app.test_client()
    assert visitor.head(f"/recap/{card['token']}?ref={ref}").status_code == 200
    with visitor.session_transaction() as session:
        assert "recap_source" not in session
    assert db.execute("SELECT 1 FROM events WHERE event_type = 'recap_opened'").fetchone() is None
    public = visitor.get(f"/recap/{card['token']}?ref={ref}")
    assert public.status_code == 200 and f"ref={ref}".encode() in public.data
    with visitor.session_transaction() as session:
        source = session["recap_source"]
    assert validated_recap_source(db, ref, source) == {"ref": ref, "partnership_id": pid, "recap_id": card["id"]}
    page = visitor.get("/signup", query_string={"ref": ref})
    csrf = re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()
    assert f'name="recap_ref" value="{ref}"'.encode() in page.data
    response = visitor.post("/signup", data={"csrf_token": csrf, "recap_ref": ref,
                                             "username": "newarrival", "password": "password123",
                                             "acknowledge_notice": "yes"})
    assert response.status_code == 302
    assert db.execute("SELECT signup_ref FROM users WHERE username='newarrival'").fetchone()["signup_ref"] == ref
    signup = db.execute("SELECT payload FROM events e JOIN users u ON u.id=e.user_id "
                        "WHERE u.username='newarrival' AND event_type='signup'").fetchone()
    assert signup["payload"] == {"ref": ref, "recap_id": card["id"]}
    db.execute("UPDATE recap_cards SET partner_consent_at=NULL WHERE id=%s", (card["id"],))
    assert validated_recap_source(db, ref, source) is None
