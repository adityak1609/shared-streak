"""Opt-in matching and its randomized comparison."""

import secrets
from uuid import uuid4

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from .auth import login_required
from .db import get_db
from .events import record_event


bp = Blueprint("matching", __name__)
CATEGORIES = {
    "placement": "Placement prep",
    "fitness": "Fitness",
    "study": "Study",
    "other": "Other",
}
WINDOWS = {
    "morning": "Morning",
    "afternoon": "Afternoon",
    "evening": "Evening",
    "night": "Night",
}


def lock_queue(db):
    # Settings, an operator run, and leaving all serialize changes to membership.
    db.execute("SELECT pg_advisory_xact_lock(7290314)")


def get_preferences(db, user_id):
    return db.execute(
        "SELECT category, check_in_window, arm, queued_at "
        "FROM match_preferences WHERE user_id = %s",
        (user_id,),
    ).fetchone()


def get_active_match(db, user_id):
    return db.execute(
        "SELECT partnership_id FROM active_match_members WHERE user_id = %s",
        (user_id,),
    ).fetchone()


@bp.route("/settings/match", methods=["GET", "POST"])
@login_required
def settings():
    db = get_db()
    user_id = session["user_id"]
    if request.method == "POST":
        category = request.form.get("category", "")
        window = request.form.get("check_in_window", "")
        opting_in = request.form.get("find_partner") == "yes"
        if category not in CATEGORIES or window not in WINDOWS:
            flash("Choose a goal category and check-in window.", "error")
            return redirect(url_for("matching.settings"))

        with db.transaction():
            lock_queue(db)
            if opting_in and get_active_match(db, user_id):
                flash("You already have an active match.", "error")
                return redirect(url_for("matching.settings"))
            profile = get_preferences(db, user_id)
            arm = profile["arm"] if profile else None
            if opting_in and arm is None:
                arm = secrets.choice(("A", "B"))
            db.execute(
                "INSERT INTO match_preferences "
                "(user_id, category, check_in_window, arm, queued_at) "
                "VALUES (%s, %s, %s, %s, CASE WHEN %s THEN clock_timestamp() END) "
                "ON CONFLICT (user_id) DO UPDATE SET "
                "category = excluded.category, check_in_window = excluded.check_in_window, "
                "arm = excluded.arm, queued_at = CASE WHEN excluded.queued_at IS NOT NULL "
                "THEN coalesce(match_preferences.queued_at, excluded.queued_at) END",
                (user_id, category, window, arm, opting_in),
            )
        flash("You’re on the waiting list." if opting_in else "Preferences saved.", "success")
        return redirect(url_for("matching.settings"))

    return render_template(
        "match_settings.html",
        profile=get_preferences(db, user_id),
        active_match=get_active_match(db, user_id),
        categories=CATEGORIES,
        windows=WINDOWS,
    )


def create_match(db, first, second, run_id):
    partnership_id = db.execute(
        "INSERT INTO partnerships "
        "(goal, creator_id, partner_id, status, invite_token, activated_at, "
        "source, match_rule, match_category) "
        "VALUES (%s, %s, %s, 'active', %s, clock_timestamp(), 'match', %s, %s) "
        "RETURNING id",
        (CATEGORIES[first["category"]], first["user_id"], second["user_id"],
         secrets.token_urlsafe(32), first["arm"], first["category"]),
    ).fetchone()["id"]
    db.execute(
        "UPDATE match_preferences SET queued_at = NULL WHERE user_id IN (%s, %s)",
        (first["user_id"], second["user_id"]),
    )
    record_event(
        db, "match_created", partnership_id=partnership_id,
        payload={"run_id": run_id, "arm": first["arm"], "category": first["category"]},
    )
    return partnership_id


def run_matching(db):
    """Try each waiting user once in their assigned arm and record the outcome."""
    run_id = uuid4().hex
    with db.transaction():
        lock_queue(db)
        waiting = db.execute(
            "SELECT p.user_id, p.category, p.check_in_window, p.arm "
            "FROM match_preferences p WHERE p.queued_at IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM active_match_members m WHERE m.user_id = p.user_id) "
            "ORDER BY p.queued_at, p.user_id"
        ).fetchall()
        paired = {}
        for first in waiting:
            if first["user_id"] in paired:
                continue
            candidates = [
                other for other in waiting
                if other["user_id"] != first["user_id"]
                and other["user_id"] not in paired
                and other["arm"] == first["arm"]
                and other["category"] == first["category"]
                and (first["arm"] == "B" or other["check_in_window"] == first["check_in_window"])
            ]
            if not candidates:
                continue
            second = candidates[0] if first["arm"] == "A" else secrets.choice(candidates)
            partnership_id = create_match(db, first, second, run_id)
            paired[first["user_id"]] = partnership_id
            paired[second["user_id"]] = partnership_id

        for participant in waiting:
            user_id = participant["user_id"]
            partnership_id = paired.get(user_id)
            record_event(
                db, "match_attempted", user_id=user_id, partnership_id=partnership_id,
                payload={"run_id": run_id, "arm": participant["arm"],
                         "outcome": "paired" if partnership_id else "waiting"},
            )
    return {"run_id": run_id, "pairs": len(paired) // 2, "waiting": len(waiting) - len(paired)}


@bp.post("/partnerships/<int:partnership_id>/leave")
@login_required
def leave_match(partnership_id):
    db = get_db()
    user_id = session["user_id"]
    with db.transaction():
        lock_queue(db)
        match = db.execute(
            "SELECT status, match_rule FROM partnerships WHERE id = %s AND source = 'match' "
            "AND %s IN (creator_id, partner_id) FOR UPDATE",
            (partnership_id, user_id),
        ).fetchone()
        if not match:
            abort(404)
        if match["status"] == "ended":
            return redirect(url_for("dashboard"))
        left = db.execute(
            "WITH action AS (SELECT clock_timestamp() AS at) "
            "UPDATE partnerships SET status = 'ended', ended_at = action.at, "
            "end_reason = 'match_left' FROM action WHERE id = %s "
            "AND action.at < activated_at + interval '48 hours' RETURNING id",
            (partnership_id,),
        ).fetchone()
        if not left:
            abort(409, description="The 48-hour window to leave this match has closed.")
        record_event(
            db, "match_left", user_id=user_id, partnership_id=partnership_id,
            payload={"arm": match["match_rule"]},
        )
    flash("You left the match. You can join the waiting list again in Match Me.", "success")
    return redirect(url_for("dashboard"))
