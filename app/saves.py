"""Spend a shared save during the following Kolkata calendar day."""

from datetime import date

from flask import Blueprint, abort, flash, redirect, request, session, url_for
from psycopg.errors import CheckViolation, UniqueViolation

from .auth import login_required
from .db import get_db
from .events import record_event


bp = Blueprint("saves", __name__)

SAVE_ERRORS = {
    "save_following_day": "Only yesterday's missed check-in can be covered.",
    "saves_pkey": "Yesterday was already covered by a save.",
    "save_requires_sole_check_in": "Only the partner who checked in alone can use a save.",
    "save_month_quota": "You've used both saves for the missed day's month.",
    "save_month_slot_unique": "You've used both saves for the missed day's month.",
    "save_already_finalized": "That missed day has already been finalized.",
}


@bp.post("/partnerships/<int:partnership_id>/save")
@login_required
def use_save(partnership_id):
    from .partnerships import member_partnership_for_update

    try:
        covered_date = date.fromisoformat(request.form.get("covered_date", ""))
    except ValueError:
        abort(400, description="Choose a valid missed date.")

    db = get_db()
    user_id = session["user_id"]
    try:
        with db.transaction():
            pair = member_partnership_for_update(db, partnership_id, user_id)
            if pair["status"] != "active":
                abort(404)
            db.execute(
                "INSERT INTO saves (partnership_id, covered_date, used_by) VALUES (%s, %s, %s)",
                (partnership_id, covered_date, user_id),
            )
            record_event(db, "save_used", user_id=user_id, partnership_id=partnership_id,
                         payload={"covered_date": covered_date.isoformat()})
    except (CheckViolation, UniqueViolation) as exc:
        message = SAVE_ERRORS.get(exc.diag.constraint_name)
        if not message:
            raise
        flash(message, "error")
    else:
        flash("Yesterday was saved and now counts toward your shared streak.", "success")
    return redirect(url_for("dashboard"))


def yesterday_save_state(db, partnership_id, yesterday):
    return db.execute(
        """
        SELECT (
            SELECT min(c.user_id) FROM check_ins c
            WHERE c.partnership_id = %(pair)s AND c.local_date = %(yesterday)s
            HAVING count(*) = 1
        ) AS eligible_user,
        EXISTS (
            SELECT 1 FROM saves s
            WHERE s.partnership_id = %(pair)s AND s.covered_date = %(yesterday)s
        ) AS saved,
        EXISTS (
            SELECT 1 FROM complete_days c
            WHERE c.partnership_id = %(pair)s AND c.local_date = %(yesterday)s
        ) AS complete,
        EXISTS (
            SELECT 1 FROM complete_days c
            WHERE c.partnership_id = %(pair)s AND c.local_date = %(yesterday)s - 1
        ) AS prior_complete,
        2 - (
            SELECT count(*) FROM saves s
            WHERE s.partnership_id = %(pair)s AND s.covered_month = save_month_start(%(yesterday)s)
        ) AS remaining
        """,
        {"pair": partnership_id, "yesterday": yesterday},
    ).fetchone()
