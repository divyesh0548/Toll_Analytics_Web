"""Flask application factory."""

from __future__ import annotations

import logging
import os
import sys

from flask import Flask
from flask_cors import CORS

from config import config_by_name
from app.extensions import db, migrate


def create_app(config_name: str | None = None) -> Flask:
    app = Flask(__name__)
    env_name = config_name or os.getenv("FLASK_ENV", "development")
    app.config.from_object(config_by_name.get(env_name, config_by_name["default"]))

    # Keep terminal clean: hide default request access lines.
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    # Browser may hit /api via nginx (same origin) or direct backend.
    # Ngrok demo origin must be listed for any cross-origin API calls.
    cors_origins = [
        o.strip()
        for o in os.getenv(
            "CORS_ORIGINS",
            "http://localhost:8080,http://127.0.0.1:8080,http://localhost:5173,"
            "https://mariah-pernickety-phraseologically.ngrok-free.dev",
        ).split(",")
        if o.strip()
    ]
    CORS(app, resources={r"/api/*": {"origins": cors_origins or "*"}})

    db.init_app(app)
    migrate.init_app(app, db)

    # Import models so Flask-Migrate can detect them.
    from app import models  # noqa: F401

    from app.routes import (
        analytics_bp,
        auth_bp,
        companies_bp,
        exception_jobs_bp,
        plazas_bp,
        spvs_bp,
    )
    from app.routes.exception_pipeline import exception_pipeline_bp
    from app.routes.idr_integration import idr_integration_bp
    from app.routes.mapping_config import mapping_config_bp
    from app.routes.plaza_reference_files import plaza_reference_files_bp

    app.register_blueprint(auth_bp, url_prefix="/api/auth")
    app.register_blueprint(companies_bp, url_prefix="/api/companies")
    app.register_blueprint(spvs_bp, url_prefix="/api/spvs")
    app.register_blueprint(plazas_bp, url_prefix="/api/plazas")
    app.register_blueprint(analytics_bp, url_prefix="/api/analytics")
    app.register_blueprint(exception_jobs_bp, url_prefix="/api/exception-jobs")
    app.register_blueprint(exception_pipeline_bp, url_prefix="/api/exception-pipeline")
    app.register_blueprint(idr_integration_bp, url_prefix="/api/idr")
    app.register_blueprint(mapping_config_bp, url_prefix="/api/mapping-config")
    app.register_blueprint(
        plaza_reference_files_bp, url_prefix="/api/plaza-reference-files"
    )

    from flask import request
    from app.utils.api_log import log_api

    @app.after_request
    def _log_api_call(response):
        path = request.path or ""
        if path.startswith("/api/"):
            log_api(request.method, path, response.status_code)
        return response

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    from app.services.siteadmin_bootstrap import bootstrap_siteadmin_on_startup
    from app.services.audit_exception_bootstrap import (
        bootstrap_audit_exception_types_on_startup,
    )
    from app.services.exception_job_worker import start_exception_job_worker

    _register_mapping_cli(app)

    bootstrap_siteadmin_on_startup(app)
    bootstrap_audit_exception_types_on_startup(app)
    # Flask management commands should not recover or claim jobs as a side
    # effect (for example, while seeding mapping config). The production WSGI
    # server and `flask run` still start the worker normally.
    if not _is_management_cli_command(app):
        start_exception_job_worker(app)

    return app


def _is_management_cli_command(app: Flask) -> bool:
    """True for Flask commands other than `run`, which serves the web app."""
    commands = app.cli.commands
    return any(
        argument in commands and argument != "run"
        for argument in sys.argv[1:]
    )


def _register_mapping_cli(app: Flask) -> None:
    """Manual seed only — never runs on startup."""
    import click

    @app.cli.command("seed-shared-config")
    @click.option(
        "--replace",
        is_flag=True,
        help="Wipe existing mapping rows and load shared_config JSON again.",
    )
    def seed_shared_config_command(replace: bool) -> None:
        """Load shared_config JSON into mapping tables (does not run by itself)."""
        from app.services.mapping_config_seed import seed_shared_config

        try:
            result = seed_shared_config(replace=replace)
        except (RuntimeError, FileNotFoundError) as exc:
            raise SystemExit(str(exc)) from exc
        counts = result["counts"]
        click.echo(
            "Seeded shared config from {root}\n"
            "  canonicals: {canonicals}\n"
            "  aliases: {aliases}\n"
            "  list items: {list_items}\n"
            "  settings: {settings}".format(root=result["root"], **counts)
        )
        skipped = result.get("skipped") or []
        if skipped:
            click.echo(f"Skipped {len(skipped)} duplicate aliases:")
            for line in skipped[:40]:
                click.echo(f"  {line}")
            if len(skipped) > 40:
                click.echo(f"  … and {len(skipped) - 40} more")

    @app.cli.command("seed-valid-invalid-header-mapping")
    def seed_valid_invalid_header_mapping_command() -> None:
        """Add Valid/Invalid header aliases without replacing other mappings."""
        from app.services.mapping_config_seed import (
            seed_valid_invalid_header_mapping,
        )

        try:
            result = seed_valid_invalid_header_mapping()
        except (RuntimeError, FileNotFoundError) as exc:
            raise SystemExit(str(exc)) from exc
        click.echo(
            "Seeded Valid/Invalid header mapping from {source}\n"
            "  canonicals added: {canonicals}\n"
            "  aliases added: {aliases}".format(
                source=result["source"], **result["counts"]
            )
        )
        skipped = result.get("skipped") or []
        if skipped:
            click.echo(f"Skipped {len(skipped)} duplicate aliases:")
            for line in skipped[:40]:
                click.echo(f"  {line}")
            if len(skipped) > 40:
                click.echo(f"  … and {len(skipped) - 40} more")

    @app.cli.command("seed-exempt-vrn-normalization-config")
    def seed_exempt_vrn_normalization_config_command() -> None:
        """Add Full Exempt VRN aliases to editable mapping tables."""
        from app.services.mapping_config_seed import (
            seed_exempt_vrn_normalization_config,
        )

        try:
            result = seed_exempt_vrn_normalization_config()
        except (RuntimeError, FileNotFoundError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
        click.echo(
            "Seeded Exempt VRN normalization config from {source}\n"
            "  domains added: {domains}\n"
            "  canonicals added: {canonicals}\n"
            "  aliases added: {aliases}".format(
                source=result["source"], **result["counts"]
            )
        )
        skipped = result.get("skipped") or []
        if skipped:
            click.echo("Skipped aliases already assigned to another group:")
            for line in skipped:
                click.echo(f"  {line}")

    @app.cli.command("seed-analytics-plaza-mappings")
    def seed_analytics_plaza_mappings_command() -> None:
        """Add vehicle, lane, and MOP aliases for Plaza Analytical ETL."""
        from app.services.mapping_config_seed import seed_analytics_plaza_mappings

        try:
            result = seed_analytics_plaza_mappings()
        except (RuntimeError, FileNotFoundError) as exc:
            raise SystemExit(str(exc)) from exc
        click.echo(
            "Seeded Plaza Analytical mappings from {source}\n"
            "  domains added: {domains}\n"
            "  canonicals added: {canonicals}\n"
            "  aliases added: {aliases}\n"
            "  excluded values added: {list_items}".format(
                source=result["source"], **result["counts"]
            )
        )

    @app.cli.command("seed-e05-charged-class-aliases")
    def seed_e05_charged_class_aliases_command() -> None:
        """Add the E05 Charged Vehicle Class aliases without replacing mappings."""
        from app.services.mapping_config_seed import (
            seed_e05_charged_vehicle_class_aliases,
        )

        try:
            result = seed_e05_charged_vehicle_class_aliases()
        except (RuntimeError, FileNotFoundError) as exc:
            raise SystemExit(str(exc)) from exc
        click.echo(
            "Seeded E05 charged-class aliases from {source}\n"
            "  canonicals added: {canonicals}\n"
            "  aliases added: {aliases}".format(
                source=result["source"], **result["counts"]
            )
        )

    @app.cli.command("seed-e05-tc-class-aliases")
    def seed_e05_tc_class_aliases_command() -> None:
        """Add E05 NPCI vehicle-class values to TC rate-index aliases."""
        from app.services.mapping_config_seed import seed_e05_tc_class_index_aliases

        try:
            result = seed_e05_tc_class_index_aliases()
        except (RuntimeError, FileNotFoundError) as exc:
            raise SystemExit(str(exc)) from exc
        click.echo(
            "Seeded E05 TC class aliases from {source}\n"
            "  canonicals added: {canonicals}\n"
            "  aliases added: {aliases}".format(
                source=result["source"], **result["counts"]
            )
        )
        conflicts = result.get("conflicts") or []
        if conflicts:
            click.echo("Skipped aliases already assigned to another TC index:")
            for conflict in conflicts:
                click.echo(f"  {conflict}")
