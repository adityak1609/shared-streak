"""Username and password authentication."""

import ipaddress
import re
from functools import wraps

from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from psycopg import errors
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db
from .events import record_event


bp = Blueprint("auth", __name__)
USERNAME = re.compile(r"^[a-z0-9_]{3,30}$")
INVITE_PATH = re.compile(r"^/invite/[A-Za-z0-9_-]{43}$")


def invite_destination():
    candidate = request.form.get("next") or request.args.get("next", "")
    return candidate if INVITE_PATH.fullmatch(candidate) else ""


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)

    return wrapped


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    next_path = invite_destination()
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        if not USERNAME.fullmatch(username):
            flash("Use 3–30 lowercase letters, numbers, or underscores.", "error")
        elif not 8 <= len(password) <= 128:
            flash("Use a password between 8 and 128 characters.", "error")
        else:
            db = get_db()
            try:
                with db.transaction():
                    user = db.execute(
                        "INSERT INTO users (username, password_hash) VALUES (%s, %s) "
                        "RETURNING id",
                        (username, generate_password_hash(password)),
                    ).fetchone()
                    invitation = None
                    if next_path:
                        invitation = db.execute(
                            "SELECT id, ref FROM partnerships WHERE invite_token = %s",
                            (next_path.removeprefix("/invite/"),),
                        ).fetchone()
                    record_event(
                        db, "signup", user_id=user["id"],
                        partnership_id=invitation["id"] if invitation else None,
                        payload={"ref": invitation["ref"]} if invitation else {},
                    )
            except errors.UniqueViolation:
                flash("That username is already taken.", "error")
            else:
                session.clear()
                session["user_id"] = user["id"]
                session["username"] = username
                session.permanent = True
                return redirect(next_path or url_for("dashboard"))
    return render_template("signup.html", next_path=next_path)


@bp.route("/login", methods=["GET", "POST"])
def login():
    next_path = invite_destination()
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        try:
            remote_ip = str(ipaddress.ip_address(request.remote_addr or "127.0.0.1"))
        except ValueError:
            remote_ip = "127.0.0.1"
        db = get_db()
        with db.transaction():
            # Serialize attempts for this username and IP, including across workers.
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"login:{username}:{remote_ip}",),
            )
            attempts = db.execute(
                "SELECT count(*) AS total FROM login_attempts "
                "WHERE username = %s AND remote_ip = %s::inet "
                "AND attempted_at > now() - interval '15 minutes'",
                (username, remote_ip),
            ).fetchone()["total"]
            if attempts >= 5:
                flash("Too many attempts. Try again in 15 minutes.", "error")
                return render_template("login.html", next_path=next_path), 429

            user = db.execute(
                "SELECT id, password_hash FROM users WHERE username = %s",
                (username,),
            ).fetchone()
            if not user or not check_password_hash(user["password_hash"], password):
                db.execute(
                    "INSERT INTO login_attempts (username, remote_ip) "
                    "VALUES (%s, %s::inet)",
                    (username, remote_ip),
                )
                flash("Incorrect username or password.", "error")
                return render_template("login.html", next_path=next_path), 401

            db.execute(
                "DELETE FROM login_attempts "
                "WHERE username = %s AND remote_ip = %s::inet",
                (username, remote_ip),
            )

        session.clear()
        session["user_id"] = user["id"]
        session["username"] = username
        session.permanent = True
        return redirect(next_path or url_for("dashboard"))
    return render_template("login.html", next_path=next_path)


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))
