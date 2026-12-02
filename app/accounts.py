"""Data acknowledgement and transactional account deletion."""

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from psycopg.errors import DeadlockDetected, ForeignKeyViolation
from werkzeug.security import check_password_hash

from .auth import login_required
from .db import get_db
from .matching import lock_queue
from .stakes import reconcile_breaks
from .telegram import unlink


bp = Blueprint("accounts", __name__)


def remove_or_archive_pair(db, pair, user_id):
    pair_id = pair["id"]
    other_id = pair["partner_id"] if pair["creator_id"] == user_id else pair["creator_id"]

    # Revoke all public recaps and remove communications tied to this membership.
    db.execute("DELETE FROM recap_cards WHERE partnership_id = %s", (pair_id,))
    db.execute("DELETE FROM nudges WHERE partnership_id = %s", (pair_id,))
    db.execute("DELETE FROM nudge_events WHERE partnership_id = %s", (pair_id,))
    db.execute(
        "DELETE FROM events WHERE partnership_id = %s "
        "AND event_type IN ('recap_created', 'recap_consent_changed', 'recap_opened')", (pair_id,),
    )
    if other_id is None:
        db.execute("DELETE FROM ledger WHERE partnership_id = %s", (pair_id,))
        db.execute("DELETE FROM saves WHERE partnership_id = %s", (pair_id,))
        db.execute("DELETE FROM check_ins WHERE partnership_id = %s", (pair_id,))
        db.execute("DELETE FROM events WHERE partnership_id = %s", (pair_id,))
        db.execute("DELETE FROM partnerships WHERE id = %s", (pair_id,))
        return

    at = db.execute("SELECT clock_timestamp() AS at").fetchone()["at"]
    reconcile_breaks(db, pair, at)
    db.execute(
        "INSERT INTO archived_complete_days (partnership_id, local_date) "
        "SELECT partnership_id, local_date FROM complete_days WHERE partnership_id = %s "
        "ON CONFLICT DO NOTHING", (pair_id,),
    )
    db.execute(
        """
        UPDATE partnerships
        SET goal = CASE WHEN creator_id = %(user)s THEN 'Archived shared goal' ELSE goal END,
            forfeit_text = CASE WHEN creator_id = %(user)s THEN NULL ELSE forfeit_text END,
            ref = NULL,
            creator_id = nullif(creator_id, %(user)s), partner_id = nullif(partner_id, %(user)s),
            status = 'ended', archived_at = clock_timestamp(),
            ended_at = coalesce(ended_at, clock_timestamp()), end_reason = 'account_deleted'
        WHERE id = %(pair)s
        """,
        {"user": user_id, "pair": pair_id},
    )
    db.execute(
        """
        UPDATE ledger
        SET owed_by = nullif(owed_by, %(user)s), owed_to = nullif(owed_to, %(user)s),
            settled_by = nullif(settled_by, %(user)s),
            forfeit_text = CASE WHEN %(redact)s THEN 'Archived chai stake' ELSE forfeit_text END
        WHERE partnership_id = %(pair)s
        """,
        {"user": user_id, "pair": pair_id, "redact": pair["creator_id"] == user_id},
    )
    db.execute("DELETE FROM saves WHERE partnership_id = %s AND used_by = %s", (pair_id, user_id))
    db.execute("DELETE FROM check_ins WHERE partnership_id = %s AND user_id = %s", (pair_id, user_id))


def erase_account(db, user_id, password):
    # Match Me can create a pair outside a web session. Serialize its queue before
    # finding the user's partnerships. Link locks precede pair locks as in Telegram.
    with db.transaction():
        lock_queue(db)
        actor = db.execute(
            "SELECT username, password_hash FROM users WHERE id = %s FOR NO KEY UPDATE", (user_id,),
        ).fetchone()
        if not actor or not check_password_hash(actor["password_hash"], password):
            return False
        unlink(db, user_id)
        pairs = db.execute(
            "SELECT id, creator_id, partner_id, status, activated_at, forfeit_text "
            "FROM partnerships WHERE %s IN (creator_id, partner_id) "
            "ORDER BY id FOR UPDATE", (user_id,),
        ).fetchall()
        for pair in pairs:
            remove_or_archive_pair(db, pair, user_id)
        db.execute("DELETE FROM match_preferences WHERE user_id = %s", (user_id,))
        db.execute("DELETE FROM events WHERE user_id = %s", (user_id,))
        db.execute("DELETE FROM login_attempts WHERE username = %s", (actor["username"],))
        db.execute("DELETE FROM users WHERE id = %s", (user_id,))
    return True


@bp.get("/settings/account")
@login_required
def settings():
    return render_template("account_settings.html")


@bp.post("/settings/account/delete")
@login_required
def delete():
    if request.form.get("confirm_delete") != "yes":
        abort(400, description="Confirm that you want to delete your account.")
    password = request.form.get("password", "")
    try:
        deleted = len(password) <= 128 and erase_account(get_db(), session["user_id"], password)
    except (DeadlockDetected, ForeignKeyViolation):
        flash("Another request changed your account. Try deleting it again.", "error")
        return redirect(url_for("accounts.settings", section="delete"))
    if not deleted:
        flash("That password didn't match.", "error")
        return redirect(url_for("accounts.settings", section="delete"))
    session.clear()
    flash("Your account was deleted and Telegram was disconnected.", "success")
    return redirect(url_for("index"))
