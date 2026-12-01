"""Machine endpoints authenticate with separate, configured secrets."""

import hmac

from flask import Blueprint, abort, current_app, request

from .db import get_db


bp = Blueprint("internal", __name__)


def require_secret(expected, supplied):
    if not expected:
        abort(404)
    if not hmac.compare_digest(expected.encode(), supplied.encode()):
        abort(403)


@bp.post("/internal/tick")
def tick():
    prefix, _, token = request.headers.get("Authorization", "").partition(" ")
    require_secret(current_app.config["TICK_TOKEN"], token if prefix.lower() == "bearer" else "")
    from .reminders import run_tick

    return run_tick(get_db())
