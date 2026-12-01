"""Real PostgreSQL regressions for each v3 application milestone."""

import os
import re
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.errors import ExclusionViolation
from psycopg.rows import dict_row
from werkzeug.security import generate_password_hash

from app import create_app, reminders
from app.recaps import ensure_recaps
from scripts.migrate import migration_files


pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")
BOT_HEADER = {"X-Telegram-Bot-Api-Secret-Token": "test-hook"}
TICK_HEADER = {"Authorization": "Bearer test-tick"}
PASSWORD = "password-for-tests"
DAY = date(2026, 1, 20)
IST = ZoneInfo("Asia/Kolkata")
CSRF = "test-csrf"
FORM = {"csrf_token": CSRF}


def test_production_error_log_excludes_path_and_exception_message(caplog):
    app = create_app({"SECRET_KEY": "test-cookie", "DATABASE_URL": "unused", "TESTING": False})

    @app.get("/error-check/<token>")
    def error_check(token):
        raise RuntimeError("private database text")

    result = app.test_client().get("/error-check/private-link-token")
    assert result.status_code == 500
    assert "endpoint=error_check error=RuntimeError" in caplog.text
    assert "private database text" not in caplog.text
    assert "private-link-token" not in caplog.text


@pytest.fixture
def env():
    schema = "test_v3_" + secrets.token_hex(6)
    with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            for _, path in migration_files():
                db.execute(path.read_text(encoding="utf-8"))
            app = create_app({
                "TESTING": True, "SECRET_KEY": "v3-test-cookie",
                "SESSION_COOKIE_SECURE": False, "PUBLIC_BASE_URL": "https://pairs.example",
                "DATABASE_URL": make_conninfo(os.environ["TEST_DATABASE_URL"], options=f"-c search_path={schema}"),
                "TICK_TOKEN": "test-tick", "TELEGRAM_WEBHOOK_SECRET": "test-hook",
                "TELEGRAM_BOT_USERNAME": "workshop_bot", "TELEGRAM_BOT_TOKEN": "123:unit_test",
            })
            yield db, app
        finally:
            db.execute("SET search_path TO public")
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def add_user(db, username, acknowledge=True, password_hash="fixture"):
    return db.execute(
        "INSERT INTO users (username, password_hash, data_notice_acknowledged_at) "
        "VALUES (%s, %s, CASE WHEN %s THEN now() END) RETURNING id",
        (username, password_hash, acknowledge),
    ).fetchone()["id"]


def signed_in(app, user, username="testmember"):
    client = app.test_client()
    with client.session_transaction() as saved:
        saved.update(user_id=user, username=username, csrf_token=CSRF)
    return client


def local_clock(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), IST)


def season(db, start):
    return db.execute(
        "INSERT INTO seasons (name, starts_on, ends_on) VALUES ('Workshop', %s, %s) RETURNING id",
        (start, start + timedelta(days=29)),
    ).fetchone()["id"]


def make_pair(db, a, b, started, *, stake=None, matched=False):
    return db.execute(
        """
        INSERT INTO partnerships (goal, creator_id, partner_id, status, invite_token, activated_at,
                                  created_at, forfeit_text, source, match_rule, match_category)
        VALUES ('Daily reading', %s, %s, 'active', %s, %s, %s, %s, %s, %s, %s)
        RETURNING id, invite_token, season_id
        """,
        (a, b, secrets.token_urlsafe(32), started, started, stake,
         "match" if matched else "invite", "A" if matched else None, "study" if matched else None),
    ).fetchone()


def check_at(db, pair_id, user, at):
    db.execute("INSERT INTO check_ins (partnership_id, user_id, checked_in_at) VALUES (%s, %s, %s)",
               (pair_id, user, at))


def link(db, user, chat_id):
    db.execute("INSERT INTO telegram_links (user_id, chat_id) VALUES (%s, %s)", (user, chat_id))


def message(client, chat_id, text, headers=BOT_HEADER):
    return client.post("/webhooks/telegram", headers=headers, json={"message": {
        "chat": {"id": chat_id, "type": "private"}, "from": {"id": chat_id}, "text": text,
    }})


def callback(client, chat_id, pair_id, day):
    return client.post("/webhooks/telegram", headers=BOT_HEADER, json={"callback_query": {
        "id": "callback-test", "from": {"id": chat_id},
        "message": {"chat": {"id": chat_id, "type": "private"}},
        "data": f"checkin:{pair_id}:{day}",
    }})


def test_season_enrolls_on_activation_and_renders_banner(env):
    db, app = env
    today = db.execute("SELECT app_local_date(now()) AS date").fetchone()["date"]
    owner, guest = add_user(db, "owner"), add_user(db, "guest")
    creator, partner = signed_in(app, owner), signed_in(app, guest)
    enrolled = season(db, today - timedelta(days=11))
    with pytest.raises(ExclusionViolation):
        season(db, today)
    goal = creator.post("/goals/new", data={**FORM, "goal": "Read every day"})
    invite = goal.headers["Location"]
    pending = db.execute("SELECT id, season_id FROM partnerships").fetchone()
    assert pending["season_id"] is None
    assert partner.post(invite + "/accept", data=FORM).status_code == 302
    assert db.execute("SELECT season_id FROM partnerships").fetchone()["season_id"] == enrolled
    assert b"Day 12 of 30" in creator.get("/dashboard").data
    assert creator.get(f"/partnerships/{pending['id']}/season").status_code == 404
    assert creator.post(f"/partnerships/{pending['id']}/nudge", data=FORM).status_code == 409
    match = make_pair(db, owner, guest, local_clock(today, 1), matched=True)
    assert match["season_id"] == enrolled


def test_season_summary_clips_the_streak_and_blocks_outsiders(env):
    db, app = env
    a, b, stranger = [add_user(db, name) for name in ("alpha", "beta", "stranger")]
    season(db, DAY)
    last = DAY + timedelta(days=29)
    pair = make_pair(db, a, b, local_clock(DAY, 8))["id"]
    for day in (last - timedelta(days=1), last, last + timedelta(days=1)):
        for user in (a, b):
            check_at(db, pair, user, local_clock(day, 13))
    path = f"/partnerships/{pair}/season"
    assert signed_in(app, stranger).get(path).status_code == 404
    rendered = signed_in(app, a).get(path).text
    assert "<dt>Final streak</dt><dd>2 " in rendered
    assert "<dt>Best streak</dt><dd>2 " in rendered
    assert "<dt>Check-ins</dt><dd>4</dd>" in rendered


def test_link_is_one_time_expires_and_rejects_forged_webhooks(env, monkeypatch):
    db, app = env
    user = add_user(db, "linker", acknowledge=False)
    web, bot = signed_in(app, user), app.test_client()
    replies = []
    monkeypatch.setattr("app.telegram.send_chat", lambda chat, text: replies.append(text) or "sent")
    route = "/settings/telegram/link"
    assert web.post(route, data={}).status_code == 400
    assert web.post(route, data=FORM).status_code == 400
    page = web.post(route, data={**FORM, "acknowledge_notice": "yes"})
    raw = re.search(r"start=([A-Za-z0-9_-]{43})", page.text)[1]
    assert message(bot, 12345, "/start " + raw, {"X-Telegram-Bot-Api-Secret-Token": "other"}).status_code == 403
    assert db.execute("SELECT 1 FROM telegram_links").fetchone() is None
    assert message(bot, 12345, "/start " + raw).status_code == 200
    assert "linked" in replies[-1]
    assert message(bot, 99887, "/start " + raw).status_code == 200
    assert "unavailable" in replies[-1]
    page = web.post(route, data=FORM)
    next_token = re.search(r"start=([A-Za-z0-9_-]{43})", page.text)[1]
    db.execute("UPDATE telegram_link_tokens SET expires_at = now() - interval '1 second'")
    message(bot, 99887, "/start " + next_token)
    assert "unavailable" in replies[-1]
    saved = db.execute("SELECT user_id, chat_id, active FROM telegram_links").fetchall()
    assert saved == [{"user_id": user, "chat_id": 12345, "active": True}]


def test_bot_check_in_matches_web_gate_and_revocation(env, monkeypatch):
    db, app = env
    today = db.execute("SELECT app_local_date(now()) AS date").fetchone()["date"]
    a, b, stranger = [add_user(db, name) for name in ("alpha", "beta", "stranger")]
    pair = make_pair(db, a, b, local_clock(today - timedelta(days=1), 7))["id"]
    link(db, a, 12345)
    link(db, stranger, 99887)
    replies = []
    monkeypatch.setattr("app.telegram.answer_callback", lambda callback_id, text: replies.append(text))
    monkeypatch.setattr("app.telegram.send_chat", lambda chat, text: replies.append(text) or "sent")
    bot = app.test_client()
    assert callback(bot, 99887, pair, today).status_code == 200
    assert "unavailable" in replies[-1]
    callback(bot, 12345, pair, today - timedelta(days=1))
    assert "earlier day" in replies[-1]
    callback(bot, 12345, pair, today)
    assert "Checked in" in replies[-1]
    callback(bot, 12345, pair, today)
    assert "already" in replies[-1]
    assert signed_in(app, a).post(f"/partnerships/{pair}/check-in", data=FORM).status_code == 302
    message(bot, 12345, "/status")
    assert "Daily reading" in replies[-1] and "You: checked in" in replies[-1]
    message(bot, 12345, "/stop")
    callback(bot, 12345, pair, today)
    assert "no longer linked" in replies[-1]
    assert db.execute("SELECT count(*) AS total FROM check_ins").fetchone()["total"] == 1
    assert db.execute("SELECT count(*) AS total FROM events WHERE event_type='check_in'").fetchone()["total"] == 1


def enroll_nudges(db, typical_hour=19):
    a, b = add_user(db, "alpha"), add_user(db, "beta")
    season(db, DAY - timedelta(days=12))
    pair = make_pair(db, a, b, local_clock(DAY - timedelta(days=8), 8))["id"]
    link(db, a, 12345)
    link(db, b, 54321)
    for user, count in ((a, 5), (b, 4)):
        db.execute("INSERT INTO match_preferences (user_id, category, check_in_window) "
                   "VALUES (%s, 'study', 'morning')", (user,))
        for offset in range(1, count + 1):
            check_at(db, pair, user, local_clock(DAY - timedelta(days=offset), typical_hour))
    return pair, a, b


def freeze_tick(monkeypatch, moment):
    read_clock = reminders.read_clock
    monkeypatch.setattr(reminders, "read_clock", lambda db, as_of=None: read_clock(db, as_of or moment))


def test_concurrent_ticks_are_idempotent_and_control_never_sends(env, monkeypatch):
    db, app = env
    pair, a, _ = enroll_nudges(db)
    freeze_tick(monkeypatch, local_clock(DAY, 21, 15))
    monkeypatch.setattr(reminders.secrets, "randbelow", lambda _: 7)
    sent = []
    monkeypatch.setattr(reminders, "send_chat", lambda *args: sent.append(args) or "sent")
    assert app.test_client().post("/internal/tick", headers={"Authorization": "Bearer invalid"}).status_code == 403

    def request_tick(_):
        return app.test_client().post("/internal/tick", headers=TICK_HEADER)

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(request_tick, range(2)))
    assert [response.status_code for response in replies] == [200, 200]
    assert sum(response.json["nudge_events"] for response in replies) == 1
    rows = db.execute("SELECT partnership_id, target_user, arm, draw, delivered FROM nudge_events").fetchall()
    assert rows == [{"partnership_id": pair, "target_user": a, "arm": "control", "draw": 7, "delivered": False}]
    assert db.execute("SELECT 1 FROM notification_deliveries WHERE kind = 'nudge'").fetchone() is None
    assert sent == []


def test_experiment_uses_last_ten_and_caps_person_across_pairs(env, monkeypatch):
    db, app = env
    pair, a, _ = enroll_nudges(db)
    another = add_user(db, "another")
    link(db, another, 88888)
    db.execute("INSERT INTO match_preferences (user_id, category, check_in_window) "
               "VALUES (%s, 'study', 'morning')", (another,))
    make_pair(db, a, another, local_clock(DAY - timedelta(days=10), 8))
    for day in range(6, 13):
        check_at(db, pair, a, local_clock(DAY - timedelta(days=day), 23))
    # Ten most recent have five at 19:00 and five at 23:00, making the median
    # 21:00 and the threshold 23:00 in quiet hours. Replace one recent time.
    with app.app_context():
        quiet = reminders.run_tick(db, local_clock(DAY, 22, 29))
        assert quiet["nudge_events"] == 0
        db.execute("UPDATE check_ins SET checked_in_at = checked_in_at - interval '4 hours' "
                   "WHERE user_id = %s AND local_date = %s", (a, DAY - timedelta(days=6)))
        monkeypatch.setattr(reminders.secrets, "randbelow", lambda _: 7)
        assert reminders.run_tick(db, local_clock(DAY, 22, 29))["nudge_events"] == 1
        assert reminders.run_tick(db, local_clock(DAY, 22, 29))["nudge_events"] == 0
    assert db.execute("SELECT count(*) AS n FROM nudge_events WHERE target_user = %s", (a,)).fetchone()["n"] == 1


def test_quiet_boundary_and_response_across_midnight(env, monkeypatch):
    db, app = env
    pair, a, _ = enroll_nudges(db, typical_hour=20)
    monkeypatch.setattr(reminders.secrets, "randbelow", lambda _: 8200)
    sent = []
    monkeypatch.setattr(reminders, "send_chat", lambda *args: sent.append(args) or "sent")
    with app.app_context():
        assert reminders.run_tick(db, local_clock(DAY, 22, 29))["sent"] == 1
        # At 22:30 an IST daily window is closed, even after a scheduler delay.
        assert reminders.run_tick(db, local_clock(DAY + timedelta(days=1), 22, 30))["nudge_events"] == 0
    assert len(sent) == 1
    check_at(db, pair, a, local_clock(DAY + timedelta(days=1), 0, 15))
    outcome = db.execute("SELECT local_date, delivered, responded_2h, tone FROM nudge_experiment_outcomes").fetchone()
    assert outcome == {"local_date": DAY, "delivered": True, "responded_2h": True, "tone": "neutral"}


def test_reminder_formats_buttons_and_403_deactivates_link(env, monkeypatch):
    db, app = env
    user, b = add_user(db, "alpha"), add_user(db, "beta")
    pair = make_pair(db, user, b, local_clock(DAY - timedelta(days=8), 8))["id"]
    link(db, user, 12345)
    calls = []

    def reject(url, **opts):
        calls.append(opts["json"])
        return httpx.Response(403)

    monkeypatch.setattr("app.telegram_api.httpx.post", reject)
    with app.app_context():
        assert reminders.run_tick(db, local_clock(DAY, 18, 0))["blocked"] == 1
        reminders.run_tick(db, local_clock(DAY + timedelta(days=1), 18, 0))
    assert len(calls) == 1
    assert calls[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"checkin:{pair}:{DAY}"
    assert db.execute("SELECT active FROM telegram_links").fetchone()["active"] is False
    assert db.execute("SELECT status FROM notification_deliveries").fetchone()["status"] == "blocked"


def test_revoked_link_drops_an_already_planned_reminder(env, monkeypatch):
    db, app = env
    user, b = add_user(db, "alpha"), add_user(db, "beta")
    make_pair(db, user, b, local_clock(DAY - timedelta(days=8), 8))
    link(db, user, 12345)
    sends = []
    monkeypatch.setattr(reminders, "send_chat", lambda *args: sends.append(args) or "sent")
    with app.app_context():
        moment = local_clock(DAY, 18)
        reminders.plan_reminders(db, reminders.read_clock(db, moment))
        job = reminders.claim_one(db, moment)
        assert signed_in(app, user).post("/settings/telegram/unlink", data=FORM).status_code == 302
        assert reminders.dispatch(db, job, moment) == "dropped"
    assert sends == []
    assert db.execute("SELECT detail FROM notification_deliveries").fetchone()["detail"] == "link_inactive"


def test_signup_requires_acknowledgement_and_records_time(env):
    db, app = env
    client = app.test_client()
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/signup").text)[1]
    form = {"username": "newmember", "password": PASSWORD, "csrf_token": csrf}
    assert "acknowledge" in client.post("/signup", data=form).text
    assert db.execute("SELECT 1 FROM users").fetchone() is None
    assert client.post("/signup", data={**form, "acknowledge_notice": "yes"}).status_code == 302
    assert db.execute("SELECT data_notice_acknowledged_at FROM users").fetchone()["data_notice_acknowledged_at"]


def test_delete_removes_raw_rows_revokes_links_and_preserves_history(env):
    db, app = env
    a = add_user(db, "deleteme", password_hash=generate_password_hash(PASSWORD))
    b = add_user(db, "keeper", password_hash=generate_password_hash(PASSWORD))
    pair = make_pair(db, a, b, local_clock(DAY, 10), stake="Bring tea")
    pair_id = pair["id"]
    match = make_pair(db, b, a, local_clock(DAY, 10), matched=True)["id"]
    for offset in range(1, 9):
        for user in (a, b):
            check_at(db, pair_id, user, local_clock(DAY + timedelta(days=offset), 12))
    db.execute(
        "INSERT INTO ledger (partnership_id, owed_by, owed_to, forfeit_text, broken_on, settled_at, settled_by) "
        "VALUES (%s, %s, %s, 'Bring tea', %s, now(), %s)", (pair_id, b, a, DAY + timedelta(days=9), a),
    )
    with db.transaction():
        ensure_recaps(db, pair_id, local_clock(DAY + timedelta(days=9), 15))
    recap = db.execute("UPDATE recap_cards SET creator_consent_at=now(), partner_consent_at=now() "
                       "WHERE kind='milestone' RETURNING token").fetchone()["token"]
    link(db, a, 12345)
    client, other_device = signed_in(app, a), signed_in(app, a)
    route = "/settings/account/delete"
    assert client.post(route, data=FORM).status_code == 400
    assert client.post(route, data={**FORM, "confirm_delete": "yes", "password": "wrong"}).status_code == 302
    assert db.execute("SELECT 1 FROM users WHERE id = %s", (a,)).fetchone()
    assert client.post(route, data={**FORM, "confirm_delete": "yes", "password": PASSWORD}).status_code == 302
    assert db.execute("SELECT 1 FROM users WHERE id = %s", (a,)).fetchone() is None
    assert db.execute("SELECT 1 FROM telegram_links").fetchone() is None
    assert db.execute("SELECT 1 FROM active_match_members").fetchone() is None
    assert db.execute("SELECT count(*) AS n FROM check_ins").fetchone()["n"] == 8
    assert db.execute("SELECT best_streak FROM streak_stats WHERE partnership_id=%s",
                      (pair_id,)).fetchone()["best_streak"] == 8
    archived = db.execute("SELECT status, end_reason FROM partnerships WHERE id = %s", (match,)).fetchone()
    assert archived == {"status": "ended", "end_reason": "account_deleted"}
    history = signed_in(app, b).get(f"/partnerships/{pair_id}/ledger")
    assert all(label in history.text for label in ("Former member", "Settled"))
    assert "deleteme" not in history.text
    assert app.test_client().get("/recap/" + recap).status_code == 404
    assert app.test_client().get("/invite/" + pair["invite_token"]).status_code == 404
    assert other_device.get("/dashboard").headers["Location"] == "/login"
    assert signed_in(app, b).post(route, data={**FORM, "confirm_delete": "yes", "password": PASSWORD}).status_code == 302
    assert db.execute("SELECT 1 FROM partnerships").fetchone() is None


def test_export_and_report_exclude_identity_and_keep_null_and_control_outcomes(env, tmp_path):
    pytest.importorskip("pandas")
    from analysis.report import analyse, load_export, render_report
    from scripts.export_analysis import export, pseudonym

    db, app = env
    a = add_user(db, "private_name", password_hash="private-hash")
    b = add_user(db, "another_private_name")
    current = season(db, DAY - timedelta(days=1))
    pair = make_pair(db, a, b, local_clock(DAY, 8))["id"]
    link(db, a, 123456789012345)
    db.execute("UPDATE partnerships SET goal='Private goal text' WHERE id=%s", (pair,))
    db.execute("INSERT INTO events (user_id, partnership_id, event_type, payload) "
               "VALUES (%s, %s, 'invite_created', '{\"ref\":\"private-raw-payload\"}')", (a, pair))
    anchor = DAY + timedelta(days=3)
    for user, arm, draw, success in (
        (a, "control", 40, True), (b, "control", 90, False),
        (a, "neutral", 9000, True), (b, "neutral", 9200, False),
    ):
        at = local_clock(anchor + timedelta(days=int(arm != "control")), 21, 9)
        event = db.execute(
            "INSERT INTO nudge_events (partnership_id, target_user, eligible_at, ready_at, draw, arm, tone) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (pair, user, at, at, draw, arm, None if arm == "control" else arm),
        ).fetchone()["id"]
        if arm != "control":
            db.execute(
                "INSERT INTO notification_deliveries (user_id, kind, nudge_event_id, linked_at, due_at, "
                "expires_at, status, finished_at) VALUES (%s, 'nudge', %s, %s, %s, %s, 'blocked', %s)",
                (user, event, at, at, at + timedelta(minutes=30), at),
            )
        if success:
            check_at(db, pair, user, at + timedelta(minutes=119))

    settings = {**os.environ, "DATABASE_URL": app.config["DATABASE_URL"],
                "ANALYSIS_ADMIN_TOKEN": "test-admin", "ANALYSIS_SALT": "a" * 32}
    cmd = [sys.executable, "-m", "scripts.export_analysis", "--source", "demo",
           "--token-stdin", "--output", str(tmp_path / "cli")]
    rejected = subprocess.run(cmd, env=settings, input="wrong\n", capture_output=True, text=True, check=False)
    assert rejected.returncode != 0 and not (tmp_path / "cli").exists()

    salt = b"test-only-salt" * 4
    where = tmp_path / "published"
    export(db, where, salt, source="demo")
    assert current == 1
    ids = pseudonym(a, "user", salt), pseudonym(pair, "pair", salt)
    assert ids[0] != ids[1]
    output = "".join(path.read_text(encoding="utf-8") for path in where.iterdir())
    for secret_value in ("private_name", "private-hash", "Private goal text", "private-raw-payload",
                         "123456789012345", "15:39:00"):
        assert secret_value not in output
    assert all(identifier in output for identifier in ids)
    manifest, frames = load_export(where)
    result = analyse(manifest, frames, season_id=pseudonym(current, "season", salt))
    assert result["quality"]["Issues"].sum() == 0
    assert result["difference"] == 0
    assert result["difference_ci"] is not None
    rendered = render_report(result)
    assert "Demo data" in rendered and "includes zero" in rendered
    assert "No production CSV export" in render_report()
    db.execute("SET pairstreak.season_id = '1'")
    analytics = Path(__file__).resolve().parents[1] / "sql" / "analytics" / "06_v3_nudge_experiment.sql"
    control = db.execute(analytics.read_text(encoding="utf-8")).fetchone()
    assert (control["arm"], control["assignments"], control["checkins_within_2h"]) == ("control", 2, 1)
