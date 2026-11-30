"""Goals, invitations, check-ins, and dashboard nudges."""

import secrets
from datetime import timedelta

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from .auth import login_required
from .db import get_db
from .events import record_event


bp = Blueprint("partnerships", __name__)


@bp.route("/goals/new", methods=["GET", "POST"])
@login_required
def new_goal():
    if request.method == "POST":
        goal = request.form.get("goal", "").strip()
        ref = request.form.get("ref", "").strip() or None
        if not 1 <= len(goal) <= 160:
            flash("Write a goal between 1 and 160 characters.", "error")
        elif ref and len(ref) > 64:
            flash("Keep the source tag under 65 characters.", "error")
        else:
            token = secrets.token_urlsafe(32)
            db = get_db()
            with db.transaction():
                partnership = db.execute(
                    "INSERT INTO partnerships (goal, creator_id, invite_token, ref) "
                    "VALUES (%s, %s, %s, %s) RETURNING id",
                    (goal, session["user_id"], token, ref),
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
        "SELECT p.id, p.goal, p.status, p.creator_id, p.partner_id, "
        "u.username AS creator_name FROM partnerships p "
        "JOIN users u ON u.id = p.creator_id WHERE p.invite_token = %s",
        (token,),
    ).fetchone()
    if not partnership:
        abort(404)
    record_event(
        db, "invite_opened", user_id=session.get("user_id"),
        partnership_id=partnership["id"],
    )
    return render_template("invite.html", partnership=partnership, token=token)


@bp.post("/invite/<token>/accept")
@login_required
def accept_invite(token):
    db = get_db()
    with db.transaction():
        partnership = db.execute(
            "SELECT id, creator_id, partner_id, status FROM partnerships "
            "WHERE invite_token = %s FOR UPDATE",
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
        db.execute(
            "UPDATE partnerships SET partner_id = %s, status = 'active', "
            "activated_at = now() WHERE id = %s",
            (session["user_id"], partnership["id"]),
        )
        record_event(
            db, "invite_accepted", user_id=session["user_id"],
            partnership_id=partnership["id"],
        )
    flash("You joined the goal. Your shared streak starts when both check in.", "success")
    return redirect(url_for("dashboard"))


def member_partnership_for_update(db, partnership_id, user_id):
    partnership = db.execute(
        "SELECT id, creator_id, partner_id, status FROM partnerships "
        "WHERE id = %s AND %s IN (creator_id, partner_id) FOR UPDATE",
        (partnership_id, user_id),
    ).fetchone()
    if not partnership or partnership["status"] not in ("pending", "active"):
        abort(404)
    return partnership


@bp.post("/partnerships/<int:partnership_id>/restart")
@bp.post("/partnerships/<int:partnership_id>/check-in")
@login_required
def check_in(partnership_id):
    db = get_db()
    with db.transaction():
        member_partnership_for_update(db, partnership_id, session["user_id"])
        saved = db.execute(
            "INSERT INTO check_ins (partnership_id, user_id) "
            "VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING local_date",
            (partnership_id, session["user_id"]),
        ).fetchone()
        if saved:
            record_event(
                db, "check_in", user_id=session["user_id"],
                partnership_id=partnership_id,
                payload={"local_date": saved["local_date"].isoformat()},
            )
    flash("Today's check-in is saved." if saved else "You already checked in today.", "success")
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
        checked = db.execute(
            "SELECT 1 FROM check_ins WHERE partnership_id = %s "
            "AND user_id = %s AND local_date = app_local_date(now())",
            (partnership_id, partner_id),
        ).fetchone()
        if checked:
            flash("Your partner has already checked in today.", "success")
            return redirect(url_for("dashboard"))
        saved = db.execute(
            "INSERT INTO nudges (partnership_id, from_user, to_user) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
            (partnership_id, session["user_id"], partner_id),
        ).fetchone()
        if saved:
            record_event(
                db, "nudge_sent", user_id=session["user_id"],
                partnership_id=partnership_id,
            )
    flash("Nudge sent." if saved else "You already nudged today.", "success")
    return redirect(url_for("dashboard"))


def dashboard_data(user_id):
    db = get_db()
    partnerships = db.execute(
        """
        SELECT p.id, p.goal, p.status, p.invite_token, p.creator_id,
               p.partner_id, s.current_streak, s.best_streak,
               CASE WHEN p.creator_id = %s THEN partner.username
                    ELSE creator.username END AS partner_name,
               EXISTS (
                   SELECT 1 FROM check_ins c WHERE c.partnership_id = p.id
                     AND c.user_id = %s AND c.local_date = app_local_date(now())
               ) AS my_checked,
               EXISTS (
                   SELECT 1 FROM check_ins c WHERE c.partnership_id = p.id
                     AND c.user_id = CASE WHEN p.creator_id = %s
                                          THEN p.partner_id ELSE p.creator_id END
                     AND c.local_date = app_local_date(now())
               ) AS partner_checked,
               EXISTS (
                   SELECT 1 FROM nudges n WHERE n.partnership_id = p.id
                     AND n.from_user = %s
                     AND n.sent_local_date = app_local_date(now())
               ) AS nudge_sent
        FROM partnerships p
        JOIN users creator ON creator.id = p.creator_id
        LEFT JOIN users partner ON partner.id = p.partner_id
        JOIN streak_stats s ON s.partnership_id = p.id
        WHERE p.creator_id = %s OR p.partner_id = %s
        ORDER BY p.created_at DESC
        """,
        (user_id, user_id, user_id, user_id, user_id, user_id),
    ).fetchall()
    nudges = db.execute(
        "SELECT n.partnership_id, u.username AS sender_name "
        "FROM nudges n JOIN users u ON u.id = n.from_user "
        "WHERE n.to_user = %s AND n.sent_local_date = app_local_date(now())",
        (user_id,),
    ).fetchall()
    nudge_by_partnership = {row["partnership_id"]: row["sender_name"] for row in nudges}

    for partnership in partnerships:
        partnership["nudge_from"] = nudge_by_partnership.get(partnership["id"])
        partnership["broken"] = (
            partnership["status"] == "active"
            and partnership["best_streak"] > 0
            and partnership["current_streak"] == 0
        )
        if partnership["broken"]:
            last_day = db.execute(
                "SELECT max(local_date) AS day FROM complete_days "
                "WHERE partnership_id = %s",
                (partnership["id"],),
            ).fetchone()["day"]
            missed_date = (last_day + timedelta(days=1)).isoformat()
            db.execute(
                "INSERT INTO events (event_type, partnership_id, payload) "
                "VALUES ('streak_broken', %s, jsonb_build_object('missed_date', %s::text)) "
                "ON CONFLICT DO NOTHING",
                (partnership["id"], missed_date),
            )
    return partnerships
