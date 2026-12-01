"""Season banners and private partnership summaries."""

from flask import Blueprint, abort, render_template, session

from .auth import login_required
from .db import get_db
from .stakes import reconcile_breaks


bp = Blueprint("seasons", __name__)


def current_season(db, today):
    return db.execute(
        "SELECT id, name, %s::date - starts_on + 1 AS day_number "
        "FROM seasons WHERE %s BETWEEN starts_on AND ends_on",
        (today, today),
    ).fetchone()


@bp.get("/partnerships/<int:partnership_id>/season")
@login_required
def summary(partnership_id):
    db = get_db()
    with db.transaction():
        pair = db.execute(
            """
            SELECT p.id, p.goal, p.status, p.activated_at, p.creator_id, p.partner_id,
                   p.forfeit_text, s.name, s.starts_on, s.ends_on
            FROM partnerships p JOIN seasons s ON s.id = p.season_id
            WHERE p.id = %s AND %s IN (p.creator_id, p.partner_id)
            FOR UPDATE OF p
            """,
            (partnership_id, session["user_id"]),
        ).fetchone()
        if not pair:
            abort(404)
        clock = db.execute(
            "SELECT at, app_local_date(at) AS today FROM (SELECT clock_timestamp() AS at) clock"
        ).fetchone()
        if clock["today"] <= pair["ends_on"]:
            abort(404)
        final = (clock["today"] - pair["ends_on"]).days >= 2
        if final:
            reconcile_breaks(db, pair, clock["at"])
        metrics = db.execute(
            """
            WITH clipped AS (
                SELECT least(last_day, %(end)s) AS last_day,
                       least(last_day, %(end)s) - greatest(first_day, %(start)s) + 1 AS days
                FROM streak_runs
                WHERE partnership_id = %(id)s AND first_day <= %(end)s AND last_day >= %(start)s
            )
            SELECT coalesce(max(days) FILTER (WHERE last_day = %(end)s), 0) AS final_streak,
                   coalesce(max(days), 0) AS best_streak,
                   (SELECT count(*) FROM check_ins WHERE partnership_id = %(id)s
                    AND local_date BETWEEN %(start)s AND %(end)s) AS check_ins,
                   (SELECT count(*) FROM ledger WHERE partnership_id = %(id)s
                    AND broken_on BETWEEN %(start)s AND %(end)s AND settled_at IS NULL) AS open_debts,
                   (SELECT count(*) FROM ledger WHERE partnership_id = %(id)s
                    AND broken_on BETWEEN %(start)s AND %(end)s AND settled_at IS NOT NULL) AS settled_debts
            FROM clipped
            """,
            {"id": partnership_id, "start": pair["starts_on"], "end": pair["ends_on"]},
        ).fetchone()
    return render_template("season_summary.html", pair=pair, metrics=metrics, final=final)
