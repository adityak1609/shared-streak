"""Opt-in account linking and private Telegram commands."""

import hashlib
import re
import secrets
from datetime import date

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from psycopg.errors import UniqueViolation

from .auth import login_required
from .db import get_db
from .internal import require_secret
from .telegram_api import answer_callback, bot_configured, send_chat


bp = Blueprint("telegram", __name__)
LINK_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
CHECK_IN_BUTTON = re.compile(r"checkin:([1-9][0-9]{0,18}):(\d{4}-\d{2}-\d{2})")


def settings_page(db, user_id, link_url=None):
    link = db.execute("SELECT active FROM telegram_links WHERE user_id = %s", (user_id,)).fetchone()
    account = db.execute(
        "SELECT data_notice_acknowledged_at FROM users WHERE id = %s", (user_id,),
    ).fetchone()
    return render_template("telegram_settings.html", configured=bot_configured(), link=link, link_url=link_url,
                           acknowledged=bool(account and account["data_notice_acknowledged_at"]))


@bp.get("/settings/telegram")
@login_required
def settings():
    return settings_page(get_db(), session["user_id"])


@bp.post("/settings/telegram/link")
@login_required
def issue_link():
    if not bot_configured():
        abort(404)
    db = get_db()
    raw = secrets.token_urlsafe(32)
    user_id = session["user_id"]
    with db.transaction():
        acknowledged = db.execute(
            "UPDATE users SET data_notice_acknowledged_at = coalesce(data_notice_acknowledged_at, clock_timestamp()) "
            "WHERE id = %s AND (data_notice_acknowledged_at IS NOT NULL OR %s) RETURNING id",
            (user_id, request.form.get("acknowledge_notice") == "yes"),
        ).fetchone()
        if not acknowledged:
            abort(400, description="Read and acknowledge the data notice before linking Telegram.")
        db.execute(
            "INSERT INTO telegram_link_tokens (user_id, digest, expires_at) "
            "VALUES (%s, %s, clock_timestamp() + interval '15 minutes') "
            "ON CONFLICT (user_id) DO UPDATE SET digest = excluded.digest, expires_at = excluded.expires_at",
            (user_id, hashlib.sha256(raw.encode()).digest()),
        )
    url = f"https://t.me/{current_app.config['TELEGRAM_BOT_USERNAME']}?start={raw}"
    return settings_page(db, user_id, url)


def unlink(db, user_id, chat_id=None):
    db.execute("DELETE FROM telegram_link_tokens WHERE user_id = %s", (user_id,))
    db.execute(
        "DELETE FROM telegram_links WHERE user_id = %s AND (%s::bigint IS NULL OR chat_id = %s)",
        (user_id, chat_id, chat_id),
    )


@bp.post("/settings/telegram/unlink")
@login_required
def unlink_web():
    db = get_db()
    with db.transaction():
        unlink(db, session["user_id"])
    flash("Telegram disconnected.", "success")
    return redirect(url_for("telegram.settings"))


def consume_link(db, raw, chat_id):
    if not LINK_TOKEN.fullmatch(raw):
        return False
    try:
        with db.transaction():
            row = db.execute(
                "DELETE FROM telegram_link_tokens WHERE digest = %s AND expires_at > clock_timestamp() "
                "RETURNING user_id", (hashlib.sha256(raw.encode()).digest(),),
            ).fetchone()
            if not row:
                return False
            db.execute(
                "INSERT INTO telegram_links (user_id, chat_id) VALUES (%s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET chat_id = excluded.chat_id, "
                "linked_at = clock_timestamp(), active = true",
                (row["user_id"], chat_id),
            )
    except UniqueViolation:
        return False
    return True


def active_goals(db, user_id, day):
    return db.execute(
        """
        SELECT p.id, p.goal,
               EXISTS (SELECT 1 FROM check_ins c WHERE c.partnership_id = p.id
                       AND c.local_date = %(day)s AND c.user_id = %(user)s) AS mine,
               EXISTS (SELECT 1 FROM check_ins c WHERE c.partnership_id = p.id
                       AND c.local_date = %(day)s AND c.user_id <> %(user)s) AS partner
        FROM partnerships p
        WHERE p.status = 'active' AND %(user)s IN (p.creator_id, p.partner_id)
        ORDER BY p.id
        """,
        {"user": user_id, "day": day},
    ).fetchall()


def chat_reply(db, chat_id, message):
    outcome = send_chat(chat_id, message)
    if outcome == "blocked":
        db.execute("UPDATE telegram_links SET active = false WHERE chat_id = %s", (chat_id,))
    if outcome != "sent":
        current_app.logger.info("Telegram command reply outcome: %s", outcome)


def private_chat_id(message, sender):
    chat = message.get("chat")
    if not isinstance(chat, dict) or chat.get("type") != "private" or not isinstance(sender, dict):
        return None
    chat_id = chat.get("id")
    if type(chat_id) is int and 0 < chat_id < 2**63 and chat_id == sender.get("id"):
        return chat_id
    return None


def handle_message(db, message):
    chat_id = private_chat_id(message, message.get("from"))
    text = message.get("text")
    if not chat_id or not isinstance(text, str):
        return
    command, _, argument = text.strip().partition(" ")
    command = command.split("@", 1)[0]
    if command == "/start" and argument:
        linked = consume_link(db, argument.strip(), chat_id)
        chat_reply(db, chat_id, "PairStreak linked. Use /status or /stop." if linked else
                   "This link is unavailable. Generate a fresh one in PairStreak settings.")
    elif command == "/stop":
        with db.transaction():
            link = db.execute("SELECT user_id FROM telegram_links WHERE chat_id = %s", (chat_id,)).fetchone()
            if link:
                unlink(db, link["user_id"], chat_id)
        chat_reply(db, chat_id, "PairStreak disconnected. You won't receive reminders or nudges.")
    elif command in {"/start", "/status"}:
        with db.transaction():
            reply_status(db, chat_id)


def reply_status(db, chat_id):
    link = db.execute(
        "SELECT user_id FROM telegram_links WHERE chat_id = %s AND active FOR UPDATE", (chat_id,),
    ).fetchone()
    if not link:
        chat_reply(db, chat_id, "Connect Telegram from your PairStreak settings first.")
        return
    today = db.execute("SELECT app_local_date(clock_timestamp()) AS day").fetchone()["day"]
    goals = active_goals(db, link["user_id"], today)
    lines = ["Today's check-ins (IST)"]
    for goal in goals[:16]:
        mine = "checked in" if goal["mine"] else "waiting"
        partner = "checked in" if goal["partner"] else "waiting"
        lines.append(f"{goal['goal']}\nYou: {mine} · Partner: {partner}")
    if not goals:
        lines.append("You have no active shared goals.")
    if len(goals) > 16:
        lines.append("See your web dashboard for the other goals.")
    chat_reply(db, chat_id, "\n\n".join(lines))


def handle_callback(db, callback):
    from .partnerships import perform_check_in

    message = callback.get("message")
    callback_id = callback.get("id")
    if not isinstance(message, dict) or not isinstance(callback_id, str) or len(callback_id) > 128:
        return
    chat_id = private_chat_id(message, callback.get("from"))
    data = callback.get("data")
    match = CHECK_IN_BUTTON.fullmatch(data) if isinstance(data, str) else None
    if not chat_id or not match or int(match[1]) >= 2**63:
        return
    try:
        day = date.fromisoformat(match[2])
    except ValueError:
        return
    with db.transaction():
        link = db.execute(
            "SELECT user_id FROM telegram_links WHERE chat_id = %s AND active FOR UPDATE",
            (chat_id,),
        ).fetchone()
        result = (perform_check_in(db, int(match[1]), link["user_id"], expected_day=day, active_only=True)
                  if link else "unlinked")
    messages = {
        "saved": "Checked in for today.",
        "duplicate": "You already checked in today.",
        "unlinked": "Telegram is no longer linked to PairStreak.",
        "expired": "That button was for an earlier day.",
        "unavailable": "This shared goal is unavailable.",
    }
    answer_callback(callback_id, messages[result])


@bp.post("/webhooks/telegram")
def webhook():
    require_secret(
        current_app.config["TELEGRAM_WEBHOOK_SECRET"],
        request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""),
    )
    if not bot_configured():
        abort(404)
    request.max_content_length = 65536
    update = request.get_json(silent=True)
    if not isinstance(update, dict):
        abort(400)
    if isinstance(update.get("message"), dict):
        handle_message(get_db(), update["message"])
    elif isinstance(update.get("callback_query"), dict):
        handle_callback(get_db(), update["callback_query"])
    return {"ok": True}
