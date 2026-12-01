"""Agreed forfeits and finalized missed-day debts."""

from datetime import timedelta

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for

from .auth import login_required
from .db import get_db
from .events import record_event


bp = Blueprint("stakes", __name__)


def reconcile_breaks(db, partnership, action_time):
    """Finalize qualifying breaks whose following-day save window has closed.

    The caller holds the partnership row lock. A three-day run can produce only
    its first missed date; another break needs a fresh three-day run.
    """
    if partnership["status"] != "active":
        return
    today = db.execute(
        "SELECT app_local_date(%s::timestamptz) AS day", (action_time,)
    ).fetchone()["day"]
    cutoff = today - timedelta(days=2)
    minimum = current_app.config["MIN_QUALIFYING_STREAK_DAYS"]
    breaks = db.execute(
        """
        SELECT last_day + 1 AS broken_on
        FROM streak_runs
        WHERE partnership_id = %s AND days >= %s
          AND last_day + 1 > app_local_date(%s::timestamptz)
          AND last_day + 1 <= %s::date
        ORDER BY broken_on
        """,
        (partnership["id"], minimum, partnership["activated_at"], cutoff),
    ).fetchall()
    for row in breaks:
        broken_on = row["broken_on"]
        db.execute(
            "INSERT INTO events (event_type, partnership_id, broken_on, payload) "
            "VALUES ('streak_broken', %s, %s, "
            "jsonb_build_object('missed_date', %s::text, 'min_streak_days', %s)) "
            "ON CONFLICT DO NOTHING",
            (partnership["id"], broken_on, broken_on.isoformat(), minimum),
        )
        if not partnership["forfeit_text"]:
            continue
        checked = db.execute(
            "SELECT user_id FROM check_ins "
            "WHERE partnership_id = %s AND local_date = %s",
            (partnership["id"], broken_on),
        ).fetchall()
        if len(checked) != 1:
            continue
        checked_user = checked[0]["user_id"]
        missed_user = (
            partnership["partner_id"] if checked_user == partnership["creator_id"]
            else partnership["creator_id"]
        )
        db.execute(
            "INSERT INTO ledger "
            "(partnership_id, owed_by, owed_to, forfeit_text, broken_on) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (partnership["id"], missed_user, checked_user,
             partnership["forfeit_text"], broken_on),
        )


@bp.post("/partnerships/<int:partnership_id>/forfeit")
@login_required
def edit_forfeit(partnership_id):
    text = request.form.get("forfeit_text", "").strip() or None
    db = get_db()
    with db.transaction():
        partnership = db.execute(
            "SELECT id, invite_token, status FROM partnerships "
            "WHERE id = %s AND creator_id = %s FOR UPDATE",
            (partnership_id, session["user_id"]),
        ).fetchone()
        if not partnership:
            abort(404)
        if partnership["status"] != "pending":
            abort(409, description="This forfeit was already agreed and cannot be changed.")
        checked = db.execute(
            "SELECT 1 FROM check_ins WHERE partnership_id = %s LIMIT 1",
            (partnership_id,),
        ).fetchone()
        if checked:
            abort(409, description="A check-in has already been made for this goal.")
        if text and len(text) > 80:
            flash("Keep the forfeit to 80 characters or fewer.", "error")
            return redirect(url_for("partnerships.invite", token=partnership["invite_token"]))
        db.execute(
            "UPDATE partnerships SET forfeit_text = %s WHERE id = %s",
            (text, partnership_id),
        )
    flash("Forfeit proposal updated.", "success")
    return redirect(url_for("partnerships.invite", token=partnership["invite_token"]))


@bp.get("/partnerships/<int:partnership_id>/ledger")
@login_required
def ledger_history(partnership_id):
    db = get_db()
    with db.transaction():
        partnership = db.execute(
            "SELECT id, goal, status, activated_at, creator_id, partner_id, forfeit_text, archived_at "
            "FROM partnerships WHERE id = %s AND %s IN (creator_id, partner_id) FOR UPDATE",
            (partnership_id, session["user_id"]),
        ).fetchone()
        if not partnership:
            abort(404)
        if request.method == "GET" and partnership["status"] == "active" and partnership["forfeit_text"]:
            action_time = db.execute("SELECT clock_timestamp() AS at").fetchone()["at"]
            reconcile_breaks(db, partnership, action_time)
        entries = db.execute(
            "SELECT l.id, l.broken_on, l.forfeit_text, l.owed_to, l.settled_at, "
            "coalesce(debtor.username, 'Former member') AS debtor, "
            "coalesce(creditor.username, 'Former member') AS creditor "
            "FROM ledger l LEFT JOIN users debtor ON debtor.id = l.owed_by "
            "LEFT JOIN users creditor ON creditor.id = l.owed_to "
            "WHERE l.partnership_id = %s ORDER BY l.broken_on DESC, l.id DESC",
            (partnership_id,),
        ).fetchall()
    return render_template("ledger.html", partnership=partnership, entries=entries)


@bp.post("/partnerships/<int:partnership_id>/ledger/<int:entry_id>/settle")
@login_required
def settle_ledger(partnership_id, entry_id):
    db = get_db()
    with db.transaction():
        partnership = db.execute(
            "SELECT id FROM partnerships WHERE id = %s "
            "AND archived_at IS NULL AND %s IN (creator_id, partner_id) FOR UPDATE",
            (partnership_id, session["user_id"]),
        ).fetchone()
        if not partnership:
            abort(404)
        entry = db.execute(
            "SELECT id, owed_to, settled_at FROM ledger "
            "WHERE id = %s AND partnership_id = %s FOR UPDATE",
            (entry_id, partnership_id),
        ).fetchone()
        if not entry or entry["owed_to"] != session["user_id"]:
            abort(404)
        if entry["settled_at"] is None:
            db.execute(
                "UPDATE ledger SET settled_at = clock_timestamp(), settled_by = %s "
                "WHERE id = %s",
                (session["user_id"], entry_id),
            )
            record_event(
                db, "ledger_settled", user_id=session["user_id"],
                partnership_id=partnership_id, payload={"ledger_id": entry_id},
            )
    flash("Marked settled.", "success")
    return redirect(url_for("stakes.ledger_history", partnership_id=partnership_id))
