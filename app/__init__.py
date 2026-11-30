"""Flask application factory."""

import hmac
import os
import secrets
from datetime import timedelta

from flask import Flask, abort, redirect, render_template, request, session, url_for

from .db import close_db


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY"),
        DATABASE_URL=os.environ.get("DATABASE_URL"),
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "true").lower()
        == "true",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    )
    if test_config:
        app.config.update(test_config)
    if not app.config["SECRET_KEY"]:
        raise RuntimeError("Set SECRET_KEY before starting the app")
    if not app.config["DATABASE_URL"]:
        raise RuntimeError("Set DATABASE_URL before starting the app")

    app.teardown_appcontext(close_db)

    @app.context_processor
    def csrf_context():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return {"csrf_token": session["csrf_token"]}

    @app.before_request
    def check_csrf():
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            expected = session.get("csrf_token", "")
            supplied = request.form.get("csrf_token", "")
            if not expected or not hmac.compare_digest(expected, supplied):
                abort(400, description="Invalid CSRF token")

    @app.after_request
    def browser_headers(response):
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    from .auth import bp as auth_bp
    from .partnerships import bp as partnerships_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(partnerships_bp)

    @app.get("/")
    def index():
        if "user_id" in session:
            return redirect(url_for("dashboard"))
        return render_template("index.html")

    @app.get("/dashboard")
    def dashboard():
        if "user_id" not in session:
            return redirect(url_for("auth.login"))
        from .partnerships import dashboard_data

        return render_template(
            "dashboard.html", username=session["username"],
            partnerships=dashboard_data(session["user_id"]),
        )

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app
