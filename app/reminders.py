"""Plan and deliver bounded batches of IST reminders and experiment nudges."""

import secrets
from datetime import time, timedelta
from time import monotonic

from .nudges import TONES
from .telegram import active_goals
from .telegram_api import bot_configured, send_chat


ARMS = ("control", "hype", "guilt", "funny", "neutral")
QUIET_END = time(7, 0)
QUIET_START = time(22, 30)
DELIVERY_BUDGET_SECONDS = 14


def read_clock(db, as_of=None):
    return db.execute(
        """
        SELECT at, app_local_date(at) AS day,
               (at AT TIME ZONE app_timezone())::time AS local_time,
               (app_local_date(at) + %s::time) AT TIME ZONE app_timezone() AS open_at,
               (app_local_date(at) + %s::time) AT TIME ZONE app_timezone() AS close_at
        FROM (SELECT coalesce(%s::timestamptz, clock_timestamp()) AS at) clock
        """,
        (QUIET_END, QUIET_START, as_of),
    ).fetchone()


def plan_reminders(db, clock):
    return db.execute(
        """
        WITH reminders AS (
            SELECT l.user_id, l.linked_at,
                   (%(day)s::date + CASE m.check_in_window
                       WHEN 'morning' THEN time '07:00'
                       WHEN 'afternoon' THEN time '13:00'
                       WHEN 'night' THEN time '21:00'
                       ELSE time '18:00' END) AT TIME ZONE app_timezone() AS due_at
            FROM telegram_links l LEFT JOIN match_preferences m ON m.user_id = l.user_id
            WHERE l.active
              AND EXISTS (
                  SELECT 1 FROM partnerships p
                  WHERE p.status = 'active' AND l.user_id IN (p.creator_id, p.partner_id)
                    AND NOT EXISTS (SELECT 1 FROM check_ins c WHERE c.partnership_id = p.id
                      AND c.local_date = %(day)s AND c.user_id = l.user_id)
              )
        ), windows AS (
            SELECT *, least(due_at + interval '2 hours', %(close)s) AS expires
            FROM reminders WHERE due_at <= %(at)s
        )
        INSERT INTO notification_deliveries
            (user_id, kind, linked_at, due_at, expires_at, status, finished_at, detail)
        SELECT user_id, 'reminder', linked_at, due_at, expires,
               CASE WHEN %(at)s < expires THEN 'pending' ELSE 'dropped' END,
               CASE WHEN %(at)s >= expires THEN %(at)s END,
               CASE WHEN %(at)s >= expires THEN 'window_closed' END
        FROM windows
        ON CONFLICT DO NOTHING RETURNING status
        """,
        {"day": clock["day"], "at": clock["at"], "close": clock["close_at"]},
    ).fetchall()


def plan_nudges(db, clock):
    if not QUIET_END <= clock["local_time"] < QUIET_START:
        return 0
    candidates = db.execute(
        """
        WITH members AS (
            SELECT p.id, target.user_id, target.linked_at
            FROM partnerships p JOIN seasons s ON s.id = p.season_id
            CROSS JOIN LATERAL (VALUES (p.creator_id, p.partner_id), (p.partner_id, p.creator_id))
                AS seats(target_user, partner_user)
            JOIN telegram_links target ON target.user_id = seats.target_user AND target.active
            JOIN telegram_links partner ON partner.user_id = seats.partner_user AND partner.active
            JOIN users u ON u.id = target.user_id AND u.data_notice_acknowledged_at IS NOT NULL
            WHERE p.status = 'active'
              AND %(day)s BETWEEN s.starts_on AND s.ends_on
              AND app_local_date(p.activated_at) <= %(day)s::date - 3
              AND NOT EXISTS (
                  SELECT 1 FROM check_ins c WHERE c.partnership_id = p.id
                    AND c.user_id = target.user_id AND c.local_date = %(day)s
              )
              AND NOT EXISTS (
                  SELECT 1 FROM nudge_events n WHERE n.target_user = target.user_id AND n.local_date = %(day)s
              )
        ), typical AS (
            SELECT users.user_id, percentile_cont(0.5) WITHIN GROUP (ORDER BY recent.second_of_day) AS median
            FROM (SELECT DISTINCT user_id FROM members) users
            CROSS JOIN LATERAL (
                SELECT extract(epoch FROM (c.checked_in_at AT TIME ZONE app_timezone())::time) AS second_of_day
                FROM check_ins c WHERE c.user_id = users.user_id AND c.local_date < %(day)s
                ORDER BY c.checked_in_at DESC, c.partnership_id LIMIT 10
            ) recent
            GROUP BY users.user_id HAVING count(*) >= 5
        ), candidates AS (
            SELECT m.*, (%(day)s::date::timestamp + interval '2 hours'
                         + t.median * interval '1 second') AT TIME ZONE app_timezone() AS ready_at
            FROM members m JOIN typical t USING (user_id)
        )
        SELECT * FROM candidates
        WHERE ready_at >= %(open)s AND ready_at < %(close)s AND ready_at <= %(at)s
        ORDER BY ready_at, id, user_id
        """,
        {"day": clock["day"], "at": clock["at"], "open": clock["open_at"], "close": clock["close_at"]},
    ).fetchall()
    planned = set()
    for candidate in candidates:
        user_id = candidate["user_id"]
        if user_id in planned:
            continue
        pair = db.execute(
            "SELECT id FROM partnerships WHERE id = %s AND status = 'active' "
            "AND %s IN (creator_id, partner_id) FOR UPDATE SKIP LOCKED",
            (candidate["id"], user_id),
        ).fetchone()
        if not pair:
            continue
        draw = secrets.randbelow(10_000)
        arm = ARMS[draw // 2000]
        event = db.execute(
            """
            INSERT INTO nudge_events (partnership_id, target_user, eligible_at, ready_at, draw, arm, tone)
            SELECT %(pair)s, %(user)s, %(at)s, %(ready)s, %(draw)s, %(arm)s, %(tone)s
            WHERE NOT EXISTS (
                SELECT 1 FROM check_ins WHERE partnership_id = %(pair)s
                  AND user_id = %(user)s AND local_date = %(day)s
            )
            ON CONFLICT DO NOTHING RETURNING id
            """,
            {"pair": pair["id"], "user": user_id, "at": clock["at"], "ready": candidate["ready_at"],
             "draw": draw, "arm": arm, "tone": arm if arm != "control" else None, "day": clock["day"]},
        ).fetchone()
        if not event:
            continue
        planned.add(user_id)
        if arm != "control":
            db.execute(
                "INSERT INTO notification_deliveries "
                "(user_id, kind, nudge_event_id, linked_at, due_at, expires_at) "
                "VALUES (%s, 'nudge', %s, %s, %s, %s)",
                (user_id, event["id"], candidate["linked_at"], clock["at"],
                 min(clock["at"] + timedelta(minutes=30), clock["close_at"])),
            )
    return len(planned)


def claim_one(db, at):
    # Commit the claim before sending. A crashed worker's claim is never retried.
    with db.transaction():
        return db.execute(
            """
            WITH next AS (
                SELECT id FROM notification_deliveries
                WHERE status = 'pending' AND due_at <= %(at)s AND expires_at > %(at)s
                ORDER BY due_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE notification_deliveries d SET status = 'claimed', claimed_at = %(at)s
            FROM next WHERE d.id = next.id RETURNING d.*
            """,
            {"at": at},
        ).fetchone()


def reminder_message(goals, day):
    visible = goals[:16]
    lines = ["Time for your PairStreak check-in.", *[f"• {goal['goal']}" for goal in visible]]
    if len(goals) > len(visible):
        lines.append("Open your dashboard to see all goals.")
    buttons = [
        {"text": f"Check in · {goal['goal'][:35]}", "callback_data": f"checkin:{goal['id']}:{day}"}
        for goal in visible
    ]
    return "\n".join(lines), buttons


def dispatch(db, job, as_of):
    with db.transaction():
        link = db.execute(
            "SELECT chat_id FROM telegram_links WHERE user_id = %s AND active AND linked_at = %s FOR UPDATE",
            (job["user_id"], job["linked_at"]),
        ).fetchone()
        pair = None
        if job["kind"] == "nudge" and link:
            pair = db.execute(
                "SELECT p.id, p.goal, p.status, n.tone, n.checked_in_at "
                "FROM nudge_events n JOIN partnerships p ON p.id = n.partnership_id "
                "WHERE n.id = %s FOR UPDATE OF p", (job["nudge_event_id"],),
            ).fetchone()
        claimed = db.execute(
            "SELECT id FROM notification_deliveries WHERE id = %s AND status = 'claimed' FOR UPDATE",
            (job["id"],),
        ).fetchone()
        if not claimed:
            return "unknown"
        clock = read_clock(db, as_of)
        text, buttons, reason = delivery_content(db, job, link, pair, clock)
        outcome = "dropped" if reason else send_chat(link["chat_id"], text, buttons)
        if outcome == "unconfigured":
            outcome, reason = "dropped", "unconfigured"
        completed_at = read_clock(db, as_of)["at"]
        db.execute(
            "UPDATE notification_deliveries SET status = %s, finished_at = %s, detail = %s WHERE id = %s",
            (outcome, completed_at, reason, job["id"]),
        )
        if outcome == "blocked":
            db.execute("UPDATE telegram_links SET active = false WHERE user_id = %s", (job["user_id"],))
        if job["kind"] == "nudge" and outcome == "sent":
            db.execute(
                "UPDATE nudge_events SET sent_at = %s, delivered = true WHERE id = %s",
                (completed_at, job["nudge_event_id"]),
            )
        return outcome


def delivery_content(db, job, link, pair, clock):
    if not link:
        return None, None, "link_inactive"
    if (not QUIET_END <= clock["local_time"] < QUIET_START
            or clock["at"] >= job["expires_at"] or clock["day"] != job["local_date"]):
        return None, None, "window_closed"
    if job["kind"] == "nudge":
        if not pair or pair["status"] != "active":
            return None, None, "pair_ended"
        if pair["checked_in_at"]:
            return None, None, "already_checked_in"
        return f"{pair['goal']}\n\n{TONES[pair['tone']]}", None, None
    goals = [goal for goal in active_goals(db, job["user_id"], clock["day"]) if not goal["mine"]]
    if not goals:
        return None, None, "already_checked_in"
    text, buttons = reminder_message(goals, clock["day"])
    return text, buttons, None


def run_tick(db, as_of=None):
    result = {"reminders": 0, "nudge_events": 0, "sent": 0, "dropped": 0,
              "blocked": 0, "failed": 0, "unknown": 0}
    if not bot_configured():
        return result
    deadline = monotonic() + DELIVERY_BUDGET_SECONDS
    with db.transaction():
        clock = read_clock(db, as_of)
        if db.execute("SELECT pg_try_advisory_xact_lock(7290315) AS got").fetchone()["got"]:
            db.execute(
                "DELETE FROM telegram_link_tokens WHERE expires_at <= %s", (clock["at"],),
            )
            reminders = plan_reminders(db, clock)
            result["reminders"] = len(reminders)
            result["dropped"] += sum(row["status"] == "dropped" for row in reminders)
            result["nudge_events"] = plan_nudges(db, clock)
    clock = read_clock(db, as_of)
    result["dropped"] += db.execute(
        "UPDATE notification_deliveries SET status = 'dropped', detail = 'window_closed', finished_at = %s "
        "WHERE status = 'pending' AND expires_at <= %s", (clock["at"], clock["at"]),
    ).rowcount
    result["unknown"] += db.execute(
        "UPDATE notification_deliveries SET status = 'unknown', detail = 'claim_interrupted', finished_at = %s "
        "WHERE status = 'claimed' AND claimed_at < %s - interval '5 minutes'", (clock["at"], clock["at"]),
    ).rowcount
    while monotonic() < deadline:
        clock = read_clock(db, as_of)
        if not QUIET_END <= clock["local_time"] < QUIET_START:
            break
        if not (job := claim_one(db, clock["at"])):
            break
        result[dispatch(db, job, as_of)] += 1
    return result
