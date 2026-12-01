"""Private recap previews and sharing only after both members consent."""

import hashlib
import io
import json
import re
import secrets
from pathlib import Path

from flask import (Blueprint, abort, current_app, flash, redirect,
                   render_template, request, send_file, session, url_for)
from PIL import Image, ImageDraw, ImageFont
from psycopg.types.json import Jsonb

from .auth import login_required
from .db import get_db
from .events import record_event


bp = Blueprint("recaps", __name__)
FONT_PATH = Path(__file__).parent / "assets" / "fonts" / "Outfit.ttf"
RECAP_REF = re.compile(r"^recap_([1-9][0-9]*)$")


def validated_recap_source(db, requested_ref, source):
    """Credit only a previously visited card that remains shared at signup."""
    if not isinstance(source, dict) or not isinstance(requested_ref, str):
        return None
    match = RECAP_REF.fullmatch(requested_ref)
    if (not match or len(match.group(1)) > 19 or int(match.group(1)) > 9223372036854775807
            or source.get("ref") != requested_ref):
        return None
    row = db.execute(
        "SELECT partnership_id FROM recap_cards WHERE token = %s AND partnership_id = %s",
        (source.get("token"), int(match.group(1))),
    ).fetchone()
    if not row:
        return None
    card = _public_card(db, source["token"])
    if not card or not card["shared"]:
        return None
    return {"ref": requested_ref, "partnership_id": row["partnership_id"], "recap_id": card["id"]}


def _metrics(db, partnership_id, start, end):
    return db.execute(
        """
        WITH period_days AS (
            SELECT local_date FROM complete_days
            WHERE partnership_id = %(id)s AND local_date BETWEEN %(start)s AND %(end)s
        ), weekday AS (
            SELECT min(local_date) AS day, count(*) AS total
            FROM period_days GROUP BY extract(isodow FROM local_date)
            ORDER BY total DESC, extract(isodow FROM min(local_date)) LIMIT 1
        ), streak AS (
            SELECT coalesce(max(least(last_day, %(end)s::date) - first_day + 1), 0) AS days
            FROM streak_runs WHERE partnership_id = %(id)s AND first_day <= %(end)s
              AND least(last_day, %(end)s::date) >= %(end)s::date - 1
        ), timing AS (
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE (checked_in_at AT TIME ZONE app_timezone())::time
                                            >= time '23:00') AS late
            FROM check_ins WHERE partnership_id = %(id)s
              AND local_date BETWEEN %(start)s AND %(end)s
        )
        SELECT jsonb_build_object(
            'creator', creator.username, 'partner', partner.username, 'goal', p.goal,
            'current_streak', streak.days,
            'best_weekday', (SELECT to_char(day, 'FMDay') FROM weekday),
            'late_checkin_percent', CASE WHEN timing.total = 0 THEN 0
                ELSE round(timing.late * 100.0 / timing.total)::integer END,
            'check_in_count', timing.total,
            'shared_days', (SELECT count(*) FROM period_days)
        ) AS metrics
        FROM partnerships p JOIN users creator ON creator.id = p.creator_id
        JOIN users partner ON partner.id = p.partner_id CROSS JOIN streak CROSS JOIN timing
        WHERE p.id = %(id)s
        """,
        {"id": partnership_id, "start": start, "end": end},
    ).fetchone()["metrics"]


def ensure_recaps(db, partnership_id, as_of=None):
    """Generate historical milestones and completed IST weeks lazily under a row lock."""
    partnership = db.execute(
        "SELECT id, creator_id, partner_id, status, activated_at FROM partnerships "
        "WHERE id = %s FOR UPDATE", (partnership_id,),
    ).fetchone()
    if not partnership or partnership["partner_id"] is None:
        return
    candidates = db.execute(
        """
        WITH clock AS (
            SELECT app_local_date(coalesce(%s::timestamptz, now())) AS today
        ), milestones AS (
            SELECT 'milestone'::text AS kind, m.days AS milestone,
                   r.first_day AS period_start, r.first_day + m.days - 1 AS period_end
            FROM streak_runs r CROSS JOIN (VALUES (7), (30), (100)) m(days), clock
            WHERE r.partnership_id = %s AND r.days >= m.days
              AND r.first_day + m.days - 1 <= clock.today
        ), weeks AS (
            SELECT 'weekly'::text AS kind, 0 AS milestone,
                   week::date AS period_start, week::date + 6 AS period_end
            FROM clock, generate_series(
                date_trunc('week', app_local_date(%s::timestamptz)::timestamp),
                date_trunc('week', clock.today::timestamp) - interval '7 days',
                interval '7 days'
            ) AS week WHERE %s = 'active'
        )
        SELECT * FROM milestones UNION ALL SELECT * FROM weeks
        ORDER BY period_end, milestone
        """,
        (as_of, partnership_id, partnership["activated_at"], partnership["status"]),
    ).fetchall()
    for period in candidates:
        exists = db.execute(
            "SELECT 1 FROM recap_cards WHERE partnership_id = %s AND kind = %s "
            "AND milestone = %s AND period_end = %s",
            (partnership_id, period["kind"], period["milestone"], period["period_end"]),
        ).fetchone()
        if exists:
            continue
        metrics = _metrics(db, partnership_id, period["period_start"], period["period_end"])
        card = db.execute(
            "INSERT INTO recap_cards (partnership_id, kind, milestone, period_start, "
            "period_end, token, metrics) VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING RETURNING id",
            (partnership_id, period["kind"], period["milestone"], period["period_start"],
             period["period_end"], secrets.token_urlsafe(32), Jsonb(metrics)),
        ).fetchone()
        if card:
            record_event(db, "recap_created", partnership_id=partnership_id,
                         payload={"recap_id": card["id"], "kind": period["kind"]})


def _refresh(db, card):
    metrics = _metrics(db, card["partnership_id"], card["period_start"], card["period_end"])
    available = card["kind"] == "weekly" or bool(db.execute(
        "SELECT 1 FROM streak_runs WHERE partnership_id = %s AND first_day = %s "
        "AND days >= %s", (card["partnership_id"], card["period_start"], card["milestone"]),
    ).fetchone())
    if metrics != card["metrics"] or not available:
        db.execute(
            "UPDATE recap_cards SET metrics = %s, creator_consent_at = NULL, "
            "partner_consent_at = NULL WHERE id = %s", (Jsonb(metrics), card["id"]),
        )
        card.update(metrics=metrics, creator_consent_at=None, partner_consent_at=None)
    card["available"] = available
    card["shared"] = bool(available and card["creator_consent_at"] and card["partner_consent_at"])
    card["snapshot_hash"] = hashlib.sha256(
        json.dumps(metrics, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    card["title"] = (f"{card['milestone']} days, together"
                     if card["kind"] == "milestone" else "Your week, together")
    return card


def _owned_partnership(db, partnership_id):
    row = db.execute(
        "SELECT id, goal, creator_id, partner_id FROM partnerships "
        "WHERE id = %s AND archived_at IS NULL AND %s IN (creator_id, partner_id) FOR UPDATE",
        (partnership_id, session["user_id"]),
    ).fetchone()
    if not row:
        abort(404)
    return row


def _owned_card(db, partnership_id, card_id):
    partnership = _owned_partnership(db, partnership_id)
    card = db.execute(
        "SELECT * FROM recap_cards WHERE id = %s AND partnership_id = %s FOR UPDATE",
        (card_id, partnership_id),
    ).fetchone()
    if not card:
        abort(404)
    return partnership, _refresh(db, card)


@bp.get("/partnerships/<int:partnership_id>/recaps")
@login_required
def history(partnership_id):
    db = get_db()
    with db.transaction():
        partnership = _owned_partnership(db, partnership_id)
        ensure_recaps(db, partnership_id)
        cards = db.execute(
            "SELECT * FROM recap_cards WHERE partnership_id = %s "
            "ORDER BY period_end DESC, milestone DESC", (partnership_id,),
        ).fetchall()
        for card in cards:
            _refresh(db, card)
        cards = [card for card in cards if card["available"]]
        return render_template("recaps/history.html", partnership=partnership, cards=cards)


@bp.get("/partnerships/<int:partnership_id>/recaps/<int:card_id>")
@login_required
def preview(partnership_id, card_id):
    db = get_db()
    with db.transaction():
        partnership, card = _owned_card(db, partnership_id, card_id)
        mine = "creator_consent_at" if session["user_id"] == partnership["creator_id"] else "partner_consent_at"
        return render_template("recaps/preview.html", partnership=partnership, card=card,
                               my_consent=bool(card[mine]), share_url=_share_url(card))


@bp.post("/partnerships/<int:partnership_id>/recaps/<int:card_id>/consent")
@login_required
def consent(partnership_id, card_id):
    decision = request.form.get("decision")
    if decision not in {"allow", "revoke"}:
        abort(400)
    db = get_db()
    with db.transaction():
        partnership, card = _owned_card(db, partnership_id, card_id)
        if decision == "allow" and not card["available"]:
            abort(409, description="Saved days changed this milestone. Choose an updated recap.")
        if decision == "allow" and request.form.get("snapshot_hash") != card["snapshot_hash"]:
            abort(409, description="This recap changed. Review it again before approving.")
        is_creator = session["user_id"] == partnership["creator_id"]
        column = "creator_consent_at" if is_creator else "partner_consent_at"
        value = db.execute("SELECT clock_timestamp() AS at").fetchone()["at"] if decision == "allow" else None
        # The column is chosen from two fixed server-side names, never user input.
        query = ("UPDATE recap_cards SET creator_consent_at = %s WHERE id = %s"
                 if is_creator else "UPDATE recap_cards SET partner_consent_at = %s WHERE id = %s")
        if bool(card[column]) != (decision == "allow"):
            db.execute(query, (value, card_id))
            record_event(db, "recap_consent_changed", user_id=session["user_id"],
                         partnership_id=partnership_id,
                         payload={"recap_id": card_id, "decision": decision})
    flash("Sharing approved. The card opens publicly when both agree." if decision == "allow"
          else "Your consent was revoked. The public page and PNG are closed.", "success")
    return redirect(url_for("recaps.preview", partnership_id=partnership_id, card_id=card_id))


def _public_card(db, token):
    row = db.execute("SELECT partnership_id FROM recap_cards WHERE token = %s", (token,)).fetchone()
    if not row:
        return None
    pair = db.execute(
        "SELECT id FROM partnerships WHERE id = %s AND archived_at IS NULL FOR UPDATE",
        (row["partnership_id"],),
    ).fetchone()
    if not pair:
        return None
    card = db.execute("SELECT * FROM recap_cards WHERE token = %s FOR UPDATE", (token,)).fetchone()
    return _refresh(db, card) if card else None


def _share_url(card):
    origin = current_app.config.get("PUBLIC_BASE_URL") or request.url_root.rstrip("/")
    return origin + url_for("recaps.public", token=card["token"], ref=f"recap_{card['partnership_id']}")


@bp.get("/recap/<token>")
def public(token):
    db = get_db()
    with db.transaction():
        card = _public_card(db, token)
        if card and card["shared"]:
            ref = f"recap_{card['partnership_id']}"
            if request.method == "GET":
                session["recap_source"] = {"token": token, "ref": ref}
                record_event(db, "recap_opened", user_id=session.get("user_id"),
                             partnership_id=card["partnership_id"],
                             payload={"recap_id": card["id"], "ref": ref})
            return render_template("recaps/public.html", card=card, share_url=_share_url(card), recap_ref=ref)
    abort(404)


@bp.get("/recap/<token>.png")
def png(token):
    db = get_db()
    with db.transaction():
        card = _public_card(db, token)
        if card and card["shared"]:
            image = render_png(card)
            return send_file(io.BytesIO(image), mimetype="image/png", max_age=0,
                             download_name=f"pairstreak-{card['kind']}.png")
    abort(404)


def _font(size, weight=400):
    font = ImageFont.truetype(str(FONT_PATH), size)
    font.set_variation_by_axes([weight])
    return font


def _wrapped(draw, text, font, width, max_lines):
    lines, line = [], ""
    for word in text.split():
        candidate = f"{line} {word}".strip()
        if draw.textlength(candidate, font=font) <= width:
            line = candidate
        else:
            if line:
                lines.append(line)
            line = word
            while draw.textlength(line, font=font) > width:
                split = len(line) - 1
                while split > 1 and draw.textlength(line[:split], font=font) > width:
                    split -= 1
                lines.append(line[:split])
                line = line[split:]
    if line:
        lines.append(line)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while draw.textlength(lines[-1] + "...", font=font) > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] += "..."
    return lines


def render_png(card):
    """A standalone 1200x630 card; no requests or host font dependencies."""
    image = Image.new("RGB", (1200, 630), "#f5f4ed")
    draw = ImageDraw.Draw(image)
    green, muted, lime = "#173f35", "#577369", "#d9f17b"
    draw.rounded_rectangle((28, 28, 1172, 602), radius=34, fill=green)
    draw.ellipse((970, -110, 1350, 270), fill="#285749")
    draw.ellipse((1030, -50, 1290, 210), fill="#376c55")
    draw.text((68, 58), "PairStreak.", font=_font(30, 700), fill=lime)
    metrics = card["metrics"]
    date_label = f"{card['period_start']:%d %b} - {card['period_end']:%d %b %Y}"
    label = f"{card['milestone']}-DAY MILESTONE" if card["kind"] == "milestone" else "WEEKLY RECAP"
    draw.text((68, 116), label, font=_font(19, 600), fill=lime)
    goal_font = _font(44, 600)
    for number, line in enumerate(_wrapped(draw, metrics["goal"], goal_font, 720, 3)):
        draw.text((65, 154 + number * 53), line, font=goal_font, fill="#ffffff")
    names = f"{metrics['creator']} + {metrics['partner']}"
    for number, line in enumerate(_wrapped(draw, names, _font(22, 400), 720, 2)):
        draw.text((68, 329 + number * 28), line, font=_font(22), fill="#d0dfd4")
    draw.text((68, 391), date_label, font=_font(19), fill="#b5cbbd")
    draw.text((904, 178), str(metrics["current_streak"]), font=_font(108, 700), fill=lime)
    draw.text((891, 301), "DAY STREAK", font=_font(20, 600), fill="#ffffff")
    draw.rounded_rectangle((58, 445, 1142, 567), radius=23, fill="#f5f4ed")
    draw.text((85, 466), "BEST SHARED DAY", font=_font(15, 600), fill=muted)
    draw.text((85, 493), metrics["best_weekday"] or "Not yet", font=_font(31, 600), fill=green)
    draw.line((445, 466, 445, 544), fill="#d7dfcf", width=2)
    draw.text((475, 466), "AFTER 11 PM IN INDIA", font=_font(15, 600), fill=muted)
    draw.text((475, 493), f"{metrics['late_checkin_percent']}% of check-ins", font=_font(29, 600), fill=green)
    draw.line((860, 466, 860, 544), fill="#d7dfcf", width=2)
    draw.text((891, 470), "A LITTLE PROGRESS,", font=_font(15, 500), fill=muted)
    draw.text((891, 500), "TOGETHER.", font=_font(24, 700), fill=green)
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()
