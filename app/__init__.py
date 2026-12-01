"""Flask application factory."""

import hmac
import os
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from flask import Flask, abort, redirect, render_template, request, session, url_for
from psycopg import Error as DatabaseError

from .db import close_db, get_db


class PairStreakApp(Flask):
    def log_exception(self, exc_info):
        # Database errors and bearer-link paths can contain user data.
        error_type = exc_info[0]
        self.logger.error("Request failed: method=%s endpoint=%s error=%s", request.method,
                          request.endpoint or "unknown", error_type.__name__ if error_type else "unknown")


def create_app(test_config=None):
    app = PairStreakApp(__name__)
    secure_cookie_value = os.environ.get("SESSION_COOKIE_SECURE", "true").strip().lower()
    if secure_cookie_value not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
        raise RuntimeError("SESSION_COOKIE_SECURE must be true/false, 1/0, yes/no, or on/off")
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY"),
        DATABASE_URL=os.environ.get("DATABASE_URL"),
        SESSION_COOKIE_SECURE=secure_cookie_value in {"true", "1", "yes", "on"},
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
        PUBLIC_BASE_URL=os.environ.get("PUBLIC_BASE_URL", "").rstrip("/"),
        MIN_QUALIFYING_STREAK_DAYS=3,
        TICK_TOKEN=os.environ.get("TICK_TOKEN", ""),
        TELEGRAM_BOT_USERNAME=os.environ.get("TELEGRAM_BOT_USERNAME", ""),
        TELEGRAM_BOT_TOKEN=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        TELEGRAM_WEBHOOK_SECRET=os.environ.get("TELEGRAM_WEBHOOK_SECRET", ""),
    )
    if test_config:
        app.config.update(test_config)
    if not app.config["SECRET_KEY"]:
        raise RuntimeError("Set SECRET_KEY before starting the app")
    if not app.config["DATABASE_URL"]:
        raise RuntimeError("Set DATABASE_URL before starting the app")
    public_url = app.config["PUBLIC_BASE_URL"]
    if public_url:
        parsed = urlsplit(public_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                or parsed.path or parsed.query or parsed.fragment):
            raise RuntimeError("PUBLIC_BASE_URL must be an origin such as https://example.com")
        if app.config["SESSION_COOKIE_SECURE"] and parsed.scheme != "https":
            raise RuntimeError("PUBLIC_BASE_URL must use HTTPS when secure cookies are enabled")

    app.teardown_appcontext(close_db)

    @app.context_processor
    def csrf_context():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)

        def invite_url(token):
            origin = app.config["PUBLIC_BASE_URL"] or request.url_root.rstrip("/")
            return origin + url_for("partnerships.invite", token=token)

        return {"csrf_token": session["csrf_token"], "invite_url": invite_url}

    @app.before_request
    def check_csrf():
        if request.endpoint in {"internal.tick", "telegram.webhook"}:
            return
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            expected = session.get("csrf_token", "")
            supplied = request.form.get("csrf_token", "")
            if not expected or not supplied.isascii() or not hmac.compare_digest(expected, supplied):
                abort(400, description="Invalid CSRF token")

    @app.after_request
    def browser_headers(response):
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    def user_error(error):
        return render_template("error.html", code=error.code, message=error.description), error.code

    @app.errorhandler(500)
    def server_error(_error):
        return render_template(
            "error.html", code=500, message="Something went wrong. Please try again."
        ), 500

    from .accounts import bp as accounts_bp
    from .auth import bp as auth_bp, login_required
    from .internal import bp as internal_bp
    from .matching import bp as matching_bp
    from .partnerships import bp as partnerships_bp
    from .recaps import bp as recaps_bp
    from .saves import bp as saves_bp
    from .seasons import bp as seasons_bp
    from .stakes import bp as stakes_bp
    from .telegram import bp as telegram_bp

    app.register_blueprint(accounts_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(internal_bp)
    app.register_blueprint(matching_bp)
    app.register_blueprint(partnerships_bp)
    app.register_blueprint(recaps_bp)
    app.register_blueprint(saves_bp)
    app.register_blueprint(seasons_bp)
    app.register_blueprint(stakes_bp)
    app.register_blueprint(telegram_bp)

    @app.get("/")
    def index():
        if "user_id" in session:
            return redirect(url_for("dashboard"))
        return render_template("index.html")

    @app.get("/dashboard")
    @login_required
    def dashboard():
        from .partnerships import dashboard_data

        data = dashboard_data(session["user_id"])
        return render_template(
            "dashboard.html", username=session["username"],
            **data,
        )

    @app.get("/health")
    def health():
        try:
            version = get_db().execute(
                "SELECT max(version) AS version FROM schema_migrations"
            ).fetchone()["version"]
        except DatabaseError:
            return {"status": "database unavailable"}, 503
        if version is None or version < 12:
            return {"status": "migration required"}, 503
        return {"status": "ok"}

    return app
