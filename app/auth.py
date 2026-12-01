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


def start_session(user_id, username, next_path):
    source = session.get("invite_source")
    session.clear()
    session["user_id"] = user_id
    session["username"] = username
    session.permanent = True
    if (next_path and isinstance(source, dict)
            and source.get("token") == next_path.removeprefix("/invite/")):
        session["invite_source"] = source


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("auth.login"))
        if not get_db().execute("SELECT 1 FROM users WHERE id = %s", (session["user_id"],)).fetchone():
            session.clear()
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)

    return wrapped


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    from .recaps import validated_recap_source

    next_path = invite_destination()
    recap_ref = request.args.get("ref", "") or request.form.get("recap_ref", "")
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        if not USERNAME.fullmatch(username):
            flash("Use 3–30 lowercase letters, numbers, or underscores.", "error")
        elif not 8 <= len(password) <= 128:
            flash("Use a password between 8 and 128 characters.", "error")
        elif request.form.get("acknowledge_notice") != "yes":
            flash("Please read and acknowledge the data notice.", "error")
        else:
            db = get_db()
            try:
                with db.transaction():
                    invitation = None
                    if next_path:
                        invitation = db.execute(
                            "SELECT id, ref FROM partnerships "
                            "WHERE invite_token = %s AND source = 'invite' AND archived_at IS NULL",
                            (next_path.removeprefix("/invite/"),),
                        ).fetchone()
                    source = session.get("invite_source")
                    invite_ref = (
                        source.get("ref") if invitation and isinstance(source, dict)
                        and source.get("token") == next_path.removeprefix("/invite/")
                        else invitation["ref"] if invitation else None
                    )
                    recap = None if invitation else validated_recap_source(
                        db, recap_ref, session.get("recap_source")
                    )
                    source_ref = recap["ref"] if recap else invite_ref
                    user = db.execute(
                        "INSERT INTO users (username, password_hash, signup_ref, data_notice_acknowledged_at) "
                        "VALUES (%s, %s, %s, clock_timestamp()) RETURNING id",
                        (username, generate_password_hash(password), source_ref),
                    ).fetchone()
                    attribution = {"ref": source_ref} if invitation or recap else {}
                    if recap:
                        attribution["recap_id"] = recap["recap_id"]
                    record_event(
                        db, "signup", user_id=user["id"],
                        partnership_id=invitation["id"] if invitation else (
                            recap["partnership_id"] if recap else None
                        ),
                        payload=attribution,
                    )
            except errors.UniqueViolation:
                flash("That username is already taken.", "error")
            else:
                start_session(user["id"], username, next_path)
                return redirect(next_path or url_for("dashboard"))
    return render_template("signup.html", next_path=next_path, recap_ref=recap_ref)


@bp.route("/login", methods=["GET", "POST"])
def login():
    next_path = invite_destination()
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        valid_input = bool(USERNAME.fullmatch(username)) and len(password) <= 128
        attempt_username = username if valid_input else "<invalid>"
        try:
            remote_ip = str(ipaddress.ip_address(request.remote_addr or "127.0.0.1"))
        except ValueError:
            remote_ip = "127.0.0.1"
        db = get_db()
        with db.transaction():
            # The IP lock also serializes attempts spread across several usernames.
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"login-ip:{remote_ip}",),
            )
            db.execute(
                "DELETE FROM login_attempts WHERE attempted_at < now() - interval '1 day'"
            )
            attempts = db.execute(
                "SELECT count(*) AS total FROM login_attempts "
                "WHERE username = %s AND remote_ip = %s::inet "
                "AND attempted_at > now() - interval '15 minutes'",
                (attempt_username, remote_ip),
            ).fetchone()["total"]
            ip_attempts = db.execute(
                "SELECT count(*) AS total FROM login_attempts "
                "WHERE remote_ip = %s::inet "
                "AND attempted_at > now() - interval '15 minutes'",
                (remote_ip,),
            ).fetchone()["total"]
            if attempts >= 5 or ip_attempts >= 30:
                flash("Too many attempts. Try again in 15 minutes.", "error")
                return render_template("login.html", next_path=next_path), 429

            user = None
            if valid_input:
                user = db.execute(
                    "SELECT id, password_hash FROM users WHERE username = %s",
                    (username,),
                ).fetchone()
            if not user or not check_password_hash(user["password_hash"], password):
                db.execute(
                    "INSERT INTO login_attempts (username, remote_ip) "
                    "VALUES (%s, %s::inet)",
                    (attempt_username, remote_ip),
                )
                flash("Incorrect username or password.", "error")
                return render_template("login.html", next_path=next_path), 401

            db.execute(
                "DELETE FROM login_attempts "
                "WHERE username = %s AND remote_ip = %s::inet",
                (username, remote_ip),
            )

        start_session(user["id"], username, next_path)
        return redirect(next_path or url_for("dashboard"))
    return render_template("login.html", next_path=next_path)


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))
