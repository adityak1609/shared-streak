"""Goals, invitations, check-ins, and dashboard nudges."""

import secrets
import re
from datetime import timedelta

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from .auth import login_required
from .db import get_db
from .events import record_event
from .saves import yesterday_save_state
from .nudges import TONES
from .seasons import current_season


bp = Blueprint("partnerships", __name__)
SOURCE_TAG = re.compile(r"^[a-z0-9_-]{1,64}$")


@bp.route("/goals/new", methods=["GET", "POST"])
@login_required
def new_goal():
    if request.method == "POST":
        goal = request.form.get("goal", "").strip()
        forfeit_text = request.form.get("forfeit_text", "").strip() or None
        ref = request.form.get("ref", "").strip() or None
        if not 1 <= len(goal) <= 160:
            flash("Write a goal between 1 and 160 characters.", "error")
        elif forfeit_text and len(forfeit_text) > 80:
            flash("Keep the forfeit to 80 characters or fewer.", "error")
        elif ref and (not SOURCE_TAG.fullmatch(ref) or ref.startswith("recap_")):
            flash("This source link is invalid. Please open the new-goal page again.", "error")
        else:
            token = secrets.token_urlsafe(32)
            db = get_db()
            with db.transaction():
                partnership = db.execute(
                    "INSERT INTO partnerships (goal, creator_id, invite_token, ref, forfeit_text) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (goal, session["user_id"], token, ref, forfeit_text),
                ).fetchone()
                record_event(
                    db, "invite_created", user_id=session["user_id"],
                    partnership_id=partnership["id"], payload={"ref": ref},
                )
            return redirect(url_for("partnerships.invite", token=token))
    return render_template("new_goal.html")


@bp.get("/invite/<token>")
def invite(token):
    db = get_db()
    partnership = db.execute(
        "SELECT p.id, p.goal, p.status, p.creator_id, p.partner_id, p.ref, "
        "p.forfeit_text, NOT EXISTS (SELECT 1 FROM check_ins c "
        "WHERE c.partnership_id = p.id) AS no_check_ins, "
        "u.username AS creator_name FROM partnerships p "
        "JOIN users u ON u.id = p.creator_id "
        "WHERE p.invite_token = %s AND p.source = 'invite' AND p.archived_at IS NULL",
        (token,),
    ).fetchone()
    if not partnership:
        abort(404)
    if request.method == "HEAD":
        return render_template("invite.html", partnership=partnership, token=token)
    requested_ref = request.args.get("ref", "").strip().lower()
    previous_source = session.get("invite_source")
    if SOURCE_TAG.fullmatch(requested_ref) and not requested_ref.startswith("recap_"):
        source_ref = requested_ref
    elif (isinstance(previous_source, dict) and previous_source.get("token") == token):
        source_ref = previous_source.get("ref")
    else:
        source_ref = partnership["ref"]
    session["invite_source"] = {"token": token, "ref": source_ref}
    if partnership["status"] == "pending" and session.get("user_id") != partnership["creator_id"]:
        record_event(
            db, "invite_opened", user_id=session.get("user_id"),
            partnership_id=partnership["id"], payload={"ref": source_ref},
        )
    return render_template("invite.html", partnership=partnership, token=token)


@bp.post("/invite/<token>/accept")
@login_required
def accept_invite(token):
    db = get_db()
    with db.transaction():
        partnership = db.execute(
            "SELECT id, creator_id, partner_id, status, ref, forfeit_text FROM partnerships "
            "WHERE invite_token = %s AND source = 'invite' AND archived_at IS NULL FOR UPDATE",
            (token,),
        ).fetchone()
        if not partnership:
            abort(404)
        if partnership["creator_id"] == session["user_id"]:
            abort(403, description="You cannot accept your own invite")
        if partnership["status"] != "pending":
            if partnership["partner_id"] == session["user_id"]:
                return redirect(url_for("dashboard"))
            abort(409, description="This invite has already been accepted")
        if partnership["forfeit_text"] and (
            request.form.get("agree_forfeit") != "yes"
            or request.form.get("agreed_forfeit_text") != partnership["forfeit_text"]
        ):
            flash("Review and agree to the current forfeit before joining.", "error")
            return redirect(url_for("partnerships.invite", token=token))
        db.execute(
            "UPDATE partnerships SET partner_id = %s, status = 'active', "
            "activated_at = clock_timestamp() WHERE id = %s",
            (session["user_id"], partnership["id"]),
        )
        source = session.get("invite_source")
        source_ref = (
            source.get("ref") if isinstance(source, dict) and source.get("token") == token
            else partnership["ref"]
        )
        record_event(
            db, "invite_accepted", user_id=session["user_id"],
            partnership_id=partnership["id"],
            payload={"ref": source_ref},
        )
    flash("You joined the goal. Your shared streak starts when both check in.", "success")
    return redirect(url_for("dashboard"))


def member_partnership_for_update(db, partnership_id, user_id):
    partnership = lock_partnership(db, partnership_id, user_id)
    if not partnership or partnership["status"] not in ("pending", "active"):
        abort(404)
    return partnership


def lock_partnership(db, partnership_id, user_id):
    partnership = db.execute(
        "SELECT id, creator_id, partner_id, status, activated_at, forfeit_text, season_id "
        "FROM partnerships "
        "WHERE id = %s AND %s IN (creator_id, partner_id) FOR UPDATE",
        (partnership_id, user_id),
    ).fetchone()
    return partnership


def perform_check_in(db, partnership_id, user_id, *, expected_day=None, active_only=False):
    """Save today's check-in inside the caller's transaction."""
    from .stakes import reconcile_breaks

    partnership = lock_partnership(db, partnership_id, user_id)
    allowed = ("active",) if active_only else ("pending", "active")
    if not partnership or partnership["status"] not in allowed:
        return "unavailable"
    clock = db.execute(
        "SELECT at, app_local_date(at) AS day FROM (SELECT clock_timestamp() AS at) clock"
    ).fetchone()
    if expected_day is not None and expected_day != clock["day"]:
        return "expired"
    reconcile_breaks(db, partnership, clock["at"])
    saved = db.execute(
        "INSERT INTO check_ins (partnership_id, user_id, checked_in_at) "
        "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING local_date",
        (partnership_id, user_id, clock["at"]),
    ).fetchone()
    if not saved:
        return "duplicate"
    record_event(db, "check_in", user_id=user_id, partnership_id=partnership_id,
                 payload={"local_date": saved["local_date"].isoformat()})
    return "saved"


@bp.post("/partnerships/<int:partnership_id>/restart", endpoint="restart")
@bp.post("/partnerships/<int:partnership_id>/check-in")
@login_required
def check_in(partnership_id):
    db = get_db()
    with db.transaction():
        result = perform_check_in(db, partnership_id, session["user_id"])
    if result == "unavailable":
        abort(404)
    flash("Today's check-in is saved." if result == "saved" else "You already checked in today.", "success")
    return redirect(url_for("dashboard"))


@bp.post("/partnerships/<int:partnership_id>/nudge")
@login_required
def nudge(partnership_id):
    db = get_db()
    with db.transaction():
        partnership = member_partnership_for_update(db, partnership_id, session["user_id"])
        if partnership["status"] != "active":
            abort(404)
        partner_id = (
            partnership["partner_id"]
            if partnership["creator_id"] == session["user_id"]
            else partnership["creator_id"]
        )
        action_time = db.execute("SELECT clock_timestamp() AS at").fetchone()["at"]
        season = db.execute(
            "SELECT 1 FROM seasons WHERE id = %s AND app_local_date(%s::timestamptz) "
            "BETWEEN starts_on AND ends_on", (partnership["season_id"], action_time),
        ).fetchone() if partnership["season_id"] else None
        if season:
            abort(409, description="Season nudges are scheduled automatically.")
        checked = db.execute(
            "SELECT 1 FROM check_ins WHERE partnership_id = %s "
            "AND user_id = %s AND local_date = app_local_date(%s::timestamptz)",
            (partnership_id, partner_id, action_time),
        ).fetchone()
        if checked:
            flash("Your partner has already checked in today.", "success")
            return redirect(url_for("dashboard"))
        tone = secrets.choice(tuple(TONES))
        saved = db.execute(
            "INSERT INTO nudges (partnership_id, from_user, to_user, sent_at, tone) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
            (partnership_id, session["user_id"], partner_id, action_time, tone),
        ).fetchone()
        if saved:
            record_event(
                db, "nudge_sent", user_id=session["user_id"],
                partnership_id=partnership_id, payload={"tone": tone, "nudge_id": saved["id"]},
            )
    flash("Nudge sent." if saved else "You already nudged today.", "success")
    return redirect(url_for("dashboard"))


def dashboard_data(user_id):
    from .stakes import reconcile_breaks

    db = get_db()
    with db.transaction():
        partnerships = db.execute(
            "SELECT id, creator_id, partner_id, status, activated_at, forfeit_text "
            "FROM partnerships WHERE status = 'active' "
            "AND %s IN (creator_id, partner_id) ORDER BY id FOR UPDATE",
            (user_id,),
        ).fetchall()
        # streak_stats uses now(), so use the transaction's date consistently.
        action_time = db.execute("SELECT now() AS at").fetchone()["at"]
        for partnership in partnerships:
            reconcile_breaks(db, partnership, action_time)
        return _dashboard_data(db, user_id, action_time)


def _dashboard_data(db, user_id, action_time):
    today = db.execute(
        "SELECT app_local_date(%s::timestamptz) AS day", (action_time,)
    ).fetchone()["day"]
    partnerships = db.execute(
        """
        SELECT p.id, p.goal, p.status, p.invite_token, p.creator_id,
               p.partner_id, app_local_date(p.activated_at) AS activated_on, p.forfeit_text,
               p.source, p.archived_at, p.season_id, season.ends_on AS season_ends_on,
               %(day)s BETWEEN season.starts_on AND season.ends_on AS experiment_in_progress,
               p.activated_at + interval '48 hours' > now() AS can_leave_match,
               s.current_streak, s.best_streak,
               CASE WHEN p.creator_id = %(user)s THEN coalesce(partner.username, 'Former member')
                    ELSE coalesce(creator.username, 'Former member') END AS partner_name,
               EXISTS (
                   SELECT 1 FROM check_ins c WHERE c.partnership_id = p.id
                     AND c.user_id = %(user)s AND c.local_date = %(day)s
               ) AS my_checked,
               EXISTS (
                   SELECT 1 FROM check_ins c WHERE c.partnership_id = p.id
                     AND c.user_id = CASE WHEN p.creator_id = %(user)s
                                          THEN p.partner_id ELSE p.creator_id END
                     AND c.local_date = %(day)s
               ) AS partner_checked,
               EXISTS (
                   SELECT 1 FROM nudges n WHERE n.partnership_id = p.id
                     AND n.from_user = %(user)s
                     AND n.sent_local_date = %(day)s
               ) AS nudge_sent
        FROM partnerships p
        LEFT JOIN users creator ON creator.id = p.creator_id
        LEFT JOIN users partner ON partner.id = p.partner_id
        LEFT JOIN seasons season ON season.id = p.season_id
        JOIN streak_stats s ON s.partnership_id = p.id
        WHERE p.creator_id = %(user)s OR p.partner_id = %(user)s
        ORDER BY p.created_at DESC
        """,
        {"user": user_id, "day": today},
    ).fetchall()
    nudges = db.execute(
        "SELECT n.partnership_id, u.username AS sender_name, n.tone "
        "FROM nudges n JOIN users u ON u.id = n.from_user "
        "WHERE n.to_user = %s AND n.sent_local_date = %s",
        (user_id, today),
    ).fetchall()
    nudge_by_partnership = {row["partnership_id"]: row for row in nudges}

    yesterday = today - timedelta(days=1)
    for partnership in partnerships:
        received = nudge_by_partnership.get(partnership["id"])
        partnership["nudge_from"] = received["sender_name"] if received else None
        partnership["nudge_message"] = TONES.get(received["tone"]) if received else None
        partnership["debts"] = db.execute(
            "SELECT coalesce(debtor.username, 'Former member') AS debtor, "
            "coalesce(creditor.username, 'Former member') AS creditor, "
            "l.forfeit_text, count(*) AS total "
            "FROM ledger l LEFT JOIN users debtor ON debtor.id = l.owed_by "
            "LEFT JOIN users creditor ON creditor.id = l.owed_to "
            "WHERE l.partnership_id = %s AND l.settled_at IS NULL "
            "GROUP BY debtor.username, creditor.username, l.forfeit_text "
            "ORDER BY debtor.username, creditor.username",
            (partnership["id"],),
        ).fetchall()
        partnership["can_save_yesterday"] = False
        partnership["save_note"] = ""
        provisional = False
        if partnership["status"] == "active" and yesterday >= partnership["activated_on"]:
            save = yesterday_save_state(db, partnership["id"], yesterday)
            partnership["saves_remaining"] = save["remaining"]
            if save["saved"]:
                partnership["save_note"] = "A save covered yesterday. It now counts toward your streak."
            elif not save["complete"] and save["eligible_user"] is not None:
                if save["remaining"]:
                    provisional = True
                    partnership["can_save_yesterday"] = save["eligible_user"] == user_id
                    partnership["save_note"] = (
                        "Missed yesterday. You can still cover it with a save today."
                        if partnership["can_save_yesterday"] else
                        "Missed yesterday. Your partner can still cover it with a save today."
                    )
                else:
                    partnership["save_note"] = "Missed yesterday. Both saves for that month have been used."
            elif not save["complete"] and save["prior_complete"]:
                partnership["save_note"] = (
                    "Missed yesterday. Neither partner checked in, so it can't be saved."
                )
        partnership["broken"] = (
            partnership["status"] == "active"
            and partnership["best_streak"] > 0
            and partnership["current_streak"] == 0
            and not provisional
        )
        if partnership["status"] == "pending":
            partnership["state"] = "pending"
            partnership["state_label"] = "Waiting for a friend"
            partnership["state_hint"] = "Invite one friend to turn this into a shared streak."
        elif partnership["status"] == "ended":
            partnership["state"] = "ended"
            partnership["state_label"] = "Ended"
            partnership["state_hint"] = "This goal has ended. Your history is still here."
        elif provisional:
            partnership["state"] = "provisional"
            partnership["state_label"] = "Yesterday is still open"
            partnership["state_hint"] = "Today's check-ins are separate."
        elif partnership["broken"]:
            partnership["state"] = "broken"
            partnership["state_label"] = "Streak broke"
            partnership["state_hint"] = (
                "Your check-in is saved. Your partner can complete a fresh day today."
                if partnership["my_checked"] else
                "A full day was missed. Check in today to start a new run together."
            )
        elif partnership["my_checked"] and partnership["partner_checked"]:
            partnership["state"] = "complete"
            partnership["state_label"] = "Day complete"
            partnership["state_hint"] = "You both showed up today. Keep it going tomorrow."
        elif partnership["my_checked"]:
            partnership["state"] = "waiting"
            partnership["state_label"] = "Waiting for your partner"
            partnership["state_hint"] = "Your check-in is saved. Your partner can finish today's shared day."
        elif partnership["partner_checked"]:
            partnership["state"] = "your-turn"
            partnership["state_label"] = "Your turn"
            partnership["state_hint"] = "Your partner checked in. One tap from you completes today."
        else:
            partnership["state"] = "ready"
            partnership["state_label"] = "Both to check in"
            partnership["state_hint"] = "Your shared day starts when you both check in."

    partnerships.sort(key=lambda p: (
        p["status"] == "ended", not p["can_save_yesterday"], p["my_checked"], p["status"] == "pending", -p["id"]
    ))
    open_goals = [p for p in partnerships if p["status"] in ("pending", "active")]
    week_start = today - timedelta(days=6)
    activity_days = {
        row["local_date"] for row in db.execute(
            "SELECT DISTINCT local_date FROM check_ins "
            "WHERE user_id = %s AND local_date BETWEEN %s AND %s",
            (user_id, week_start, today),
        )
    }
    week = [week_start + timedelta(days=offset) for offset in range(7)]
    return {
        "activity_week": [(day, day in activity_days) for day in week],
        "partnerships": partnerships,
        "today": today,
        "season": current_season(db, today),
        "yesterday": yesterday,
        "goal_count": len(open_goals),
        "checked_count": sum(p["my_checked"] for p in open_goals),
        "shared_count": sum(
            p["status"] == "active" and p["my_checked"] and p["partner_checked"]
            for p in open_goals
        ),
    }
