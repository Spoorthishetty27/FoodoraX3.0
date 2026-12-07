"""FoodoraX Flask application entry point."""

import os
from pathlib import Path

import click
from flask import Flask, jsonify, render_template, request
from flask_wtf.csrf import CSRFError
from sqlalchemy import text

from config import config_by_name
from database import db, init_db
from modules.authentication import AuthError, create_admin_user, init_auth
from routes.admin_routes import admin_bp
from routes.analytics_routes import analytics_bp
from routes.auth_routes import auth_bp
from routes.collection_routes import collection_bp
from routes.donation_routes import claims_bp, donation_bp
from routes.location_routes import geo_bp, location_bp
from routes.matching_routes import matching_bp
from routes.ngo_routes import ngo_bp
from routes.notification_routes import notification_bp
from routes.pages import pages_bp


def create_app(config_name: str | None = None) -> Flask:
    """Create and configure the FoodoraX Flask application."""
    env_name = config_name or os.getenv("FLASK_ENV", "development")
    cfg_class = config_by_name.get(env_name, config_by_name["development"])

    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(cfg_class)

    if env_name == "production":
        secret = str(app.config.get("SECRET_KEY") or "").strip()
        if not secret or secret == "dev-only-insecure-key-change-in-env":
            raise RuntimeError(
                "SECRET_KEY must be set to a strong random value in production."
            )

    # Ensure runtime directories exist (database instance + secure verification uploads)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["VERIFICATION_DOCS_FOLDER"]).mkdir(parents=True, exist_ok=True)

    # Initialize database (Phase 2) and authentication/CSRF/rate-limiting (Phase 3)
    init_db(app)
    init_auth(app)

    # Register Core Blueprints
    app.register_blueprint(pages_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(location_bp)
    app.register_blueprint(geo_bp)
    app.register_blueprint(donation_bp)
    app.register_blueprint(claims_bp)
    app.register_blueprint(ngo_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(matching_bp)
    app.register_blueprint(collection_bp)
    app.register_blueprint(notification_bp)
    app.register_blueprint(analytics_bp)

    # Optional env-based admin bootstrap (never hardcodes secrets in code)
    admin_email = os.getenv("ADMIN_EMAIL", "").strip()
    admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    admin_phone = os.getenv("ADMIN_PHONE", "").strip()
    if env_name != "testing" and admin_email and admin_password and admin_phone:
        with app.app_context():
            try:
                from database.models import User

                if User.query.filter_by(email=admin_email.lower()).first() is None:
                    create_admin_user(
                        full_name="Platform Admin",
                        email=admin_email,
                        password=admin_password,
                        phone=admin_phone,
                    )
            except Exception:
                pass

    @app.cli.command("init-db")
    def init_db_command() -> None:
        """Create all FoodoraX database tables."""
        db.create_all()
        print("FoodoraX database initialized successfully.")

    @app.cli.command("create-admin")
    @click.option("--name", required=True, help="Administrator full name.")
    @click.option("--email", required=True, help="Administrator email address.")
    @click.option("--phone", default=None, help="Administrator phone number for 2FA OTP.")
    @click.option(
        "--password",
        prompt=True,
        hide_input=True,
        confirmation_prompt=True,
        help="Administrator password (8-15 chars, 1 uppercase, 1 number, 1 special).",
    )
    def create_admin_command(name: str, email: str, phone: str | None, password: str) -> None:
        """Create an administrator account securely from the CLI."""
        try:
            admin = create_admin_user(
                full_name=name, email=email, password=password, phone=phone
            )
        except AuthError as err:
            raise click.ClickException(err.message) from err
        print(f"Administrator created: {admin.email} (id={admin.id})")

    @app.errorhandler(CSRFError)
    def handle_csrf_error(err: CSRFError):
        if request.path.startswith("/api/"):
            return (
                jsonify(
                    {
                        "error": {
                            "code": "csrf_error",
                            "message": err.description or "Missing or invalid CSRF token.",
                        }
                    }
                ),
                400,
            )
        return (
            render_template(
                "error.html",
                status_code=400,
                title="Security Verification Failed",
                message="Your form session expired or lacked a valid CSRF token. Please refresh and try again.",
            ),
            400,
        )

    @app.errorhandler(404)
    def handle_not_found(_err):
        if request.path.startswith("/api/"):
            return (
                jsonify(
                    {
                        "error": {
                            "code": "not_found",
                            "message": "The requested endpoint was not found.",
                        }
                    }
                ),
                404,
            )
        return (
            render_template(
                "error.html",
                status_code=404,
                title="Page Not Found",
                message="The page you requested does not exist in FoodoraX.",
            ),
            404,
        )

    @app.get("/health")
    def health_check():
        """Health endpoint verifying app, database, and integration readiness."""
        db_status = "connected"
        try:
            db.session.execute(text("SELECT 1"))
        except Exception:
            db_status = "error"

        return jsonify(
            {
                "status": "ok" if db_status == "connected" else "degraded",
                "app": app.config["APP_NAME"],
                "tagline": app.config["APP_TAGLINE"],
                "environment": env_name,
                "database": db_status,
                "integrations": {
                    "geocoder": app.config["GEOCODER_PROVIDER"],
                    "verification_docs_dir": app.config.get("VERIFICATION_DOCS_FOLDER", app.config["UPLOAD_FOLDER"]),
                },
            }
        ), (200 if db_status == "connected" else 503)

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=app.config["DEBUG"], host="127.0.0.1", port=5000)
