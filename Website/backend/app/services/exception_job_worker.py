"""Background worker: queue → download S3 inputs → run Full Exempt → update status."""

from __future__ import annotations

import gc
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError, PendingRollbackError

from app.extensions import db
from app.models.exception_job import ExceptionJob, ExceptionJobFile
from app.models.ihmcl_scrape_cache import IhmclScrapeCacheFile
from app.models.plaza import Plaza
from app.services.analytics_program_catalog import (
    ANALYTICS_VRN_ETC_PROGRAM,
    plaza_db_update_root,
)
from app.services.exception_job_cleanup import (
    cleanup_expired_exception_jobs,
    cleanup_expired_local_job_folders,
    cleanup_expired_monthly_inputs,
    cleanup_expired_successful_job_inputs,
    local_job_workspace,
    write_job_retention_stamp,
)
from app.services.exception_job_s3 import (
    IHMCL_SCRAPE_CACHE_RETENTION_DAYS,
    PERMIT_SCRAPE_CACHE_RETENTION_DAYS,
    cleanup_expired_ihmcl_scrape_cache,
    cleanup_expired_permit_scrape_cache,
    delete_keys,
    download_to_path,
    list_ihmcl_scrape_cache_objects,
    list_permit_scrape_cache_objects,
    shorten_local_filename,
    upload_ihmcl_scrape_cache,
    upload_permit_scrape_cache,
    upload_bytes,
)
from app.services.exception_program_catalog import (
    E04_PROGRAM,
    E05_MAIN_PROCESS,
    E06_PROGRAM,
    E07_PROGRAM,
    E09_PROGRAM,
    E10_PROGRAM,
    E11_PROGRAM,
    E15_PROGRAM,
    MERGE_ALL_COLUMNS_PROGRAM,
    FULL_EXEMPT_PROGRAM,
    VALID_INVALID_PROGRAM,
    e4_program_root,
    e5_program_root,
    e6_program_root,
    e7_program_root,
    e9_program_root,
    e10_program_root,
    e11_program_root,
    e15_program_root,
    exempt_portal_root,
    valid_invalid_script_dir,
)
from app.services.plaza_program_settings import require_entity_name
from app.services.staging_output_cleanup import cleanup_expired_staging_outputs
from app.services.worker_settings import exception_job_max_parallel

logger = logging.getLogger(__name__)

_SCRAPE_MODE_RE = re.compile(r"^\[\[scrape_mode=(live|export)\]\]\s*", re.I)
_SCRAPE_MODE_PN_RE = re.compile(r"\|sm=(live|export)$", re.I)
SCRAPE_EXPORT_EXIT_CODE = 42
SCRAPE_EXPORT_SLOT = "scrape_vehicles"
SCRAPE_EXPORT_FAIL_MESSAGE = (
    "Scrape skipped — download the vehicle list from this job, scrape offline, "
    "upload the scraped file, then Start again."
)

_worker_started = False
_active_child_lock = threading.Lock()
_active_children: set[subprocess.Popen] = set()
_web_scrape_locks_guard = threading.Lock()
_web_scrape_locks: dict[int, object] = {}
_pending_scrape_modes_lock = threading.Lock()
# Survives progress_message overwrites within this process (gunicorn 1 worker).
_pending_scrape_modes: dict[str, str] = {}
_pending_db_failure_lock = threading.Lock()
# Worker threads can lose their DB connection while recording progress or a
# terminal status. Keep these for retry from the worker loop after Postgres is
# reachable again, instead of leaving the job permanently marked "running".
_pending_db_failures: dict[int, tuple[str, float]] = {}
# A job can have a definite script failure even if saving its failed status
# hits a transient DB error. Preserve that outcome so it is not mislabeled as
# an interrupted job during the reconnect recovery.
_pending_job_failures: dict[int, tuple[str, float]] = {}
_DB_FAILURE_RECOVERY_RETRY_SEC = 10.0
_WORKER_MAX_PARALLEL = exception_job_max_parallel()
# Serialize claims across backend processes too. The thread-pool limit alone is
# process-local, while the job table may be shared by more than one server.
_JOB_CLAIM_ADVISORY_LOCK_KEY = 724193805117
_WEB_SCRAPE_ADVISORY_LOCK_KEY = 724193805118
_IHMCL_CACHE_MAINTENANCE_LOCK_KEY = 724193805119
_last_staging_cleanup_at: float = 0.0
_STAGING_CLEANUP_INTERVAL_SEC = 3600
_last_job_cleanup_at: float = 0.0
_last_ihmcl_cache_cleanup_at: float = 0.0
_last_permit_cache_cleanup_at: float = 0.0
_JOB_CLEANUP_INTERVAL_SEC = 12 * 3600  # every 12 hours


def remember_scrape_mode(job_uuid: str, mode: str) -> None:
    """Persist scrape mode for the worker (memory + process_name marker)."""
    cleaned = str(mode or "").strip().lower()
    if cleaned not in {"live", "export"}:
        cleaned = "live"
    with _pending_scrape_modes_lock:
        _pending_scrape_modes[str(job_uuid)] = cleaned


def encode_scrape_mode_on_process_name(job: ExceptionJob, mode: str) -> None:
    """Encode |sm=live|export on process_name so restart recovery can restore it."""
    cleaned = str(mode or "").strip().lower()
    if cleaned not in {"live", "export"}:
        cleaned = "live"
    base = str(job.process_name or "").strip()
    base = _SCRAPE_MODE_PN_RE.sub("", base).rstrip("|").strip()
    if not base:
        base = f"web_{str(job.job_uuid).replace('-', '')[:16]}"
    job.process_name = f"{base}|sm={cleaned}"


def _read_scrape_mode_from_process_name(job: ExceptionJob) -> str | None:
    pn = str(job.process_name or "")
    match = _SCRAPE_MODE_PN_RE.search(pn)
    if not match:
        return None
    return match.group(1).lower()


def _register_active_child(child: subprocess.Popen | None) -> None:
    if child is None:
        return
    with _active_child_lock:
        _active_children.add(child)


def _unregister_active_child(child: subprocess.Popen | None) -> None:
    if child is None:
        return
    with _active_child_lock:
        _active_children.discard(child)


def kill_active_job_children() -> int:
    """Force-kill every registered job subprocess (used when stopping a pipeline)."""
    with _active_child_lock:
        children = list(_active_children)
    killed = 0
    for child in children:
        try:
            if child.poll() is None:
                _kill_process_tree(child)
                killed += 1
        except Exception:  # noqa: BLE001
            logger.exception("Failed killing active child pid=%s", getattr(child, "pid", None))
        finally:
            _unregister_active_child(child)
    return killed


def remove_auto_chrome_nodes() -> int:
    """
    Force-remove Selenium Grid Chrome nodes started by E5/E6 auto-manage
    (container names like auto-chrome-node-YYYYMMDDHHMMSS-N).
    """
    try:
        listed = subprocess.run(
            ["docker", "ps", "-aq", "--filter", "name=auto-chrome-node-"],
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not list auto-chrome-node containers")
        return 0

    ids = [line.strip() for line in (listed.stdout or "").splitlines() if line.strip()]
    if not ids:
        return 0

    removed = 0
    for container_id in ids:
        try:
            result = subprocess.run(
                ["docker", "rm", "-f", container_id],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode == 0:
                removed += 1
            else:
                logger.warning(
                    "Failed removing chrome node %s: %s",
                    container_id,
                    (result.stderr or result.stdout or "").strip(),
                )
        except Exception:  # noqa: BLE001
            logger.exception("Failed removing chrome node %s", container_id)
    if removed:
        logger.info("Removed %s auto-chrome-node container(s)", removed)
    return removed


def stop_job_runtime_resources() -> dict[str, int]:
    """
    Kill active exception-job subprocess trees and remove auto Selenium nodes.
    Used by Mark-as-failed / pipeline stop.
    """
    killed = kill_active_job_children()
    nodes = remove_auto_chrome_nodes()
    return {"killed_children": killed, "removed_chrome_nodes": nodes}


def _job_marked_cancelled(job: ExceptionJob) -> bool:
    """True if stop/mark-failed API already stopped this job (other DB session)."""
    try:
        db.session.expire(job)
        db.session.refresh(job)
    except Exception:  # noqa: BLE001
        fresh = ExceptionJob.query.get(job.id)
        if fresh is None:
            return False
        return str(fresh.status or "") in {"cancelled", "failed"}
    return str(job.status or "") in {"cancelled", "failed"}


def _apply_external_stop_status(job: ExceptionJob) -> str:
    """
    Keep mark-failed → failed, pipeline stop → cancelled.
    Returns the status that was applied.
    """
    current = str(job.status or "")
    if current == "failed":
        # Mark-as-failed already wrote error/progress — don't overwrite.
        if job.finished_at is None:
            job.finished_at = _utc_now()
        job.update_total_runtime()
        return "failed"
    job.status = "cancelled"
    job.error_message = job.error_message or "Stopped by user"
    job.progress_message = "Stopped by user."
    job.finished_at = _utc_now()
    job.update_total_runtime()
    return "cancelled"

_SLOT_TO_FOLDER = {
    "lc_etc": "lc_etc",
    "vrn": "vrn",
    "etc": "etc",
    "pass": "pass",
    "permit": "permit",
    "from_plaza": "from_plaza",
    "concessionaire": "concessionaire",
    "rates": "rates",
    "approved_exemption": "approved_exemption",
    "lifecycle": "lifecycle",
    "invalid_table": "invalid_table",
    "ihmcl": "ihmcl",
}


def _utc_now():
    return datetime.now(timezone.utc)


def _format_runtime(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _print_job_runtime(job: ExceptionJob, elapsed_sec: float, *, ok: bool) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    outcome = "succeeded" if ok else "failed"
    print(
        f"{stamp}  JOB {job.program_code} {job.job_uuid} {outcome} "
        f"— total runtime {_format_runtime(elapsed_sec)} "
        f"({elapsed_sec:.1f}s)",
        flush=True,
    )


def _backend_env_path() -> Path:
    from app.services.repo_paths import backend_env_path

    return backend_env_path()


# Per worker-thread job mode. Result writes from both entry points now target
# audit_exception_*; this flag only marks pipeline-specific processing behavior.
_job_run_state = threading.local()

_LEGACY_METRICS_TABLE = "audit_exception_metrics"
_LEGACY_OUTPUT_FILES_TABLE = "audit_exception_output_files"


def _set_job_pipeline_tables(use_pipeline: bool) -> None:
    _job_run_state.use_pipeline_tables = bool(use_pipeline)


def _job_uses_pipeline_tables() -> bool:
    return bool(getattr(_job_run_state, "use_pipeline_tables", False))


def _apply_result_table_env(env: dict[str, str], *, use_pipeline: bool) -> None:
    """All query entry points write to the shared audit exception tables."""
    env["Exception_Metrics_Table"] = _LEGACY_METRICS_TABLE
    env["EXCEPTION_METRICS_TABLE"] = _LEGACY_METRICS_TABLE
    env["EXCEPTION_OUTPUT_FILES_TABLE"] = _LEGACY_OUTPUT_FILES_TABLE
    env["Exception_Output_Files_Table"] = _LEGACY_OUTPUT_FILES_TABLE
    if use_pipeline:
        env["PIPELINE_BATCH_MODE"] = "1"
    else:
        env.pop("PIPELINE_BATCH_MODE", None)


def _build_job_subprocess_env(*, require_rds: bool = False) -> dict[str, str]:
    """
    Single source of truth: Website/backend/.env (+ process env).

    Do not load Exeption Programs/.env or E4/.env — merge those keys into
    backend/.env instead (see backend/.env.example).

    Result tables are set after .env is merged so a stale table name in .env
    cannot split metrics from output history. All Website jobs use audit_*.
    """
    from app.services.repo_paths import (
        backend_root,
        exception_programs_root,
        plaza_db_update_root,
        repo_root,
    )

    env: dict[str, str] = {
        str(k): str(v) for k, v in os.environ.items() if v is not None
    }

    env_path = _backend_env_path()
    if env_path.is_file():
        for key, value in dotenv_values(env_path).items():
            if value is None:
                continue
            text = str(value).strip()
            if text:
                env[str(key)] = text

    # Host/user/password fallbacks only — never DB_NAME → RDS_DB_NAME.
    if env.get("DB_HOST") and not env.get("RDS_HOST"):
        env["RDS_HOST"] = env["DB_HOST"]
    if env.get("DB_PORT") and not env.get("RDS_PORT"):
        env["RDS_PORT"] = env["DB_PORT"]
    if env.get("DB_USER") and not env.get("RDS_USER"):
        env["RDS_USER"] = env["DB_USER"]
    if env.get("DB_PASSWORD") and not env.get("RDS_PASSWORD"):
        env["RDS_PASSWORD"] = env["DB_PASSWORD"]
    if env.get("DB_NAME") and not env.get("Toll_Analytics_DB"):
        env["Toll_Analytics_DB"] = env["DB_NAME"]

    _apply_result_table_env(env, use_pipeline=_job_uses_pipeline_tables())

    # Path roots for scripts inside the container / local checkout.
    env.setdefault("TOLL_REPO_ROOT", str(repo_root()))
    env.setdefault("EXCEPTION_PROGRAMS_ROOT", str(exception_programs_root()))
    env.setdefault("PLAZA_DB_UPDATE_ROOT", str(plaza_db_update_root()))
    env.setdefault("WEBSITE_BACKEND_ROOT", str(backend_root()))
    # Avoid Windows cp1252 crashes when child scripts print Unicode (e.g. →).
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # A native Python/module crash otherwise leaves only an NTSTATUS exit code.
    # Keep child output unbuffered so the last completed processing checkpoint
    # is preserved in the job log.
    env["PYTHONFAULTHANDLER"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    if require_rds:
        missing_rds = [
            key
            for key in ("RDS_HOST", "RDS_DB_NAME", "RDS_USER", "RDS_PASSWORD")
            if not str(env.get(key) or "").strip()
        ]
        if missing_rds:
            raise RuntimeError(
                "Missing Exempt Query DB settings (need nhit DB for header keywords): "
                + ", ".join(missing_rds)
                + f". Expected in {env_path}"
            )
    return env


def _build_full_exempt_subprocess_env() -> dict[str, str]:
    """Full Exempt: inject editable VRN aliases alongside DB settings."""
    env = _build_job_subprocess_env(require_rds=True)
    _apply_exempt_vrn_normalization_config(env)
    return env


def _apply_exempt_vrn_normalization_config(env: dict[str, str]) -> None:
    """Pass Full Exempt VRN normalization aliases from Website DB to child."""
    env.pop("VRN_NORMALIZATION_GROUPS_JSON", None)
    try:
        from app.services.mapping_config_runtime import (
            exempt_vrn_normalization_groups,
        )

        mapping = exempt_vrn_normalization_groups()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "Could not load Exempt VRN normalization aliases from the Website "
            f"database: {exc}"
        ) from exc

    if mapping is None:
        raise RuntimeError(
            "Exempt VRN normalization mapping is not seeded in the database. "
            "Run `flask --app run:app seed-exempt-vrn-normalization-config` "
            "from Website/backend before starting Full Exempt jobs."
        )
        return
    env["VRN_NORMALIZATION_GROUPS_JSON"] = json.dumps(
        mapping,
        ensure_ascii=False,
    )


def _apply_valid_invalid_header_mapping(env: dict[str, str]) -> None:
    """Pass the editable Valid/Invalid header aliases to its subprocess."""
    env.pop("VALID_INVALID_HEADER_MAPPING_JSON", None)
    try:
        from app.services.mapping_config_runtime import (
            valid_invalid_header_mapping,
        )

        mapping = valid_invalid_header_mapping()
    except Exception:  # noqa: BLE001
        logger.exception(
            "Could not load Valid/Invalid header aliases from the mapping database; "
            "the subprocess will use its bundled defaults."
        )
        return
    if mapping is not None:
        env["VALID_INVALID_HEADER_MAPPING_JSON"] = json.dumps(
            mapping,
            ensure_ascii=False,
        )


def _build_e4_subprocess_env() -> dict[str, str]:
    """Shared env for E4–E15 / analytics job subprocesses."""
    return _build_job_subprocess_env(require_rds=False)


def publish_exception_results_enabled() -> bool:
    """True = upload outputs to S3 and write exception metrics tables."""
    from flask import current_app

    try:
        return bool(current_app.config.get("PUBLISH_EXCEPTION_RESULTS", True))
    except RuntimeError:
        raw = os.getenv("PUBLISH_EXCEPTION_RESULTS", "1")
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _publish_arg() -> str:
    return "1" if publish_exception_results_enabled() else "0"


def _job_output_upload_arg(job: ExceptionJob) -> str:
    """Publish query outputs to the shared audit S3/table path for every job."""
    return _publish_arg()


def _publish_separate_job_outputs(job: ExceptionJob, process_dir: Path) -> int:
    """Upload successful job output files and attach them to the job."""
    from app.services.exception_pipeline_service import find_batch_step_for_job
    is_e4_job = job.program_code == E04_PROGRAM["code"]
    if find_batch_step_for_job(job.job_uuid) is not None and not is_e4_job:
        return 0
    if (
        not publish_exception_results_enabled()
        and job.program_code != MERGE_ALL_COLUMNS_PROGRAM["code"]
    ):
        return 0

    from app.services.exception_job_s3 import upload_bytes

    output_dir = process_dir / "output"
    if not output_dir.is_dir() and not (
        job.program_code == FULL_EXEMPT_PROGRAM["code"]
        and process_dir.is_dir()
    ):
        return 0

    plaza_name = (
        job.plaza.plaza_name
        if job.plaza is not None
        else (job.pipeline_plaza_key or job.plaza_identifier)
    )
    uploaded = 0
    paths: list[Path] = []
    if output_dir.is_dir():
        paths.extend(
            path
            for path in sorted(output_dir.rglob("*"))
            if path.is_file() and not path.name.startswith("~$")
        )

    # Some Full Exempt/annexure scripts place a final workbook outside output/.
    # Never publish input or intermediate files as output.

    final_path: Path | None = None
    if job.program_code == FULL_EXEMPT_PROGRAM["code"]:
        from app.services.exception_pipeline_service import find_full_exempt_final_path

        final_path = find_full_exempt_final_path(
            process_dir,
            str(job.process_name or process_dir.name),
        )
        if final_path is not None:
            paths = [path for path in paths if path.resolve() != final_path.resolve()]
            paths.append(final_path)

    seen_paths: set[str] = set()
    for path in paths:
        if not path.is_file() or path.name.startswith("~$"):
            continue
        resolved = str(path.resolve())
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        suffix = path.suffix.lower()
        content_type = (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            if suffix in {".xlsx", ".xlsm"}
            else "text/csv"
            if suffix == ".csv"
            else "application/octet-stream"
        )
        stored = upload_bytes(
            body=path.read_bytes(),
            plaza_name=str(plaza_name or "unknown"),
            job_uuid=job.job_uuid,
            slot="outputs",
            original_file_name=path.name,
            content_type=content_type,
        )
        db.session.add(
            ExceptionJobFile(
                job_id=job.id,
                slot="output",
                original_file_name=path.name,
                s3_key=stored["s3_key"],
                file_url=stored.get("file_url"),
                file_size_bytes=stored.get("file_size_bytes") or path.stat().st_size,
            )
        )
        if final_path is not None and resolved == str(final_path.resolve()):
            db.session.add(
                ExceptionJobFile(
                    job_id=job.id,
                    slot="full_exempt_final",
                    original_file_name=path.name,
                    s3_key=stored["s3_key"],
                    file_url=stored.get("file_url"),
                    file_size_bytes=(
                        stored.get("file_size_bytes") or path.stat().st_size
                    ),
                )
            )
        uploaded += 1
    db.session.commit()
    return uploaded


def _popen_job(cmd: list[str], *, cwd: str, env: dict[str, str]) -> subprocess.Popen:
    """Start a child without holding a PostgreSQL connection during its run."""
    _release_worker_db_connection()
    kwargs: dict = {
        "cwd": cwd,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        # Job children emit UTF-8 (PYTHONIOENCODING is set in their env).
        # Windows' default text encoding may be cp1252 and can crash the
        # worker when it encounters output bytes outside that code page.
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if os.name != "nt":
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


def _release_worker_db_connection() -> None:
    """End the current ORM transaction before waiting on a long child process."""
    session = db.session()
    # Job attributes are still needed for progress and finalization after the
    # child exits. Retain loaded values while returning the connection to pool.
    session.expire_on_commit = False
    try:
        session.commit()
    except Exception:
        session.rollback()
        raise


def _stream_child_output(job: ExceptionJob, child: subprocess.Popen) -> str:
    """
    Read child stdout line-by-line, keep a combined log, and promote scrape-count
    banners into job.progress_message so the website shows how many vehicles
    need scraping while the job is still running.
    """
    chunks: list[str] = []
    if child.stdout is None:
        child.wait()
        return ""
    for line in child.stdout:
        chunks.append(line)
        stripped = line.strip()
        if not stripped:
            continue
        promote = (
            "VEHICLES TO SCRAPE:" in stripped
            or stripped.startswith("Permit cache hits:")
            or stripped.startswith("Unique VRNs to scrape")
        )
        if promote:
            _save_child_output(job, stripped, limit=500)
    child.wait()
    return "".join(chunks)


def _job_failure_message(combined: str, *, limit: int = 2000) -> str:
    """Prefer the last error block over a mid-traceback tail slice."""
    text = (combined or "").strip()
    if not text:
        return "Job failed with no output"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith("Fatal Python error:"):
            reading_line = ""
            for previous in range(index - 1, -1, -1):
                if lines[previous].startswith("Reading:"):
                    reading_line = lines[previous]
                    break
            fatal_block = "\n".join(lines[index:])
            if reading_line:
                fatal_block = f"{reading_line}\n{fatal_block}"
            return fatal_block[:limit]
        if lines[index].startswith(("RuntimeError:", "ERROR:", "[ERROR]")):
            return "\n".join(lines[index:])[:limit]
    return text[-limit:]


def _save_child_output(job: ExceptionJob, output: str, *, limit: int = 4000) -> Exception | None:
    """Save completed child output without hiding the child's exit status."""
    text = str(output or "").strip()
    if not text:
        return None
    progress = text[-limit:]
    job_id = int(job.id)
    try:
        current_job = db.session.get(ExceptionJob, job_id)
        if current_job is None:
            return None
        current_job.progress_message = progress
        db.session.commit()
        job.progress_message = progress
        return None
    except Exception as exc:  # noqa: BLE001
        try:
            db.session.rollback()
            db.session.remove()
        except Exception:  # noqa: BLE001
            logger.exception("Could not reset the session after output write for job_id=%s", job_id)
        if _is_database_connection_error(exc):
            logger.warning(
                "Could not save completed child output for job_id=%s after a database "
                "disconnect; checking the child exit status: %s",
                job_id,
                exc,
            )
            return None
        logger.exception("Could not save completed child output for job_id=%s", job_id)
        return exc


def _raise_progress_write_error(error: Exception | None, *, label: str) -> None:
    if error is not None:
        raise RuntimeError(f"Could not save {label} output to job progress: {error}") from error


def requeue_interrupted_job(job: ExceptionJob) -> None:
    """Put an interrupted job back on the queue. Does not commit."""
    saved_mode = _read_scrape_mode_from_process_name(job) or "live"
    remember_scrape_mode(job.job_uuid, saved_mode)
    job.status = "queued"
    job.error_message = None
    job.finished_at = None
    job.total_runtime_seconds = None
    job.progress_message = (
        f"[[scrape_mode={saved_mode}]]Queued again after the server restart."
    )


def _mark_job_interrupted(
    job: ExceptionJob,
    *,
    reason: str | None = None,
) -> None:
    saved_mode = _read_scrape_mode_from_process_name(job) or "live"
    remember_scrape_mode(job.job_uuid, saved_mode)
    job.status = "interrupted"
    job.error_message = reason
    job.finished_at = None
    job.total_runtime_seconds = None
    job.progress_message = (
        f"[[scrape_mode={saved_mode}]]"
        + (
            "Database connection was lost while this job was running. "
            "Check any partial output before resuming."
            if reason
            else "Stopped when the server closed. Run this again or remove it."
        )
    )


def _is_database_connection_error(exc: BaseException) -> bool:
    """Identify wrapped DBAPI disconnects, including later rollback errors."""
    pending: list[BaseException] = [exc]
    visited: set[int] = set()
    disconnect_markers = (
        "could not translate host name",
        "no address associated with hostname",
        "temporary failure in name resolution",
        "name or service not known",
        "server closed the connection unexpectedly",
        "connection reset by peer",
        "connection already closed",
        "connection is closed",
        "terminating connection",
        "ssl connection has been closed",
        "could not connect to server",
        "connection refused",
        "connection timed out",
        "eof detected",
    )
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))

        if isinstance(current, DBAPIError) and current.connection_invalidated:
            return True

        message = str(current).casefold()
        if isinstance(current, OperationalError) and any(
            marker in message for marker in disconnect_markers
        ):
            return True
        # PendingRollbackError is only an ORM wrapper, so require its embedded
        # original cause to be a PostgreSQL OperationalError with a disconnect
        # message. A job's own Selenium/ETL "connection" error stays a failure.
        if isinstance(current, PendingRollbackError) and (
            (
                "psycopg2.operationalerror" in message
                or "sqlalchemy.exc.operationalerror" in message
            )
            and any(marker in message for marker in disconnect_markers)
        ):
            return True

        module = current.__class__.__module__.casefold()
        class_name = current.__class__.__name__.casefold()
        if (
            module.startswith("psycopg2")
            and class_name in {"operationalerror", "interfaceerror"}
            and any(marker in message for marker in disconnect_markers)
        ):
            return True

        for linked in (
            getattr(current, "__cause__", None),
            getattr(current, "__context__", None),
            getattr(current, "orig", None),
            getattr(current, "_rollback_exception", None),
        ):
            if isinstance(linked, BaseException):
                pending.append(linked)
    return False


def _persist_worker_db_failure(job_id: int, reason: str) -> bool:
    """Reconnect and mark an active job interrupted, including its pipeline."""
    from app.models.exception_pipeline import (
        ExceptionPipelineBatch,
        ExceptionPipelineBatchStep,
    )

    db.session.rollback()
    db.session.remove()
    job = db.session.get(ExceptionJob, job_id)
    if job is None or job.status not in {"running", "queued"}:
        return True

    step = ExceptionPipelineBatchStep.query.filter_by(
        child_job_uuid=job.job_uuid
    ).first()
    batch = step.batch if step is not None else None
    if batch is None:
        batch = ExceptionPipelineBatch.query.filter_by(
            analytics_job_uuid=job.job_uuid
        ).first()

    _mark_job_interrupted(job, reason=reason)
    if batch is not None and str(batch.status or "") not in {
        "cancelled",
        "failed",
        "succeeded",
    }:
        batch.status = "interrupted"
        batch.error_message = reason
        batch.finished_at = None
        batch.progress_message = (
            "Paused because the database connection was lost. "
            "Check partial outputs before resuming."
        )
        # Pause this child and queued siblings so another step cannot start
        # after a job lost its database connection. Sibling jobs already
        # executing keep their running state; they still have a live worker
        # and must not be queued a second time.
        for batch_step in batch.steps:
            if batch_step.status != "queued" and not (
                batch_step.status == "running"
                and batch_step.child_job_uuid == job.job_uuid
            ):
                continue
            batch_step.status = "interrupted"
            batch_step.error_message = reason
            if batch_step.child_job_uuid:
                child_job = ExceptionJob.query.filter_by(
                    job_uuid=batch_step.child_job_uuid
                ).first()
                if child_job is not None and child_job.status in {
                    "running",
                    "queued",
                }:
                    _mark_job_interrupted(child_job, reason=reason)
        if batch.analytics_job_uuid:
            analytics_job = ExceptionJob.query.filter_by(
                job_uuid=batch.analytics_job_uuid
            ).first()
            if analytics_job is not None and (
                analytics_job.status == "queued"
                or analytics_job.job_uuid == job.job_uuid
            ):
                _mark_job_interrupted(analytics_job, reason=reason)

    db.session.commit()
    try:
        folder = local_job_workspace(job)
        if folder is not None and folder.is_dir():
            write_job_retention_stamp(
                folder,
                job_uuid=job.job_uuid,
                process_name=job.process_name or folder.name,
                status="interrupted",
                started_at=job.started_at,
                finished_at=None,
            )
    except Exception:  # noqa: BLE001
        logger.exception(
            "Could not retain local files for interrupted job_id=%s", job_id
        )
    return True


def _recover_worker_db_failure(job_id: int, reason: str, *, attempts: int = 3) -> bool:
    """Try to persist a disconnect recovery; return False if DB is still down."""
    for attempt in range(max(1, attempts)):
        try:
            return _persist_worker_db_failure(job_id, reason)
        except Exception:  # noqa: BLE001
            db.session.rollback()
            db.session.remove()
            if attempt + 1 >= attempts:
                logger.exception(
                    "Could not mark job_id=%s interrupted after database disconnect",
                    job_id,
                )
                return False
            time.sleep(0.5 * (attempt + 1))
    return False


def _persist_worker_failed_status(job_id: int, failure_message: str) -> bool:
    """Persist a known program failure on a fresh session after a DB error."""
    from app.models.exception_pipeline import (
        ExceptionPipelineBatch,
        ExceptionPipelineBatchStep,
    )
    from app.services.exception_pipeline_service import (
        on_analytics_job_finished,
        on_pipeline_child_finished,
    )

    db.session.rollback()
    db.session.remove()
    job = db.session.get(ExceptionJob, job_id)
    if job is None:
        return True

    if job.status in {"running", "queued", "interrupted", "succeeded"}:
        job.status = "failed"
        job.error_message = failure_message
        job.progress_message = "Failed."
        job.finished_at = _utc_now()
    elif job.status != "failed":
        return True
    job.update_total_runtime()

    step = ExceptionPipelineBatchStep.query.filter_by(
        child_job_uuid=job.job_uuid
    ).first()
    batch = step.batch if step is not None else None
    if batch is not None:
        # The normal pipeline callback also advances or fails the parent batch.
        on_pipeline_child_finished(job)
    else:
        batch = ExceptionPipelineBatch.query.filter_by(
            analytics_job_uuid=job.job_uuid
        ).first()
        if batch is not None:
            on_analytics_job_finished(job)
        else:
            db.session.commit()

    try:
        folder = local_job_workspace(job)
        if folder is not None and folder.is_dir():
            write_job_retention_stamp(
                folder,
                job_uuid=job.job_uuid,
                process_name=job.process_name or folder.name,
                status="failed",
                started_at=job.started_at,
                finished_at=job.finished_at or _utc_now(),
            )
    except Exception:  # noqa: BLE001
        logger.exception("Could not retain failed job_id=%s files", job_id)
    return True


def _schedule_worker_failed_status_recovery(
    job_id: int,
    failure_message: str,
) -> None:
    """Retry persisting a genuine failure without changing it to interrupted."""
    with _pending_db_failure_lock:
        _pending_job_failures[job_id] = (
            failure_message,
            time.monotonic() + _DB_FAILURE_RECOVERY_RETRY_SEC,
        )
        # A concrete processing failure takes precedence over generic DB-loss
        # recovery for this same worker thread.
        _pending_db_failures.pop(job_id, None)

    for attempt in range(3):
        try:
            if _persist_worker_failed_status(job_id, failure_message):
                with _pending_db_failure_lock:
                    _pending_job_failures.pop(job_id, None)
                return
        except Exception:  # noqa: BLE001
            db.session.rollback()
            db.session.remove()
            if attempt >= 2:
                logger.exception(
                    "Could not persist genuine failure for job_id=%s; "
                    "will retry from worker loop",
                    job_id,
                )
                with _pending_db_failure_lock:
                    _pending_job_failures[job_id] = (
                        failure_message,
                        time.monotonic() + _DB_FAILURE_RECOVERY_RETRY_SEC,
                    )
            else:
                time.sleep(0.5 * (attempt + 1))


def _retry_pending_worker_failed_statuses() -> None:
    now = time.monotonic()
    with _pending_db_failure_lock:
        due = [
            (job_id, message)
            for job_id, (message, retry_at) in _pending_job_failures.items()
            if retry_at <= now
        ]
        for job_id, (message, _) in due:
            _pending_job_failures[job_id] = (
                message,
                now + _DB_FAILURE_RECOVERY_RETRY_SEC,
            )
    for job_id, message in due:
        try:
            if _persist_worker_failed_status(job_id, message):
                with _pending_db_failure_lock:
                    _pending_job_failures.pop(job_id, None)
        except Exception:  # noqa: BLE001
            db.session.rollback()
            db.session.remove()
            logger.exception(
                "Could not yet persist genuine failure for job_id=%s", job_id
            )


def _schedule_worker_db_failure_recovery(job_id: int, exc: BaseException) -> None:
    with _pending_db_failure_lock:
        pending_failure = _pending_job_failures.get(job_id)
    if pending_failure is not None:
        _schedule_worker_failed_status_recovery(job_id, pending_failure[0])
        return

    detail = str(exc).strip() or exc.__class__.__name__
    reason = (
        "Database connection was lost while the worker was processing this job: "
        f"{detail[:1500]}"
    )
    with _pending_db_failure_lock:
        _pending_db_failures[job_id] = (
            reason,
            time.monotonic() + _DB_FAILURE_RECOVERY_RETRY_SEC,
        )
    if _recover_worker_db_failure(job_id, reason):
        with _pending_db_failure_lock:
            _pending_db_failures.pop(job_id, None)


def _retry_pending_worker_db_failures() -> None:
    now = time.monotonic()
    with _pending_db_failure_lock:
        due = [
            (job_id, reason)
            for job_id, (reason, retry_at) in _pending_db_failures.items()
            if retry_at <= now
        ]
        for job_id, (reason, _) in due:
            _pending_db_failures[job_id] = (
                reason,
                now + _DB_FAILURE_RECOVERY_RETRY_SEC,
            )
    for job_id, reason in due:
        if _recover_worker_db_failure(job_id, reason, attempts=1):
            with _pending_db_failure_lock:
                _pending_db_failures.pop(job_id, None)


def recover_orphaned_running_jobs() -> int:
    """
    Jobs left 'running' after a restart have no process left.

    Do not queue them again. Mark them interrupted so the user can run or
    remove them. A File Upload batch in that state is paused the same way,
    including its other queued steps, so the rest of the run does not start
    on its own.
    """
    from app.models.exception_pipeline import (
        ExceptionPipelineBatch,
        ExceptionPipelineBatchStep,
    )

    stuck = ExceptionJob.query.filter_by(status="running").all()
    if not stuck:
        return 0
    interrupted = 0
    cancelled = 0
    now = _utc_now()
    paused_batch_ids: set[int] = set()
    for job in stuck:
        parent_batch = None
        step = ExceptionPipelineBatchStep.query.filter_by(
            child_job_uuid=job.job_uuid
        ).first()
        if step is not None:
            parent_batch = step.batch
        if parent_batch is None:
            parent_batch = ExceptionPipelineBatch.query.filter_by(
                analytics_job_uuid=job.job_uuid
            ).first()

        if parent_batch is not None and str(parent_batch.status or "") in {
            "cancelled",
            "failed",
            "succeeded",
        }:
            job.status = "cancelled"
            job.error_message = (
                f"Stopped — parent batch already {parent_batch.status}."
            )
            job.progress_message = "Cancelled on restart (batch no longer active)."
            job.finished_at = now
            cancelled += 1
            continue

        if parent_batch is not None:
            paused_batch_ids.add(parent_batch.id)
            continue

        _mark_job_interrupted(job)
        interrupted += 1

    if paused_batch_ids:
        batches = ExceptionPipelineBatch.query.filter(
            ExceptionPipelineBatch.id.in_(paused_batch_ids)
        ).all()
        for batch in batches:
            if str(batch.status or "") in {"cancelled", "failed", "succeeded"}:
                continue
            batch.status = "interrupted"
            batch.error_message = None
            batch.finished_at = None
            batch.progress_message = (
                "Stopped when the server closed. Run this process again or remove it."
            )
            for step in batch.steps:
                if step.status not in {"running", "queued"}:
                    continue
                step.status = "interrupted"
                step.error_message = None
                if not step.child_job_uuid:
                    continue
                child = ExceptionJob.query.filter_by(
                    job_uuid=step.child_job_uuid
                ).first()
                if child is not None and child.status in {"running", "queued"}:
                    _mark_job_interrupted(child)
                    interrupted += 1
            if batch.analytics_job_uuid:
                analytics = ExceptionJob.query.filter_by(
                    job_uuid=batch.analytics_job_uuid
                ).first()
                if analytics is not None and analytics.status in {"running", "queued"}:
                    _mark_job_interrupted(analytics)
                    interrupted += 1

    db.session.commit()
    if cancelled:
        logger.info(
            "Cancelled %s orphaned job(s) tied to finished batches", cancelled
        )
    if interrupted:
        logger.info(
            "Marked %s job(s) interrupted after restart (not auto-started)",
            interrupted,
        )
    return interrupted


def _maybe_cleanup_staging() -> None:
    global _last_staging_cleanup_at
    now = time.time()
    if now - _last_staging_cleanup_at < _STAGING_CLEANUP_INTERVAL_SEC:
        return
    _last_staging_cleanup_at = now
    try:
        n = cleanup_expired_staging_outputs()
        if n:
            logger.info("Staging cleanup removed %s file(s)", n)
    except Exception:  # noqa: BLE001
        logger.exception("Staging output cleanup failed")


def _maybe_cleanup_expired_jobs() -> None:
    """Delete exception jobs older than 7 days (outputs kept). Runs every 12h."""
    global _last_job_cleanup_at
    now = time.time()
    if now - _last_job_cleanup_at < _JOB_CLEANUP_INTERVAL_SEC:
        return
    _last_job_cleanup_at = now
    try:
        # Inspect the DB process_name/start time before old failed/stale job rows
        # are deleted, so their matching local workspaces can be purged too.
        local_n = cleanup_expired_local_job_folders()
        if local_n:
            logger.info("Expired local job cleanup removed %s folder(s)", local_n)
        n = cleanup_expired_exception_jobs()
        if n:
            logger.info("Expired job cleanup removed %s job(s)", n)
        successful_inputs = cleanup_expired_successful_job_inputs()
        if successful_inputs["files"]:
            logger.info(
                "Expired successful-job input cleanup removed %s attachment(s) "
                "and %s S3 object(s)",
                successful_inputs["files"],
                successful_inputs["s3_objects"],
            )
        monthly_n = cleanup_expired_monthly_inputs()
        if monthly_n:
            logger.info("Monthly input cleanup removed %s file(s)", monthly_n)
    except Exception:  # noqa: BLE001
        logger.exception("Expired exception job cleanup failed")


def _maybe_cleanup_ihmcl_scrape_cache() -> None:
    global _last_ihmcl_cache_cleanup_at
    now = time.time()
    if now - _last_ihmcl_cache_cleanup_at < _JOB_CLEANUP_INTERVAL_SEC:
        return
    _last_ihmcl_cache_cleanup_at = now
    try:
        removed = cleanup_expired_ihmcl_scrape_cache()
        cutoff = datetime.now(timezone.utc) - timedelta(
            days=IHMCL_SCRAPE_CACHE_RETENTION_DAYS
        )
        expired_rows = (
            ExceptionJobFile.query.filter(
                ExceptionJobFile.slot == "output",
                ExceptionJobFile.original_file_name.like(
                    "invalid_lookup_ihmcl_%"
                ),
                ExceptionJobFile.created_at < cutoff,
            )
            .with_entities(ExceptionJobFile.id, ExceptionJobFile.s3_key)
            .all()
        )
        expired_cache_ids = [
            row[0]
            for row in IhmclScrapeCacheFile.query.filter(
                IhmclScrapeCacheFile.created_at < cutoff
            )
            .with_entities(IhmclScrapeCacheFile.id)
            .all()
        ]
        db.session.commit()
        if expired_rows:
            delete_keys([row[1] for row in expired_rows if row[1]])
        if expired_rows:
            output_ids = [row[0] for row in expired_rows]
            ExceptionJobFile.query.filter(
                ExceptionJobFile.id.in_(output_ids)
            ).delete(synchronize_session=False)
        if expired_cache_ids:
            IhmclScrapeCacheFile.query.filter(
                IhmclScrapeCacheFile.id.in_(expired_cache_ids)
            ).delete(synchronize_session=False)
        if expired_rows or expired_cache_ids:
            db.session.commit()
        if removed or expired_rows or expired_cache_ids:
            logger.info(
                "IHMCL scrape retention removed %s shared object(s) and "
                "%s job output(s) and %s cache record(s)",
                removed,
                len(expired_rows),
                len(expired_cache_ids),
            )
    except Exception:  # noqa: BLE001
        db.session.rollback()
        logger.exception("IHMCL scrape cache cleanup failed")


def _maybe_cleanup_permit_scrape_cache() -> None:
    global _last_permit_cache_cleanup_at
    now = time.time()
    if now - _last_permit_cache_cleanup_at < _JOB_CLEANUP_INTERVAL_SEC:
        return
    _last_permit_cache_cleanup_at = now

    removed_objects = 0
    removed_rows = 0
    try:
        removed_objects = cleanup_expired_permit_scrape_cache()
    except Exception:  # noqa: BLE001
        logger.exception("Expired permit S3 cache cleanup failed")

    try:
        programs_root = e6_program_root().parent
        if str(programs_root) not in sys.path:
            sys.path.insert(0, str(programs_root))
        from common.permit_scrape_store import cleanup_expired_permits

        removed_rows = cleanup_expired_permits(
            retention_days=PERMIT_SCRAPE_CACHE_RETENTION_DAYS
        )
    except Exception:  # noqa: BLE001
        logger.exception("Expired permit database cache cleanup failed")

    if removed_objects or removed_rows:
        logger.info(
            "Permit scrape retention removed %s shared object(s) and %s database row(s)",
            removed_objects,
            removed_rows,
        )


def _download_recent_ihmcl_scrape_cache_unlocked(
    dest_dir: Path,
    *,
    progress_callback=None,
) -> int:
    """Stage shared cache entries and recent legacy E05 output files locally."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    cache_objects = list_ihmcl_scrape_cache_objects()
    if progress_callback is not None:
        progress_callback(
            f"found {len(cache_objects):,} shared IHMCL cache file(s); "
            "indexing them"
        )
    _track_ihmcl_scrape_cache_objects(cache_objects)
    for index, item in enumerate(cache_objects):
        key = str(item.get("Key") or "")
        if not key:
            continue
        filename = shorten_local_filename(
            f"shared_{index:06d}_{Path(key).name}"
        )
        if progress_callback is not None:
            progress_callback(
                f"shared IHMCL cache {index + 1}/{len(cache_objects)}: {filename}"
            )
        download_to_path(key, dest_dir / filename)
        count += 1

    cutoff = datetime.now(timezone.utc) - timedelta(
        days=IHMCL_SCRAPE_CACHE_RETENTION_DAYS
    )
    legacy_rows = (
        ExceptionJobFile.query.filter(
            ExceptionJobFile.slot == "output",
            ExceptionJobFile.original_file_name.like("invalid_lookup_ihmcl_%"),
            ExceptionJobFile.created_at >= cutoff,
            ~ExceptionJobFile.s3_key.startswith("local:"),
        )
        .order_by(ExceptionJobFile.created_at.asc(), ExceptionJobFile.id.asc())
        .with_entities(
            ExceptionJobFile.id,
            ExceptionJobFile.original_file_name,
            ExceptionJobFile.s3_key,
            ExceptionJobFile.created_at,
        )
        .all()
    )
    aggregate_row = (
        IhmclScrapeCacheFile.query.filter(
            IhmclScrapeCacheFile.original_file_name.like(
                "%_ihmcl_scrape_aggregate.csv"
            )
        )
        .order_by(IhmclScrapeCacheFile.created_at.desc())
        .first()
    )
    if aggregate_row is not None:
        aggregate_at = aggregate_row.created_at
        if aggregate_at.tzinfo is None:
            aggregate_at = aggregate_at.replace(tzinfo=timezone.utc)
        legacy_rows = [row for row in legacy_rows if row.created_at > aggregate_at]
    # End the read transaction before downloading these potentially large files.
    db.session.commit()
    if progress_callback is not None:
        progress_callback(
            f"found {len(legacy_rows):,} legacy IHMCL output file(s); staging them"
        )
    for index, row in enumerate(legacy_rows, start=1):
        created_at = row.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        filename = shorten_local_filename(
            f"job_{created_at.strftime('%Y%m%d%H%M%S')}_{row.id}_"
            f"{row.original_file_name}"
        )
        if progress_callback is not None:
            progress_callback(
                f"legacy IHMCL output {index}/{len(legacy_rows)}: {filename}"
            )
        download_to_path(row.s3_key, dest_dir / filename)
        count += 1
    logger.info("Staged %s recent IHMCL scrape cache file(s)", count)
    return count


@contextmanager
def _ihmcl_cache_maintenance_lock(*, blocking: bool):
    """Coordinate cache compaction with E05 cache staging across app servers."""
    connection = db.engine.connect()
    try:
        if blocking:
            connection.execute(
                text("SELECT pg_advisory_lock(CAST(:lock_key AS BIGINT))"),
                {"lock_key": _IHMCL_CACHE_MAINTENANCE_LOCK_KEY},
            )
            acquired = True
        else:
            acquired = bool(
                connection.execute(
                    text("SELECT pg_try_advisory_lock(CAST(:lock_key AS BIGINT))"),
                    {"lock_key": _IHMCL_CACHE_MAINTENANCE_LOCK_KEY},
                ).scalar()
            )
        yield connection if acquired else None
    finally:
        try:
            if "acquired" in locals() and acquired:
                connection.execute(
                    text("SELECT pg_advisory_unlock(CAST(:lock_key AS BIGINT))"),
                    {"lock_key": _IHMCL_CACHE_MAINTENANCE_LOCK_KEY},
                )
        finally:
            connection.close()


def _download_recent_ihmcl_scrape_cache(
    dest_dir: Path,
    *,
    progress_callback=None,
) -> int:
    # Compaction may delete old cache deltas only after an aggregate is safely
    # uploaded. Keep the source list stable while E05 is downloading it.
    with _ihmcl_cache_maintenance_lock(blocking=True):
        return _download_recent_ihmcl_scrape_cache_unlocked(
            dest_dir,
            progress_callback=progress_callback,
        )


def _compact_ihmcl_scrape_cache_once() -> bool:
    """Replace accumulated IHMCL cache deltas with one verified CSV aggregate."""
    import pandas as pd

    from app.services.exception_job_s3 import bucket_name, s3_client

    with _ihmcl_cache_maintenance_lock(blocking=False) as lock_connection:
        if lock_connection is None:
            logger.info("Skipped IHMCL cache compaction; another server holds the maintenance lock")
            return False

        source_objects = list_ihmcl_scrape_cache_objects()
        aggregate_objects = [
            item
            for item in source_objects
            if Path(str(item.get("Key") or "")).name.endswith(
                "_ihmcl_scrape_aggregate.csv"
            )
        ]
        previous_aggregate_at = (
            max(item["LastModified"] for item in aggregate_objects)
            if aggregate_objects
            else None
        )
        cutoff = datetime.now(timezone.utc) - timedelta(
            days=IHMCL_SCRAPE_CACHE_RETENTION_DAYS
        )
        legacy_query = ExceptionJobFile.query.filter(
            ExceptionJobFile.slot == "output",
            ExceptionJobFile.original_file_name.like("invalid_lookup_ihmcl_%"),
            ExceptionJobFile.created_at >= cutoff,
            ~ExceptionJobFile.s3_key.startswith("local:"),
        )
        if previous_aggregate_at is not None:
            legacy_query = legacy_query.filter(
                ExceptionJobFile.created_at > previous_aggregate_at
            )
        legacy_rows = (
            legacy_query.order_by(
                ExceptionJobFile.created_at.asc(),
                ExceptionJobFile.id.asc(),
            )
            .with_entities(
                ExceptionJobFile.id,
                ExceptionJobFile.original_file_name,
                ExceptionJobFile.s3_key,
                ExceptionJobFile.created_at,
            )
            .all()
        )
        db.session.commit()

        if not source_objects and not legacy_rows:
            logger.info("IHMCL cache compaction found no recent scrape data")
            return True

        # Preserve E05's existing first-match behavior. Its staged `job_*`
        # files sort before `shared_*` cache files, so process newer legacy
        # output sources first, followed by the shared cache in chronological order.
        sources: list[tuple[str, str, datetime]] = []
        for row in legacy_rows:
            created_at = row.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            sources.append((row.s3_key, row.original_file_name, created_at))
        for item in source_objects:
            key = str(item.get("Key") or "").strip()
            if not key:
                continue
            modified = item.get("LastModified") or _utc_now()
            if modified.tzinfo is None:
                modified = modified.replace(tzinfo=timezone.utc)
            sources.append((key, Path(key).name, modified))

        def normalize_header(value) -> str:
            return re.sub(r"[^a-z0-9]", "", str(value or "").lower())
        vehicle_aliases = {
            normalize_header(value)
            for value in (
                "Vehicle Number",
                "Veh Reg No.",
                "Veh Reg No",
                "Licence Plate No",
                "Vehicle Reg No",
                "Vehicle Registration Number",
                "VRN",
            )
        }
        mapper_aliases = {
            normalize_header(value)
            for value in (
                "Mapper Vehicle Class",
                "IHMCL Mapper Vehicle Class",
                "Mapper Class",
                "Mapper VC",
            )
        }

        # E05 uses the first cached row for a normalized vehicle key. Carry
        # only those two fields plus a per-row scrape timestamp for the
        # configured 180-day validity window.
        first_by_vehicle: dict[str, tuple[str, str, str]] = {}
        local_work_root = Path(__file__).resolve().parents[2] / "var"
        local_work_root.mkdir(parents=True, exist_ok=True)
        temp_dir = local_work_root / "ihmcl-cache-compaction-work"
        temp_dir.mkdir(parents=True, exist_ok=True)
        for old_work_file in temp_dir.iterdir():
            if old_work_file.is_file():
                old_work_file.unlink(missing_ok=True)
        with nullcontext(str(temp_dir)) as temp_name:
            temp_dir = Path(temp_name)
            staged_sources: list[tuple[str, str, datetime, Path]] = []
            for index, (key, original_name, file_created_at) in enumerate(sources):
                suffix = Path(original_name).suffix.lower()
                if suffix not in {".csv", ".xlsx", ".xls", ".xlsm"}:
                    logger.warning("Skipping unsupported IHMCL cache object %s", key)
                    continue
                local_path = temp_dir / shorten_local_filename(
                    f"source_{index:06d}{suffix}"
                )
                staged_sources.append((key, original_name, file_created_at, local_path))

            def download_source(source) -> None:
                source_key, _name, _created_at, source_path = source
                download_to_path(source_key, source_path)

            with ThreadPoolExecutor(
                max_workers=min(16, max(1, len(staged_sources))),
                thread_name_prefix="ihmcl-compact-download",
            ) as download_pool:
                download_tasks = [
                    download_pool.submit(download_source, source)
                    for source in staged_sources
                ]
                for future in download_tasks:
                    future.result()

            for key, original_name, file_created_at, local_path in staged_sources:
                suffix = Path(original_name).suffix.lower()
                if suffix == ".csv":
                    frame = pd.read_csv(
                        local_path,
                        dtype=str,
                        keep_default_na=False,
                        low_memory=False,
                    )
                else:
                    frame = pd.read_excel(local_path, dtype=str)
                columns_by_key = {
                    normalize_header(column): column
                    for column in frame.columns
                    if normalize_header(column)
                }
                vehicle_col = next(
                    (
                        columns_by_key[name]
                        for name in vehicle_aliases
                        if name in columns_by_key
                    ),
                    None,
                )
                mapper_col = next(
                    (
                        columns_by_key[name]
                        for name in mapper_aliases
                        if name in columns_by_key
                    ),
                    None,
                )
                if vehicle_col is None or mapper_col is None:
                    raise RuntimeError(
                        f"IHMCL cache source {original_name!r} is missing required "
                        f"vehicle or mapper-class columns; found {list(frame.columns)!r}"
                    )
                timestamp_col = columns_by_key.get("cachecreatedat")
                values = frame[
                    [vehicle_col, mapper_col]
                    + ([timestamp_col] if timestamp_col else [])
                ]
                for row in values.itertuples(index=False, name=None):
                    vehicle_raw = row[0]
                    if pd.isna(vehicle_raw):
                        continue
                    vehicle = str(vehicle_raw).strip()
                    vehicle_key = re.sub(r"[^A-Z0-9]", "", vehicle.upper())
                    if (
                        not vehicle_key
                        or vehicle_key in {"NAN", "NONE", "NAT"}
                        or vehicle_key in first_by_vehicle
                    ):
                        continue
                    mapper_raw = row[1]
                    mapper_class = (
                        ""
                        if pd.isna(mapper_raw)
                        else str(mapper_raw).strip()
                    )
                    raw_timestamp = row[2] if timestamp_col else file_created_at
                    try:
                        scraped_at = pd.to_datetime(
                            raw_timestamp,
                            utc=True,
                            errors="coerce",
                        )
                    except (TypeError, ValueError):
                        scraped_at = pd.NaT
                    if pd.isna(scraped_at):
                        scraped_at = pd.Timestamp(file_created_at)
                    if scraped_at.to_pydatetime() < cutoff:
                        continue
                    first_by_vehicle[vehicle_key] = (
                        vehicle,
                        mapper_class,
                        scraped_at.isoformat(),
                    )

            aggregate_path = temp_dir / "ihmcl_scrape_aggregate.csv"
            pd.DataFrame(
                [
                    {
                        "Vehicle Number": vehicle,
                        "Mapper Vehicle Class": mapper_class,
                        "cache_created_at": scraped_at,
                    }
                    for vehicle, mapper_class, scraped_at in first_by_vehicle.values()
                ],
                columns=["Vehicle Number", "Mapper Vehicle Class", "cache_created_at"],
            ).to_csv(aggregate_path, index=False, encoding="utf-8-sig")

            stored = upload_ihmcl_scrape_cache(
                body=aggregate_path.read_bytes(),
                original_file_name="ihmcl_scrape_aggregate.csv",
            )
            aggregate_key = str(stored["s3_key"])
            client = s3_client()
            check = client.head_object(Bucket=bucket_name(), Key=aggregate_key)
            if int(check.get("ContentLength", -1)) != aggregate_path.stat().st_size:
                raise RuntimeError("Uploaded IHMCL aggregate size verification failed")
            for work_file in temp_dir.iterdir():
                if work_file.is_file():
                    work_file.unlink(missing_ok=True)

        aggregate_created_at = _utc_now()
        _track_ihmcl_scrape_cache_objects(
            [
                {
                    "Key": aggregate_key,
                    "Size": stored.get("file_size_bytes"),
                    "LastModified": aggregate_created_at,
                }
            ]
        )

        snapshot_keys = {
            str(item.get("Key") or "").strip()
            for item in source_objects
            if str(item.get("Key") or "").strip()
        }
        old_rows = IhmclScrapeCacheFile.query.all()
        stale_ids = [
            row.id
            for row in old_rows
            if row.s3_key != aggregate_key
            and (
                row.s3_key in snapshot_keys
                or row.created_at <= aggregate_created_at
            )
        ]
        if stale_ids:
            IhmclScrapeCacheFile.query.filter(
                IhmclScrapeCacheFile.id.in_(stale_ids)
            ).delete(synchronize_session=False)
            db.session.commit()

        delete_after_commit = [key for key in snapshot_keys if key != aggregate_key]
        if delete_after_commit:
            try:
                delete_keys(delete_after_commit)
            except Exception:  # noqa: BLE001 - aggregate/index are already safe
                logger.exception(
                    "IHMCL aggregate is active, but %s superseded S3 object(s) "
                    "could not be deleted; cache listing will ignore older deltas",
                    len(delete_after_commit),
                )
        logger.info(
            "Compacted IHMCL cache into one aggregate: vehicles=%s, sources=%s, "
            "bytes=%s, removed=%s",
            len(first_by_vehicle),
            len(sources),
            stored.get("file_size_bytes"),
            len(delete_after_commit),
        )
        return True


def _download_recent_permit_scrape_cache(dest_dir: Path) -> int:
    """Stage shared permit cache entries for E06."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    for index, item in enumerate(list_permit_scrape_cache_objects()):
        key = str(item.get("Key") or "")
        if not key:
            continue
        filename = shorten_local_filename(
            f"shared_{index:06d}_{Path(key).name}"
        )
        download_to_path(key, dest_dir / filename)
        count += 1
    logger.info("Staged %s recent permit scrape cache file(s)", count)
    return count


def _track_ihmcl_scrape_cache_objects(
    objects: list[dict], *, source_job_uuid: str | None = None
) -> None:
    """Index shared IHMCL cache objects in the DB; also backfill older S3 files."""
    values = []
    for item in objects:
        key = str(item.get("Key") or "").strip()
        if not key:
            continue
        created_at = item.get("LastModified") or _utc_now()
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        values.append(
            {
                "source_job_uuid": source_job_uuid,
                "original_file_name": Path(key).name,
                "s3_key": key,
                "file_size_bytes": item.get("Size"),
                "created_at": created_at,
            }
        )
    if not values:
        return

    for attempt in range(1, 4):
        try:
            statement = pg_insert(IhmclScrapeCacheFile).values(values)
            statement = statement.on_conflict_do_nothing(
                index_elements=[IhmclScrapeCacheFile.s3_key]
            )
            db.session.execute(statement)
            db.session.commit()
            return
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            db.session.remove()
            if not _is_database_connection_error(exc) or attempt >= 3:
                raise
            logger.warning(
                "Database connection lost while indexing IHMCL cache files; "
                "retry %s/2: %s",
                attempt,
                exc,
            )
            time.sleep(attempt)


def _publish_new_ihmcl_scrape_cache(
    output_dir: Path, job: ExceptionJob
) -> int:
    """Persist newly scraped/uploaded IHMCL cache deltas in shared S3."""
    if not output_dir.is_dir():
        return 0
    paths = sorted(output_dir.glob("invalid_lookup_ihmcl_*.xlsx"))
    for path in paths:
        with _ihmcl_cache_maintenance_lock(blocking=True):
            stored = upload_ihmcl_scrape_cache(
                body=path.read_bytes(),
                original_file_name=path.name,
            )
            _track_ihmcl_scrape_cache_objects(
                [
                    {
                        "Key": stored["s3_key"],
                        "Size": stored.get("file_size_bytes"),
                        "LastModified": _utc_now(),
                    }
                ],
                source_job_uuid=str(job.job_uuid),
            )
        logger.info("Published IHMCL cache delta to S3: %s", stored["s3_key"])
    return len(paths)


class _IhmclScrapeCacheCheckpointPublisher:
    """Publish completed Selenium lookups while E05 browser sessions continue."""

    def __init__(
        self,
        cache_dir: Path,
        job_uuid: str,
        app,
        *,
        interval_seconds: int = 300,
        sessions_dir: Path | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.sessions_dir = (
            Path(sessions_dir) if sessions_dir else self.cache_dir / "sessions"
        )
        self.job_uuid = str(job_uuid)
        self.app = app
        self.interval_seconds = max(60, int(interval_seconds))
        self.poll_seconds = min(30, max(5, self.interval_seconds // 5))
        self.stop_event = threading.Event()
        self.scan_lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.last_checkpoint_at: dict[str, float] = {}
        self.seen_rows: dict[str, set[str]] = {}
        self.all_seen_rows: set[str] = set()
        self.pending: dict[str, tuple[Path, set[str]]] = {}

    @staticmethod
    def _row_hash(values: tuple) -> str:
        normalized = [
            "" if value is None else str(value).strip()
            for value in values
        ]
        payload = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def start(self) -> None:
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.thread = threading.Thread(
            target=self._run,
            name=f"ihmcl-checkpoint-{self.job_uuid[:8]}",
            daemon=True,
        )
        self.thread.start()
        logger.info(
            "Started IHMCL checkpoint publisher for job %s; interval=%ss",
            self.job_uuid,
            self.interval_seconds,
        )

    def _run(self) -> None:
        while not self.stop_event.wait(self.poll_seconds):
            try:
                with self.app.app_context():
                    with self.scan_lock:
                        self._scan(force=False)
            except Exception:  # noqa: BLE001 - never disrupt browser scraping
                logger.exception(
                    "IHMCL checkpoint scan failed for job %s; scraping continues",
                    self.job_uuid,
                )

    def _publish_pending(self, session_key: str) -> bool:
        pending = self.pending.get(session_key)
        if pending is None:
            return True
        path, row_hashes = pending
        if not path.is_file():
            self.pending.pop(session_key, None)
            return True
        try:
            with _ihmcl_cache_maintenance_lock(blocking=True):
                stored = upload_ihmcl_scrape_cache(
                    body=path.read_bytes(),
                    original_file_name=path.name,
                )
                _track_ihmcl_scrape_cache_objects(
                    [
                        {
                            "Key": stored["s3_key"],
                            "Size": stored.get("file_size_bytes"),
                            "LastModified": _utc_now(),
                        }
                    ],
                    source_job_uuid=self.job_uuid,
                )
        except Exception:  # noqa: BLE001 - retry this checkpoint on next scan
            logger.exception(
                "Could not upload IHMCL checkpoint for job %s from %s; "
                "will retry without interrupting scraping",
                self.job_uuid,
                path,
            )
            return False

        published_path = path.with_name(f"ihmcl_checkpoint_published_{path.name}")
        try:
            path.replace(published_path)
        except OSError:
            # S3 already holds the checkpoint. Continue and index it even if the
            # local rename fails; the final E05 delta remains a second safety net.
            published_path = path
            logger.warning("Could not rename published checkpoint file %s", path)

        self.seen_rows.setdefault(session_key, set()).update(row_hashes)
        self.all_seen_rows.update(row_hashes)
        self.pending.pop(session_key, None)
        logger.info(
            "Checkpointed %s IHMCL result row(s) for job %s to %s",
            len(row_hashes),
            self.job_uuid,
            stored["s3_key"],
        )
        return True

    def _scan(self, *, force: bool) -> None:
        if not self.sessions_dir.is_dir():
            return
        try:
            import pandas as pd
        except Exception:  # noqa: BLE001
            logger.exception("Pandas unavailable for IHMCL cache checkpoints")
            return

        now = time.monotonic()
        for output_path in sorted(self.sessions_dir.rglob("output.xlsx")):
            session_key = str(output_path.parent.resolve())
            if not self._publish_pending(session_key):
                continue
            last = self.last_checkpoint_at.setdefault(session_key, now)
            if not force and now - last < self.interval_seconds:
                continue
            try:
                frame = pd.read_excel(output_path, dtype=object)
            except Exception:  # noqa: BLE001 - file may be mid-write; retry later
                logger.debug(
                    "IHMCL session output is not readable yet: %s",
                    output_path,
                    exc_info=True,
                )
                continue
            if frame.empty:
                self.last_checkpoint_at[session_key] = now
                continue

            seen = self.seen_rows.setdefault(session_key, set())
            new_indexes: list[int] = []
            new_hashes: set[str] = set()
            for row_index, values in enumerate(frame.itertuples(index=False, name=None)):
                normalized_values = tuple(
                    "" if pd.isna(value) else value for value in values
                )
                row_hash = self._row_hash(normalized_values)
                if (
                    row_hash not in seen
                    and row_hash not in self.all_seen_rows
                    and row_hash not in new_hashes
                ):
                    new_indexes.append(row_index)
                    new_hashes.add(row_hash)
            self.last_checkpoint_at[session_key] = now
            if not new_indexes:
                continue

            delta = frame.iloc[new_indexes].copy()
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%f")
            session_name = re.sub(r"[^A-Za-z0-9_-]+", "_", output_path.parent.name)
            delta_path = self.cache_dir / (
                f"ihmcl_checkpoint_pending_{self.job_uuid[:8]}_"
                f"{session_name}_{stamp}.xlsx"
            )
            temporary_path = delta_path.with_name(f".{delta_path.name}.tmp.xlsx")
            try:
                delta.to_excel(temporary_path, index=False)
                temporary_path.replace(delta_path)
            except Exception:  # noqa: BLE001 - next scan can try a fresh snapshot
                temporary_path.unlink(missing_ok=True)
                logger.exception(
                    "Could not write IHMCL checkpoint file for job %s",
                    self.job_uuid,
                )
                continue
            self.pending[session_key] = (delta_path, new_hashes)
            self._publish_pending(session_key)

    def stop_and_flush(self, *, force_partial: bool) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=max(30, self.poll_seconds + 5))
        if not force_partial or not self.sessions_dir.is_dir():
            return
        try:
            with self.app.app_context():
                with self.scan_lock:
                    self._scan(force=True)
                    # One last retry for any checkpoint upload that transiently failed.
                    for session_key in list(self.pending):
                        self._publish_pending(session_key)
        except Exception:  # noqa: BLE001 - never replace E05's actual outcome
            logger.exception(
                "Final IHMCL checkpoint flush failed for job %s",
                self.job_uuid,
            )


def _publish_new_permit_scrape_cache(cache_dir: Path) -> int:
    """Persist newly uploaded or scraped permit rows in shared S3."""
    if not cache_dir.is_dir():
        return 0
    paths = sorted(cache_dir.glob("permit_scrape_delta_*.xlsx"))
    for path in paths:
        stored = upload_permit_scrape_cache(
            body=path.read_bytes(),
            original_file_name=path.name,
        )
        logger.info("Published permit cache delta to S3: %s", stored["s3_key"])
    return len(paths)


def _pop_scrape_mode(job: ExceptionJob) -> str:
    """
    Resolve live|export for this run.

    Priority: in-memory (same process) → process_name |sm= → progress_message prefix.
    Defaults to live only when nothing was recorded.
    """
    mode: str | None = None
    with _pending_scrape_modes_lock:
        mode = _pending_scrape_modes.pop(str(job.job_uuid), None)

    if mode not in {"live", "export"}:
        mode = _read_scrape_mode_from_process_name(job)

    msg = job.progress_message or ""
    match = _SCRAPE_MODE_RE.match(msg)
    if match:
        if mode not in {"live", "export"}:
            mode = match.group(1).lower()
        rest = msg[match.end() :].strip()
        job.progress_message = rest or None

    # Strip |sm= from process_name before the runner assigns a fresh folder name.
    pn = str(job.process_name or "")
    pn_match = _SCRAPE_MODE_PN_RE.search(pn)
    if pn_match:
        job.process_name = pn[: pn_match.start()].rstrip("|").strip() or None

    if mode not in {"live", "export"}:
        mode = "live"
    db.session.commit()
    logger.info("Job %s scrape_mode=%s", job.job_uuid, mode)
    return mode


def _job_requires_web_scrape(job: ExceptionJob) -> bool:
    """Whether E05/E06 may launch live web scraping for this attempt."""
    if str(job.program_code or "").strip().lower() not in {"e05", "e05_group", "e06"}:
        return False

    mode: str | None = None
    with _pending_scrape_modes_lock:
        mode = _pending_scrape_modes.get(str(job.job_uuid))
    if mode not in {"live", "export"}:
        mode = _read_scrape_mode_from_process_name(job)
    if mode not in {"live", "export"}:
        match = _SCRAPE_MODE_RE.match(job.progress_message or "")
        mode = match.group(1).lower() if match else "live"
    return mode == "live"


def _try_acquire_web_scrape_lock(job_id: int) -> bool:
    """Hold a PostgreSQL session advisory lock for one live E05/E06 job."""
    connection = db.engine.connect()
    try:
        acquired = bool(
            connection.execute(
                text("SELECT pg_try_advisory_lock(CAST(:lock_key AS BIGINT))"),
                {"lock_key": _WEB_SCRAPE_ADVISORY_LOCK_KEY},
            ).scalar()
        )
        if not acquired:
            connection.close()
            return False
        with _web_scrape_locks_guard:
            _web_scrape_locks[int(job_id)] = connection
        return True
    except Exception:
        connection.close()
        raise


def _release_web_scrape_lock(job_id: int) -> None:
    with _web_scrape_locks_guard:
        connection = _web_scrape_locks.pop(int(job_id), None)
    if connection is None:
        return
    try:
        connection.execute(
            text("SELECT pg_advisory_unlock(CAST(:lock_key AS BIGINT))"),
            {"lock_key": _WEB_SCRAPE_ADVISORY_LOCK_KEY},
        )
        connection.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Failed releasing web-scrape lock for job_id=%s", job_id)
    finally:
        connection.close()


def _attach_scrape_vehicles_export(job: ExceptionJob, export_path: Path) -> ExceptionJobFile:
    """Upload exported VRN CSV onto the job as slot=scrape_vehicles for download."""
    path = Path(export_path)
    if not path.is_file():
        raise RuntimeError(f"Scrape export file missing: {path}")

    plaza_name = (
        job.plaza.plaza_name
        if job.plaza is not None
        else (job.pipeline_plaza_key or job.plaza_identifier)
    )
    original_name = path.name
    data = path.read_bytes()
    uploaded = upload_bytes(
        body=data,
        plaza_name=str(plaza_name or "unknown"),
        job_uuid=job.job_uuid,
        slot=SCRAPE_EXPORT_SLOT,
        original_file_name=original_name,
        content_type="text/csv",
    )

    # Replace any previous export on this job.
    for old in ExceptionJobFile.query.filter_by(
        job_id=job.id, slot=SCRAPE_EXPORT_SLOT
    ).all():
        db.session.delete(old)

    row = ExceptionJobFile(
        job_id=job.id,
        slot=SCRAPE_EXPORT_SLOT,
        original_file_name=original_name,
        s3_key=uploaded["s3_key"],
        file_url=uploaded.get("file_url"),
        file_size_bytes=uploaded.get("file_size_bytes") or len(data),
    )
    db.session.add(row)
    db.session.commit()
    return row


def _parse_scrape_export_path(stdout: str) -> Path | None:
    marker = "SCRAPE_EXPORT_READY:"
    for line in (stdout or "").splitlines():
        text = line.strip()
        if text.startswith(marker):
            raw = text[len(marker) :].strip().strip('"')
            if raw:
                return Path(raw)
    return None


def _raise_if_scrape_export(
    job: ExceptionJob,
    *,
    returncode: int | None,
    stdout: str,
    search_dirs: list[Path] | None = None,
) -> None:
    """If the child exited with the export code, attach CSV and fail intentionally."""
    if int(returncode or 0) != SCRAPE_EXPORT_EXIT_CODE:
        return

    export_path = _parse_scrape_export_path(stdout or "")
    if export_path is None or not Path(export_path).is_file():
        for folder in search_dirs or []:
            if folder is None or not Path(folder).is_dir():
                continue
            matches = sorted(Path(folder).glob("*_vehicles_to_scrape_*.csv"))
            if matches:
                export_path = matches[-1]
                break

    if export_path is not None and Path(export_path).is_file():
        try:
            _attach_scrape_vehicles_export(job, Path(export_path))
        except Exception:  # noqa: BLE001
            logger.exception("Failed to attach scrape export for job %s", job.job_uuid)
            raise RuntimeError(
                f"{SCRAPE_EXPORT_FAIL_MESSAGE} (upload of export file failed)"
            ) from None

    raise RuntimeError(SCRAPE_EXPORT_FAIL_MESSAGE)


def _start_ihmcl_cache_compactor(app) -> None:
    """Run shared IHMCL cache compaction immediately and then every 12 hours."""
    try:
        interval_hours = max(
            1,
            int(os.getenv("IHMCL_CACHE_COMPACTION_INTERVAL_HOURS", "12")),
        )
    except ValueError:
        interval_hours = 12
    interval_seconds = interval_hours * 3600

    def run() -> None:
        while True:
            succeeded = False
            try:
                with app.app_context():
                    succeeded = _compact_ihmcl_scrape_cache_once()
            except Exception:  # noqa: BLE001 - cache maintenance must not stop worker
                logger.exception("Scheduled IHMCL scrape cache compaction failed")
            finally:
                with app.app_context():
                    db.session.remove()
            # Retry failed maintenance in five minutes. A successful or
            # lock-skipped run waits the configured interval (12h by default).
            time.sleep(interval_seconds if succeeded else min(300, interval_seconds))

    thread = threading.Thread(
        target=run,
        name="ihmcl-cache-compactor",
        daemon=True,
    )
    thread.start()
    logger.info(
        "Started IHMCL cache compactor (interval=%s hours)", interval_hours
    )


def start_exception_job_worker(app) -> None:
    global _worker_started
    if _worker_started:
        return
    # Always start here. run.py uses use_reloader=False so there is no
    # reloader parent/child split. The old guard
    # (debug and WERKZEUG_RUN_MAIN != "true") skipped startup entirely when
    # the reloader was off — jobs stayed "queued" forever.
    _worker_started = True

    with app.app_context():
        try:
            n = recover_orphaned_running_jobs()
            if n:
                logger.info(
                    "Left %s interrupted job(s) for the user to run or remove",
                    n,
                )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to recover orphaned running jobs")
        try:
            from app.services.exception_pipeline_service import (
                reconcile_duplicate_active_batches,
            )

            n = reconcile_duplicate_active_batches()
            if n:
                logger.info(
                    "Cancelled %s older active pipeline batch(es) after restart",
                    n,
                )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to reconcile duplicate pipeline batches")
        try:
            _maybe_cleanup_staging()
        except Exception:  # noqa: BLE001
            logger.exception("Initial staging cleanup failed")
        try:
            # Runs once on startup, then every 12h from the worker loop.
            _maybe_cleanup_expired_jobs()
        except Exception:  # noqa: BLE001
            logger.exception("Initial expired job cleanup failed")
        try:
            _maybe_cleanup_ihmcl_scrape_cache()
        except Exception:  # noqa: BLE001
            logger.exception("Initial IHMCL scrape cache cleanup failed")
        try:
            _maybe_cleanup_permit_scrape_cache()
        except Exception:  # noqa: BLE001
            logger.exception("Initial permit scrape cache cleanup failed")

    def _run_job_in_thread(job_id: int) -> None:
        with app.app_context():
            try:
                _process_claimed_job(job_id)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Exception job worker thread error for job_id=%s", job_id)
                if _is_database_connection_error(exc):
                    _schedule_worker_db_failure_recovery(job_id, exc)
                else:
                    # Catch unexpected exceptions outside the main job handler
                    # too; a real worker failure must not leave a running row.
                    _schedule_worker_failed_status_recovery(job_id, str(exc))
            finally:
                _release_web_scrape_lock(job_id)
                # A failed transaction leaves Flask-SQLAlchemy's scoped session
                # unusable until it is removed. The next worker task gets a fresh
                # connection from the pool.
                db.session.remove()

    def loop():
        futures: set = set()
        with ThreadPoolExecutor(
            max_workers=_WORKER_MAX_PARALLEL,
            thread_name_prefix="exc-job",
        ) as pool:
            while True:
                try:
                    with app.app_context():
                        _retry_pending_worker_failed_statuses()
                        _retry_pending_worker_db_failures()
                        _maybe_cleanup_staging()
                        _maybe_cleanup_expired_jobs()
                        _maybe_cleanup_ihmcl_scrape_cache()
                        _maybe_cleanup_permit_scrape_cache()
                        futures = {f for f in futures if not f.done()}
                        while len(futures) < _WORKER_MAX_PARALLEL:
                            job_id = _claim_next_queued_job_id_with_retry()
                            if job_id is None:
                                break
                            futures.add(pool.submit(_run_job_in_thread, job_id))
                except Exception:  # noqa: BLE001
                    logger.exception("Exception job worker loop error")
                time.sleep(1 if futures else 3)

    thread = threading.Thread(target=loop, name="exception-job-worker", daemon=True)
    thread.start()
    _start_ihmcl_cache_compactor(app)
    logger.info(
        "Exception job worker started (max_parallel=%s)",
        _WORKER_MAX_PARALLEL,
    )
    print(
        f"Exception job worker started (max_parallel={_WORKER_MAX_PARALLEL})",
        flush=True,
    )


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Force-kill child and grandchildren (file locks / Chrome leftovers)."""
    if proc.poll() is not None:
        return
    pid = proc.pid
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            import signal

            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    proc.kill()
    except Exception:  # noqa: BLE001
        logger.exception("Failed to kill process tree for pid=%s", pid)
    try:
        proc.wait(timeout=8)
    except Exception:  # noqa: BLE001
        pass


def _release_job_resources(process_dir: Path | None, child: subprocess.Popen | None) -> None:
    """Stop a child and immediately delete its disposable workspace."""
    if child is not None:
        _kill_process_tree(child)
    _unregister_active_child(child)
    # Encourage CPython to close any lingering file objects from this thread.
    gc.collect()
    time.sleep(0.4)
    if process_dir is not None:
        _safe_rmtree(process_dir)


def _retain_failed_job_resources(
    job: ExceptionJob,
    process_dir: Path | None,
    child: subprocess.Popen | None,
) -> None:
    """Stop the child but retain failed output/work files for seven days."""
    if child is not None:
        _kill_process_tree(child)
    _unregister_active_child(child)
    gc.collect()
    time.sleep(0.4)

    folder = process_dir or local_job_workspace(job)
    if folder is None or not folder.is_dir():
        return
    try:
        write_job_retention_stamp(
            folder,
            job_uuid=job.job_uuid,
            process_name=job.process_name or folder.name,
            status=job.status or "failed",
            started_at=job.started_at,
            finished_at=job.finished_at or _utc_now(),
        )
        logger.info(
            "Retaining failed job workspace %s for %s days (job_uuid=%s)",
            folder,
            7,
            job.job_uuid,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not stamp failed job workspace %s", folder)


def _claim_next_queued_job_id() -> int | None:
    """Claim one job if the shared DB running-job limit has room."""
    # Every backend process takes the same transaction-scoped PostgreSQL lock
    # before counting and claiming. This prevents two processes from both
    # seeing three running jobs and claiming a fourth slot at the same time.
    db.session.execute(
        text("SELECT pg_advisory_xact_lock(CAST(:lock_key AS BIGINT))"),
        {"lock_key": _JOB_CLAIM_ADVISORY_LOCK_KEY},
    )
    running_count = ExceptionJob.query.filter_by(status="running").count()
    if running_count >= _WORKER_MAX_PARALLEL:
        db.session.rollback()
        return None

    queued_jobs = (
        ExceptionJob.query.filter_by(status="queued")
        .order_by(ExceptionJob.id.asc())
        .all()
    )
    job = None
    scrape_lock_acquired = False
    for candidate in queued_jobs:
        if _job_requires_web_scrape(candidate):
            if not _try_acquire_web_scrape_lock(int(candidate.id)):
                logger.info(
                    "Keeping scrape-capable job %s queued; another E05/E06 job "
                    "holds the exclusive web-scrape slot",
                    candidate.job_uuid,
                )
                continue
            scrape_lock_acquired = True
        job = candidate
        break
    if job is None:
        db.session.rollback()
        return None
    job.status = "running"
    job.started_at = _utc_now()
    job.total_runtime_seconds = None
    # Keep [[scrape_mode=…]] prefix from /start — _pop_scrape_mode reads it later.
    prior = job.progress_message or ""
    mode_match = _SCRAPE_MODE_RE.match(prior)
    mode_prefix = mode_match.group(0) if mode_match else ""
    job.progress_message = f"{mode_prefix}Preparing workspace…"
    job.error_message = None
    # Keep pipeline step row in sync so File Upload UI shows running, not queued.
    try:
        from app.models.exception_pipeline import ExceptionPipelineBatchStep

        step = ExceptionPipelineBatchStep.query.filter_by(
            child_job_uuid=job.job_uuid
        ).first()
        if step is not None and step.status in {"queued", "pending"}:
            step.status = "running"
            if step.started_at is None:
                step.started_at = job.started_at
    except Exception:  # noqa: BLE001
        logger.exception(
            "Failed updating pipeline step status for job %s", job.job_uuid
        )
    try:
        db.session.commit()
    except Exception:
        if scrape_lock_acquired:
            _release_web_scrape_lock(int(job.id))
        raise
    return int(job.id)


def _claim_next_queued_job_id_with_retry(max_attempts: int = 5) -> int | None:
    """Retry a transient DB disconnect while polling for the next queued job."""
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        try:
            return _claim_next_queued_job_id()
        except Exception as exc:  # noqa: BLE001
            if not _is_database_connection_error(exc):
                raise

            # A failed SQLAlchemy transaction cannot be reused. Remove it and
            # discard idle pooled connections before the next attempt.
            try:
                db.session.rollback()
            except Exception:  # noqa: BLE001
                pass
            db.session.remove()
            try:
                db.engine.dispose()
            except Exception:  # noqa: BLE001
                logger.debug("Could not dispose DB pool after disconnect", exc_info=True)

            if attempt >= attempts:
                logger.error(
                    "Could not claim queued job after %s DB connection attempts; "
                    "will resume polling on the next worker cycle",
                    attempts,
                    exc_info=True,
                )
                return None

            delay = min(2 ** (attempt - 1), 8)
            logger.warning(
                "DB connection failed while claiming a queued job "
                "(attempt %s/%s); retrying in %s second(s): %s",
                attempt,
                attempts,
                delay,
                exc,
            )
            time.sleep(delay)
    return None


def _process_one_queued_job() -> None:
    """Claim and run one queued job (used by tests / single-shot callers)."""
    job_id = _claim_next_queued_job_id()
    if job_id is None:
        return
    _process_claimed_job(job_id)


def _process_claimed_job(job_id: int) -> None:
    job = ExceptionJob.query.get(job_id)
    if job is None:
        return
    job_uuid = str(job.job_uuid)

    from app.services.exception_pipeline_service import (
        apply_pipeline_env_for_job,
        clear_pipeline_env,
        is_pipeline_analytics_job,
        on_analytics_job_finished,
        on_pipeline_child_finished,
        register_full_exempt_final_local,
        register_invalid_table_from_lookup,
    )

    pipeline_mode = apply_pipeline_env_for_job(job)
    _set_job_pipeline_tables(pipeline_mode)
    pipeline_analytics = is_pipeline_analytics_job(job.job_uuid)
    process_dir: Path | None = None
    child: subprocess.Popen | None = None
    failed = False
    database_disconnected = False
    t0 = time.perf_counter()
    try:
        if job.program_code == FULL_EXEMPT_PROGRAM["code"]:
            process_dir, child = _run_full_exempt_job(job)
        elif job.program_code == E04_PROGRAM["code"]:
            process_dir, child = _run_e4_job(job)
        elif job.program_code == VALID_INVALID_PROGRAM["code"]:
            process_dir, child = _run_valid_invalid_job(job)
        elif job.program_code == E05_MAIN_PROCESS["code"]:
            process_dir, child = _run_e5_job(job)
        elif job.program_code == E06_PROGRAM["code"]:
            process_dir, child = _run_e6_job(job)
        elif job.program_code == E07_PROGRAM["code"]:
            process_dir, child = _run_e7_job(job)
        elif job.program_code == E09_PROGRAM["code"]:
            process_dir, child = _run_e9_job(job)
        elif job.program_code == E10_PROGRAM["code"]:
            process_dir, child = _run_e10_job(job)
        elif job.program_code == E11_PROGRAM["code"]:
            process_dir, child = _run_e11_job(job)
        elif job.program_code == E15_PROGRAM["code"]:
            process_dir, child = _run_e15_job(job)
        elif job.program_code == MERGE_ALL_COLUMNS_PROGRAM["code"]:
            process_dir, child = _run_merge_all_columns_job(job)
        elif job.program_code == ANALYTICS_VRN_ETC_PROGRAM["code"]:
            process_dir, child = _run_analytics_vrn_etc_job(job)
        else:
            raise RuntimeError(f"Program {job.program_code!r} is not wired yet.")
        job = db.session.get(ExceptionJob, job_id) or job
        if _job_marked_cancelled(job):
            failed = True
            _apply_external_stop_status(job)
            db.session.commit()
            _print_job_runtime(job, time.perf_counter() - t0, ok=False)
        else:
            job.status = "succeeded"
            if job.program_code == ANALYTICS_VRN_ETC_PROGRAM["code"]:
                job.progress_message = (
                    "Completed successfully. Plaza analytical data was updated; "
                    "this job does not generate output files."
                )
            elif publish_exception_results_enabled():
                job.progress_message = "Completed successfully."
            else:
                job.progress_message = (
                    "Completed successfully. Metrics and output files were not "
                    "published; local job files were removed after completion."
                )
            job.finished_at = _utc_now()
            job.update_total_runtime()
            db.session.commit()
            # E04's runner separately writes the Audit Exception output record.
            # Attach its generated workbook to the job as well, including when
            # E04 is a pipeline child, so the jobs page can list/download it.
            if (
                (not pipeline_mode or job.program_code == E04_PROGRAM["code"])
                and process_dir is not None
            ):
                try:
                    uploaded_outputs = _publish_separate_job_outputs(job, process_dir)
                    if uploaded_outputs:
                        job.progress_message = (
                            "Completed successfully. "
                            f"{uploaded_outputs} output file(s) stored for this job."
                        )
                        db.session.commit()
                        _safe_rmtree(process_dir)
                        process_dir = None
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "Separate-job output publishing failed for job %s",
                        job.job_uuid,
                    )
            # Save *_final.xlsx to S3 (monthly full_exempt_final) for E15 — pipeline
            # and separate Exempt Query jobs.
            if (
                job.program_code == FULL_EXEMPT_PROGRAM["code"]
                and process_dir is not None
                and pipeline_mode
            ):
                try:
                    register_full_exempt_final_local(job, process_dir)
                except Exception:  # noqa: BLE001
                    logger.exception("full_exempt_final S3 register failed")
            if (
                job.program_code == VALID_INVALID_PROGRAM["code"]
                and process_dir is not None
                and pipeline_mode
            ):
                try:
                    register_invalid_table_from_lookup(job, process_dir)
                except Exception:  # noqa: BLE001
                    logger.exception("invalid_table pipeline registration failed")
            _print_job_runtime(job, time.perf_counter() - t0, ok=True)
            try:
                # Every successful job workspace is disposable after completion,
                # independent of whether result publishing is enabled.
                if (
                    process_dir is not None
                    and job.program_code != ANALYTICS_VRN_ETC_PROGRAM["code"]
                ):
                    if _safe_rmtree(process_dir):
                        process_dir = None
                    elif process_dir.is_dir():
                        # If Windows still has a file handle open, retry through
                        # the scheduled seven-day local-folder cleanup.
                        write_job_retention_stamp(
                            process_dir,
                            job_uuid=job.job_uuid,
                            process_name=job.process_name or process_dir.name,
                            status="succeeded",
                            started_at=job.started_at,
                            finished_at=job.finished_at or _utc_now(),
                        )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Local file retention step failed for job %s", job.job_uuid
                )
            # Analytics has no downloadable outputs — free local scratch.
            if job.program_code == ANALYTICS_VRN_ETC_PROGRAM["code"]:
                _release_job_resources(process_dir, child)
                process_dir = None
                child = None
    except Exception as job_error:  # noqa: BLE001
        # Exception targets are cleared when their handler exits. Keep the
        # original text in a normal local before any nested recovery handlers
        # run, so a status-write failure cannot mask the program error.
        failure_message = str(job_error)
        failed = True
        if _is_database_connection_error(job_error):
            # Do not issue another query/commit through a failed SQLAlchemy
            # transaction. The worker-thread wrapper reconnects and marks the
            # job interrupted after this finally block has released resources.
            database_disconnected = True
            logger.exception(
                "Database connection lost while finalizing job %s", job_uuid
            )
            raise
        logger.exception("Job %s failed", job_uuid)
        try:
            job = db.session.get(ExceptionJob, job_id) or job
            was_cancelled = _job_marked_cancelled(job)
        except Exception as status_read_exc:  # noqa: BLE001
            if _is_database_connection_error(status_read_exc):
                # The script failure is already known. A disconnect while
                # checking cancellation must not turn it into an interrupted
                # job; keep retrying the failed status after reconnect.
                database_disconnected = True
                logger.exception(
                    "Could not read cancellation state after job %s failed; "
                    "preserving failed status",
                    job_uuid,
                )
                _schedule_worker_failed_status_recovery(job_id, failure_message)
                return
            # Cancellation is best effort. If its state cannot be read for a
            # non-connection reason, preserve the actual processing exception
            # and report the job as failed.
            logger.exception(
                "Could not read cancellation state after job %s failed; "
                "recording the original failure",
                job_uuid,
            )
            was_cancelled = False
        terminal_status = "cancelled" if was_cancelled else "failed"
        if terminal_status == "cancelled":
            _apply_external_stop_status(job)
        else:
            job.status = "failed"
            job.error_message = failure_message
            job.progress_message = "Failed."
            job.finished_at = _utc_now()
            job.update_total_runtime()
        try:
            db.session.commit()
        except Exception as status_exc:  # noqa: BLE001
            # The program outcome is already known to be a failure. If only
            # saving that status fails, retry the same terminal state with a
            # fresh session instead of reclassifying it as interrupted.
            database_disconnected = True
            logger.exception(
                "Could not persist failed/cancelled status for job %s",
                job_uuid,
            )
            if terminal_status == "failed":
                _schedule_worker_failed_status_recovery(job_id, failure_message)
            else:
                if _is_database_connection_error(status_exc):
                    _schedule_worker_db_failure_recovery(job_id, status_exc)
                else:
                    _schedule_worker_failed_status_recovery(
                        job_id,
                        "Could not save the cancelled job status: "
                        f"{status_exc}",
                    )
        else:
            _print_job_runtime(job, time.perf_counter() - t0, ok=False)
    finally:
        _set_job_pipeline_tables(False)
        if pipeline_mode:
            if not database_disconnected:
                try:
                    on_pipeline_child_finished(job)
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "Pipeline batch advance failed for %s", job.job_uuid
                    )
            clear_pipeline_env()
        if pipeline_analytics and not database_disconnected:
            try:
                on_analytics_job_finished(job)
            except Exception:  # noqa: BLE001
                logger.exception("Pipeline analytics finish hook failed for %s", job.job_uuid)
        # Stop leftover children so Windows releases file locks. Failed/stale
        # workspaces are retained for seven days for diagnosis.
        if failed:
            _retain_failed_job_resources(job, process_dir, child)
        else:
            _unregister_active_child(child)
            gc.collect()


def _safe_rmtree(path: Path) -> bool:
    """Best-effort delete; Windows often locks Excel/CSV from a prior run."""
    if not path.exists():
        return True
    try:
        shutil.rmtree(path)
        return True
    except OSError:
        logger.warning("Could not remove locked workspace %s — leaving it", path)
        return False


def _stage_full_exempt_annexure_defaults(
    *,
    input_root: Path,
    job: ExceptionJob,
) -> None:
    """
    Download rates and approved-exemption workbooks stored for this plaza
    when the job period sits inside their valid dates. A file already uploaded
    on the job is left in place.
    """
    from app.services.plaza_reference_files import stage_reference_file

    stage_reference_file(job, input_root, "rates")
    stage_reference_file(job, input_root, "approved_exemption")


def _run_full_exempt_job(
    job: ExceptionJob,
) -> tuple[Path, subprocess.Popen | None]:
    job_uuid = str(job.job_uuid)
    plaza = Plaza.query.filter_by(plaza_identifier=job.plaza_identifier).first()
    if plaza is None:
        raise RuntimeError(f"Plaza not found: {job.plaza_identifier}")

    # Short unique folder each run (deep portal paths hit Windows MAX_PATH).
    previous_process_name = str(job.process_name or "").strip()
    process_name = f"w_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = "Downloading input files…"
    db.session.commit()

    portal = exempt_portal_root()
    if not portal.is_dir():
        raise RuntimeError(f"Exempt portal not found at {portal}")

    pipeline_root = (
        portal / "File_Process" / "Exempt_Query" / "4_Full_Exempt_Pipeline"
    )
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(pipeline_root / previous_process_name)

    process_dir = pipeline_root / process_name
    input_root = process_dir / "input"
    for folder in _SLOT_TO_FOLDER.values():
        (input_root / folder).mkdir(parents=True, exist_ok=True)
    (process_dir / "output" / "annexure").mkdir(parents=True, exist_ok=True)
    (process_dir / "Intermediate_Files").mkdir(parents=True, exist_ok=True)

    files = ExceptionJobFile.query.filter_by(job_id=job.id).all()
    if not files:
        raise RuntimeError("No input files on this job.")

    slot_download_labels = {
        "vrn": "VRN",
        "etc": "ETC",
        "pass": "Pass",
        "concessionaire": "Concessionaire",
        "scraped": "Scraped",
        "rates": "Rates",
        "approved_exemption": "Approved exemption",
        "to_plaza_vrn": "To-plaza VRN",
        "full_exempt_final": "Full Exempt final",
    }
    used_names: set[str] = set()
    total_files = len(files)
    for index, row in enumerate(files, start=1):
        slot_folder = _SLOT_TO_FOLDER.get(row.slot)
        if not slot_folder:
            raise RuntimeError(f"Unknown input slot: {row.slot}")
        slot_label = slot_download_labels.get(row.slot) or str(row.slot)
        job.progress_message = (
            f"Downloading {slot_label} file ({index}/{total_files})…"
        )
        db.session.commit()
        base_name = shorten_local_filename(Path(row.original_file_name).name)
        # Avoid two inputs writing the same dest name in one folder.
        if base_name.lower() in used_names:
            stem = Path(base_name).stem[:40]
            suffix = Path(base_name).suffix
            base_name = f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"
        used_names.add(base_name.lower())
        dest = input_root / slot_folder / base_name
        try:
            download_to_path(row.s3_key, dest)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Input file missing in S3 for slot={row.slot} "
                f"file={row.original_file_name!r} key={row.s3_key!r}. "
                f"Re-upload that monthly file on File Upload, then retry. "
                f"({type(exc).__name__}: {exc})"
            ) from exc

    # Separate jobs require explicit reference selections. Preserve the existing
    # pipeline behavior, which stages covering monthly reference files.
    from app.services.exception_pipeline_service import find_batch_step_for_job

    if find_batch_step_for_job(job.job_uuid) is not None:
        _stage_full_exempt_annexure_defaults(
            input_root=input_root,
            job=job,
        )

    job.progress_message = "Running Full Exempt Pipeline…"
    db.session.commit()

    runner = portal / "run_website_full_exempt_job.py"
    if not runner.is_file():
        raise RuntimeError(f"Runner script missing: {runner}")

    env = _build_full_exempt_subprocess_env()
    env["FULL_EXEMPT_REFERENCE_FROM_S3"] = "1"
    if _job_output_upload_arg(job) == "0":
        env["SEPARATE_EXCEPTION_JOB"] = "1"
    # Capture output to a regular file and wait on the runner process itself.
    # communicate() on a PIPE can wait indefinitely if a multiprocessing child
    # inherits the pipe handle, even after the runner has exited and written all
    # outputs. That leaves the DB job marked running despite completed work.
    runner_log = process_dir / "full_exempt_runner.log"
    command = [
        sys.executable,
        str(runner),
        "--process-name",
        process_name,
        "--plaza-key",
        job.pipeline_plaza_key,
        "--plaza-identifier",
        job.plaza_identifier,
        "--update-metrics",
        _publish_arg(),
    ]
    child: subprocess.Popen | None = None
    try:
        with runner_log.open("w", encoding="utf-8", errors="replace") as log_file:
            _release_worker_db_connection()
            child = subprocess.Popen(
                command,
                cwd=str(portal),
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
            )
            _register_active_child(child)
            child.wait()
            _unregister_active_child(child)
    except Exception:
        if child is not None:
            _kill_process_tree(child)
        raise

    combined = runner_log.read_text(encoding="utf-8", errors="replace").strip()
    progress_error = _save_child_output(job, combined)
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"Full Exempt Pipeline failed with exit code {child.returncode}"
        )
    _raise_progress_write_error(progress_error, label="Full Exempt")
    return process_dir, child


def _run_e4_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    plaza = Plaza.query.filter_by(plaza_identifier=job.plaza_identifier).first()
    if plaza is None:
        raise RuntimeError(f"Plaza not found: {job.plaza_identifier}")

    previous_process_name = str(job.process_name or "").strip()
    process_name = f"e4_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = "Downloading uploaded Pass, ETC, and VRN files from S3…"
    db.session.commit()

    e4_root = e4_program_root()
    if not e4_root.is_dir():
        raise RuntimeError(f"E4 program folder not found at {e4_root}")

    jobs_root = e4_root / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    pass_dir = process_dir / "pass"
    etc_dir = process_dir / "etc"
    vrn_dir = process_dir / "vrn"
    concessionaire_dir = process_dir / "concessionaire"
    rates_dir = process_dir / "rates"
    output_dir = process_dir / "output"
    pass_dir.mkdir(parents=True, exist_ok=True)
    etc_dir.mkdir(parents=True, exist_ok=True)
    vrn_dir.mkdir(parents=True, exist_ok=True)
    concessionaire_dir.mkdir(parents=True, exist_ok=True)
    rates_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    input_dirs = {"pass": pass_dir, "etc": etc_dir, "vrn": vrn_dir}
    for slot, destination_dir in input_dirs.items():
        files = (
            ExceptionJobFile.query.filter_by(job_id=job.id, slot=slot)
            .order_by(ExceptionJobFile.id.asc())
            .all()
        )
        if not files:
            raise RuntimeError(f"No {slot.upper()} files on this E4 job.")

        used_names: set[str] = set()
        for row in files:
            base_name = shorten_local_filename(Path(row.original_file_name).name)
            if base_name.lower() in used_names:
                stem = Path(base_name).stem[:40]
                suffix = Path(base_name).suffix
                base_name = f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"
            used_names.add(base_name.lower())
            download_to_path(row.s3_key, destination_dir / base_name)

    concessionaire_paths = _download_slot_files(
        job, "concessionaire", concessionaire_dir
    )

    rates_paths = _download_slot_files(job, "rates", rates_dir)
    # A saved multi-month range attaches each month's rate upload to this job.
    # E04 consumes one rate book, so collapse repeated uploads of the exact
    # same workbook while refusing genuinely different rate books.
    unique_rates: dict[str, Path] = {}
    for rates_path in rates_paths:
        digest = hashlib.sha256(rates_path.read_bytes()).hexdigest()
        unique_rates.setdefault(digest, rates_path)
    rates_paths = list(unique_rates.values())
    if len(rates_paths) != 1:
        names = [path.name for path in rates_paths]
        if not names:
            detail = "No rates workbook was attached to the E04 job."
        else:
            detail = (
                "The selected month range contains different rates workbooks: "
                + ", ".join(names)
                + ". E04 accepts one workbook covering the full range."
            )
        raise RuntimeError(detail)

    job.progress_message = "Running E4 pipeline (pass → ETC/VRN → rates → metrics)…"
    db.session.commit()

    runner = e4_root / "run_website_e4_job.py"
    if not runner.is_file():
        raise RuntimeError(f"E4 runner script missing: {runner}")

    output_file = output_dir / "merged_pass_files.xlsx"
    env = _build_e4_subprocess_env()
    env["E4_ENTITY_NAME"] = str(plaza.plaza_name or "").strip().lower()
    env["E4_RATES_FILE"] = str(rates_paths[0])
    env["E4_VRN_INPUT_FOLDER"] = str(vrn_dir)
    env["E4_ETC_INPUT_FOLDER"] = str(etc_dir)
    if concessionaire_paths:
        env["E4_CONCESSIONAIRE_INPUT_FOLDER"] = str(concessionaire_dir)
    child = _popen_job(
        [
            sys.executable,
            str(runner),
            "--pass-folder",
            str(pass_dir),
            "--plaza-identifier",
            job.plaza_identifier,
            "--output-file",
            str(output_file),
            "--rates-file",
            str(rates_paths[0]),
            "--update-metrics",
            _publish_arg(),
            "--upload-output",
            _job_output_upload_arg(job),
        ],
        cwd=str(e4_root),
        env=env,
    )
    _register_active_child(child)

    try:
        stdout, _ = child.communicate()
    except Exception:
        _kill_process_tree(child)
        raise

    combined = (stdout or "").strip()
    progress_error = _save_child_output(job, combined)
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"E4 failed with exit code {child.returncode}"
        )
    _raise_progress_write_error(progress_error, label="E4")
    return process_dir, child


def _run_valid_invalid_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    entity_name = require_entity_name(job.plaza_identifier)
    previous_process_name = str(job.process_name or "").strip()
    process_name = f"vil_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = (
        f"Downloading lifecycle file (entity={entity_name})…"
    )
    db.session.commit()

    script_dir = valid_invalid_script_dir()
    if not script_dir.is_dir():
        raise RuntimeError(f"Valid/Invalid script folder not found: {script_dir}")

    jobs_root = script_dir / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    input_dir = process_dir / "input"
    output_dir = process_dir / "output"
    input_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    lifecycle_paths = _download_slot_files(job, "lifecycle", input_dir)
    if not lifecycle_paths:
        raise RuntimeError("No lifecycle file on this Valid/Invalid job.")
    logger.info(
        "Valid/Invalid job %s downloaded %s lifecycle/ETC file(s): %s",
        job.job_uuid,
        len(lifecycle_paths),
        [path.name for path in lifecycle_paths],
    )

    job.progress_message = "Running Valid/Invalid Lookup (checkpostmaster + rates)…"
    db.session.commit()

    runner = script_dir / "run_website_valid_invalid_job.py"
    if not runner.is_file():
        raise RuntimeError(f"Valid/Invalid runner missing: {runner}")

    env = _build_full_exempt_subprocess_env()
    _apply_valid_invalid_header_mapping(env)
    # Entity / plaza rates key from shared map (not Scripts plaza_rates).
    env["VALID_INVALID_PLAZA_NAME"] = entity_name
    from app.services.exception_pipeline_service import find_batch_step_for_job

    if find_batch_step_for_job(job.job_uuid) is None:
        # This output is a staging file, not a final audit exception output.
        env["SEPARATE_EXCEPTION_JOB"] = "1"
    command = [sys.executable, str(runner)]
    for lifecycle_path in lifecycle_paths:
        command.extend(["--lifecycle-file", str(lifecycle_path)])
    command.extend(
        [
            "--plaza-identifier",
            job.plaza_identifier,
            "--entity-name",
            entity_name,
            "--output-dir",
            str(output_dir),
            "--upload-staging",
            _publish_arg(),
        ]
    )
    child = _popen_job(
        command,
        cwd=str(script_dir),
        env=env,
    )
    _register_active_child(child)

    try:
        stdout, _ = child.communicate()
    except Exception:
        _kill_process_tree(child)
        raise

    combined = (stdout or "").strip()
    progress_error = _save_child_output(job, combined)
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"Valid/Invalid Lookup failed with exit code {child.returncode}"
        )
    _raise_progress_write_error(progress_error, label="Valid/Invalid Lookup")
    return process_dir, child


def _run_e5_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    """
    Single E05 pipeline:
      1) lifecycle/ETC → Valid/Invalid Lookup → invalid_table.csv
      2) invalid_table + IHMCL file, or live scrape / export VRNs
    """
    scrape_mode = _pop_scrape_mode(job)
    previous_process_name = str(job.process_name or "").strip()
    process_name = f"e5_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = "Downloading E05 inputs…"
    db.session.commit()

    e5_root = e5_program_root()
    if not e5_root.is_dir():
        raise RuntimeError(f"E5 program folder not found at {e5_root}")

    script_dir = valid_invalid_script_dir()
    if not script_dir.is_dir():
        raise RuntimeError(f"Valid/Invalid script folder not found: {script_dir}")

    jobs_root = e5_root / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    lifecycle_dir = process_dir / "lifecycle"
    rates_dir = process_dir / "rates"
    ihmcl_dir = process_dir / "ihmcl"
    ihmcl_cache_dir = process_dir / "ihmcl_cache"
    vil_output_dir = process_dir / "valid_invalid_output"
    e5_output_dir = process_dir / "output"
    for folder in (
        lifecycle_dir,
        rates_dir,
        ihmcl_dir,
        ihmcl_cache_dir,
        vil_output_dir,
        e5_output_dir,
    ):
        folder.mkdir(parents=True, exist_ok=True)

    def report_download_progress(message: str) -> None:
        logger.info("E05 job %s: %s", job.job_uuid, message)
        current_job = db.session.get(ExceptionJob, job.id) or job
        current_job.progress_message = message
        current_job.updated_at = _utc_now()
        db.session.commit()

    report_download_progress("Downloading E05 lifecycle inputs…")
    lifecycle_paths = _download_slot_files(
        job,
        "lifecycle",
        lifecycle_dir,
        progress_callback=lambda index, total, name: report_download_progress(
            f"Downloading E05 lifecycle input {index}/{total}: {name}"
        ),
    )
    if not lifecycle_paths:
        raise RuntimeError("No lifecycle / ETC file on this E05 job.")
    logger.info(
        "E05 job %s downloaded %s lifecycle/ETC file(s): %s",
        job.job_uuid,
        len(lifecycle_paths),
        [path.name for path in lifecycle_paths],
    )

    report_download_progress("Downloading E05 rates workbook…")
    rates_paths = _download_slot_files(
        job,
        "rates",
        rates_dir,
        progress_callback=lambda index, total, name: report_download_progress(
            f"Downloading E05 rates workbook {index}/{total}: {name}"
        ),
    )
    if not rates_paths:
        raise RuntimeError(
            "No Rates workbook on this E05 job. Select an existing plaza Rates "
            "file or upload one for this job."
        )
    rates_dest = rates_paths[0]

    report_download_progress("Downloading E05 uploaded IHMCL data…")
    ihmcl_paths = _download_slot_files(
        job,
        "ihmcl",
        ihmcl_dir,
        progress_callback=lambda index, total, name: report_download_progress(
            f"Downloading E05 uploaded IHMCL file {index}/{total}: {name}"
        ),
    )
    ihmcl_dest = ihmcl_paths[0] if ihmcl_paths else None
    report_download_progress("Listing shared IHMCL cache files (180-day retention)…")
    _download_recent_ihmcl_scrape_cache(
        ihmcl_cache_dir,
        progress_callback=lambda message: report_download_progress(
            f"Downloading E05 {message}"
        ),
    )
    if ihmcl_dest is None and scrape_mode not in {"live", "export"}:
        raise RuntimeError(
            "No scraped IHMCL file. Upload one, or Start with live scrape / "
            "download vehicles."
        )

    report_download_progress("Downloading E05 pipeline invalid-table input…")
    invalid_paths = _download_slot_files(
        job,
        "invalid_table",
        vil_output_dir,
        progress_callback=lambda index, total, name: report_download_progress(
            f"Downloading E05 invalid-table file {index}/{total}: {name}"
        ),
    )
    if invalid_paths:
        invalid_dest = invalid_paths[0]
        vil_combined = "Reused pipeline invalid_table.csv from Valid/Invalid Lookup."
        job.progress_message = vil_combined
        db.session.commit()
    else:
        # Standalone E05 and pipeline E05-without-explicit-lookup retain the
        # original behavior: generate invalid_table from lifecycle automatically.
        job.progress_message = "Running Valid/Invalid Lookup (checkpostmaster + rates)…"
        db.session.commit()

        vil_runner = script_dir / "run_website_valid_invalid_job.py"
        if not vil_runner.is_file():
            raise RuntimeError(f"Valid/Invalid runner missing: {vil_runner}")

        vil_env = _build_full_exempt_subprocess_env()
        _apply_valid_invalid_header_mapping(vil_env)
        vil_env["VALID_INVALID_RATES_PATH"] = str(rates_dest)
        if _job_output_upload_arg(job) == "0":
            vil_env["SEPARATE_EXCEPTION_JOB"] = "1"

        vil_command = [sys.executable, str(vil_runner)]
        for lifecycle_path in lifecycle_paths:
            vil_command.extend(["--lifecycle-file", str(lifecycle_path)])
        vil_command.extend(
            [
                "--plaza-identifier",
                job.plaza_identifier,
                "--rates-file",
                str(rates_dest),
                "--output-dir",
                str(vil_output_dir),
                "--upload-staging",
                "0",
            ]
        )
        vil_child = _popen_job(
            vil_command,
            cwd=str(script_dir),
            env=vil_env,
        )
        _register_active_child(vil_child)

        try:
            vil_stdout, _ = vil_child.communicate()
        except Exception:
            _kill_process_tree(vil_child)
            raise

        vil_combined = (vil_stdout or "").strip()
        vil_progress_error = _save_child_output(job, vil_combined)
        if vil_child.returncode != 0:
            raise RuntimeError(
                _job_failure_message(vil_combined)
                if vil_combined
                else f"Valid/Invalid Lookup failed with exit code {vil_child.returncode}"
            )
        _raise_progress_write_error(
            vil_progress_error,
            label="Valid/Invalid Lookup",
        )

        invalid_dest = vil_output_dir / "invalid_table.csv"
        if not invalid_dest.is_file():
            raise RuntimeError(
                f"Valid/Invalid did not produce invalid_table.csv at {invalid_dest}"
            )

    # --- Step 2: Incorrect FASTag (cache/upload lookup, missing-only scrape, or export) ---
    if ihmcl_dest is not None:
        job.progress_message = (
            "Running E05 with uploaded/shared IHMCL data; scraping missing vehicles…"
        )
        effective_scrape_mode = scrape_mode if scrape_mode in {"live", "export"} else "live"
    elif scrape_mode == "export":
        job.progress_message = "Running E05 — exporting vehicles to scrape…"
        effective_scrape_mode = "export"
    else:
        job.progress_message = (
            "Running E05 with live IHMCL scrape (SCRAPE_* in Website/backend/.env)…"
        )
        effective_scrape_mode = "live"
    db.session.commit()

    e5_runner = e5_root / "run_website_e5_job.py"
    if not e5_runner.is_file():
        raise RuntimeError(f"E5 runner script missing: {e5_runner}")

    e5_env = _build_e4_subprocess_env()
    # The backend worker already runs the timed IHMCL checkpoint publisher.
    # Tell Main_E5 not to start a duplicate publisher in the child process.
    e5_env["E5_CHECKPOINT_PUBLISHER_MANAGED"] = "1"
    e5_env["E5_PLAZA_NAME"] = str(
        job.plaza.plaza_name
        if job.plaza and job.plaza.plaza_name
        else (job.pipeline_plaza_key or job.plaza_identifier or "plaza")
    )
    if ihmcl_dest is None:
        e5_env["E5_SCRAPE_MODE"] = effective_scrape_mode
    logger.info(
        "E05 job %s effective_scrape_mode=%s ihmcl_upload=%s",
        job.job_uuid,
        effective_scrape_mode,
        ihmcl_dest is not None,
    )
    e5_cmd = [
        sys.executable,
        str(e5_runner),
        "--invalid-table",
        str(invalid_dest),
        "--date-source-file",
        str(lifecycle_dir),
        "--rates-file",
        str(rates_dest),
        "--plaza-identifier",
        job.plaza_identifier,
        "--output-dir",
        str(e5_output_dir),
        "--ihmcl-cache-dir",
        str(ihmcl_cache_dir),
        "--update-metrics",
        _publish_arg(),
        "--upload-output",
        _job_output_upload_arg(job),
        "--scrape-mode",
        effective_scrape_mode,
    ]
    if ihmcl_dest is not None:
        e5_cmd.extend(["--ihmcl-file", str(ihmcl_dest)])

    child = _popen_job(
        e5_cmd,
        cwd=str(e5_root),
        env=e5_env,
    )
    _register_active_child(child)

    try:
        checkpoint_interval = max(
            60,
            int(os.getenv("E5_IHMCL_S3_CHECKPOINT_INTERVAL_SECONDS", "300")),
        )
    except ValueError:
        checkpoint_interval = 300
    from flask import current_app

    checkpoint_publisher = _IhmclScrapeCacheCheckpointPublisher(
        ihmcl_cache_dir,
        str(job.job_uuid),
        current_app._get_current_object(),
        interval_seconds=checkpoint_interval,
    )
    checkpoint_publisher.start()

    try:
        stdout = _stream_child_output(job, child)
    except Exception:
        _kill_process_tree(child)
        raise
    finally:
        final_delta_exists = any(e5_output_dir.glob("invalid_lookup_ihmcl_*.xlsx"))
        checkpoint_publisher.stop_and_flush(
            force_partial=(
                child.returncode != 0
                and not final_delta_exists
            )
        )

    combined = (stdout or "").strip()
    cached_count = _publish_new_ihmcl_scrape_cache(e5_output_dir, job)
    if cached_count:
        logger.info(
            "Added %s new IHMCL cache delta(s) for E05 job %s",
            cached_count,
            job.job_uuid,
        )
    if combined:
        # Keep a bit of Valid/Invalid context + E5 tail.
        merged = ((vil_combined[-1500:] + "\n---\n" if vil_combined else "") + combined)[
            -4000:
        ]
        progress_error = _save_child_output(job, merged)
    else:
        progress_error = None
    _raise_if_scrape_export(
        job,
        returncode=child.returncode,
        stdout=combined,
        search_dirs=[e5_output_dir, process_dir],
    )
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"E5 failed with exit code {child.returncode}"
        )
    _raise_progress_write_error(progress_error, label="E5")
    return process_dir, child


def _download_slot_files(
    job: ExceptionJob,
    slot: str,
    dest_dir: Path,
    *,
    progress_callback=None,
) -> list[Path]:
    """Download all job files for a slot into dest_dir; return local paths."""
    files = (
        ExceptionJobFile.query.filter_by(job_id=job.id, slot=slot)
        .order_by(ExceptionJobFile.id.asc())
        .all()
    )
    if not files:
        return []
    dest_dir.mkdir(parents=True, exist_ok=True)
    used_names: set[str] = set()
    paths: list[Path] = []
    for index, row in enumerate(files, start=1):
        base_name = shorten_local_filename(Path(row.original_file_name).name)
        if base_name.lower() in used_names:
            stem = Path(base_name).stem[:40]
            suffix = Path(base_name).suffix
            base_name = f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"
        used_names.add(base_name.lower())
        dest = dest_dir / base_name
        if progress_callback is not None:
            progress_callback(index, len(files), base_name, "downloading")
        try:
            downloaded = download_to_path(row.s3_key, dest)
            if not downloaded.is_file():
                raise FileNotFoundError(
                    f"download returned without creating {downloaded}"
                )
            actual_size = downloaded.stat().st_size
            expected_size = int(row.file_size_bytes or 0)
            if actual_size <= 0:
                raise RuntimeError("downloaded file is empty")
            if expected_size and actual_size != expected_size:
                raise RuntimeError(
                    f"size mismatch: expected {expected_size:,} bytes, "
                    f"received {actual_size:,} bytes"
                )
        except Exception as exc:  # noqa: BLE001 - attach slot/name/key context
            raise RuntimeError(
                f"Could not download {slot} input {row.original_file_name!r} "
                f"from S3 key {row.s3_key!r}: {type(exc).__name__}: {exc}"
            ) from exc
        paths.append(downloaded)
        if progress_callback is not None:
            progress_callback(index, len(files), base_name, "downloaded")
    return paths


def _run_merge_all_columns_job(
    job: ExceptionJob,
) -> tuple[Path, subprocess.Popen | None]:
    """Merge one selected VRN/ETC/Pass input group, retaining common columns."""
    file_slots = ("vrn", "etc", "pass")
    attached_slots = {
        row.slot
        for row in ExceptionJobFile.query.filter_by(job_id=job.id).all()
        if row.slot in file_slots
    }
    if len(attached_slots) != 1:
        raise RuntimeError("Attach files for exactly one type: VRN, ETC, or Pass.")
    file_type = next(iter(attached_slots))
    process_name = f"merge_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = f"Downloading {file_type.upper()} input files…"
    db.session.commit()

    process_dir = e4_program_root() / "jobs" / process_name
    input_dir = process_dir / "input" / file_type
    output_dir = process_dir / "output"
    input_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    paths = _download_slot_files(job, file_type, input_dir)
    if not paths:
        raise RuntimeError(f"No {file_type.upper()} files were attached to this job.")

    script = e4_program_root().parent / "common" / "merge_all_columns.py"
    if not script.is_file():
        raise RuntimeError(f"Merge runner script missing: {script}")
    safe_job_name = re.sub(r"[^A-Za-z0-9._-]+", "_", job.display_name or "merge").strip("._-") or "merge"
    output_file = output_dir / f"{safe_job_name}_{file_type}_merged.csv"
    job.progress_message = f"Merging {len(paths)} {file_type.upper()} file(s)…"
    db.session.commit()
    child = _popen_job(
        [
            sys.executable,
            str(script),
            "--input-type",
            file_type,
            "--input-dir",
            str(input_dir),
            "--output-file",
            str(output_file),
        ],
        cwd=str(script.parent),
        env=_build_full_exempt_subprocess_env(),
    )
    _register_active_child(child)
    stdout, _ = child.communicate()
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(stdout)
            if stdout
            else f"Merge job failed with exit code {child.returncode}"
        )
    return process_dir, child


def _run_e6_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    scrape_mode = _pop_scrape_mode(job)
    previous_process_name = str(job.process_name or "").strip()
    process_name = f"e6_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = "Downloading E06 inputs…"
    db.session.commit()

    e6_root = e6_program_root()
    if not e6_root.is_dir():
        raise RuntimeError(f"E6 program folder not found at {e6_root}")

    jobs_root = e6_root / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    etc_dir = process_dir / "etc"
    vrn_dir = process_dir / "vrn"
    permit_dir = process_dir / "permit"
    permit_cache_dir = process_dir / "permit_cache"
    output_dir = process_dir / "output"
    etc_dir.mkdir(parents=True, exist_ok=True)
    vrn_dir.mkdir(parents=True, exist_ok=True)
    permit_dir.mkdir(parents=True, exist_ok=True)
    permit_cache_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    def report_download(slot: str):
        def report(index: int, total: int, filename: str, phase: str) -> None:
            job.progress_message = (
                f"Downloading E06 inputs — {slot.upper()} "
                f"{index}/{total}: {filename} ({phase})"
            )
            db.session.commit()
            logger.info(
                "E06 job %s input %s %s %s/%s: %s",
                job.job_uuid,
                slot,
                phase,
                index,
                total,
                filename,
            )

        return report

    etc_paths = _download_slot_files(
        job, "etc", etc_dir, progress_callback=report_download("ETC")
    )
    if not etc_paths:
        raise RuntimeError("No ETC files on this E06 job.")
    vrn_paths = _download_slot_files(
        job, "vrn", vrn_dir, progress_callback=report_download("VRN")
    )
    if not vrn_paths:
        raise RuntimeError("No VRN files on this E06 job.")
    permit_paths = _download_slot_files(
        job,
        "permit",
        permit_dir,
        progress_callback=report_download("permit"),
    )
    rates_dir = process_dir / "rates"
    rates_dir.mkdir(parents=True, exist_ok=True)
    rates_paths = _download_slot_files(
        job, "rates", rates_dir, progress_callback=report_download("rates")
    )
    if len(rates_paths) != 1:
        raise RuntimeError("E06 requires exactly one uploaded rates workbook.")
    staged_inputs = [*etc_paths, *vrn_paths, *permit_paths, *rates_paths]
    missing_inputs = [str(path) for path in staged_inputs if not path.is_file()]
    if missing_inputs:
        raise RuntimeError(
            "E06 input staging finished but local files are missing: "
            + ", ".join(missing_inputs)
        )
    logger.info(
        "E06 job %s verified local inputs: ETC=%s VRN=%s permit=%s rates=%s",
        job.job_uuid,
        len(etc_paths),
        len(vrn_paths),
        len(permit_paths),
        len(rates_paths),
    )
    cached_permit_files = _download_recent_permit_scrape_cache(permit_cache_dir)
    if cached_permit_files:
        logger.info(
            "E06 job %s staged %s recent permit cache file(s)",
            job.job_uuid,
            cached_permit_files,
        )

    if permit_paths:
        job.progress_message = "Running E06 with uploaded permit files…"
        effective_scrape_mode = "live"
    elif scrape_mode == "export":
        job.progress_message = "Running E06 — exporting vehicles to scrape…"
        effective_scrape_mode = "export"
    else:
        job.progress_message = (
            "E06 inputs downloaded; starting processing. Permit scraping may "
            "follow if cached/uploaded permit data is incomplete."
        )
        effective_scrape_mode = "live"
    db.session.commit()

    runner = e6_root / "run_website_e6_job.py"
    if not runner.is_file():
        raise RuntimeError(f"E6 runner script missing: {runner}")

    env = _build_e4_subprocess_env()
    # Force mode into child env (CLI also sets it; this survives dotenv quirks).
    if not permit_paths:
        env["E6_SCRAPE_MODE"] = effective_scrape_mode
    logger.info(
        "E06 job %s effective_scrape_mode=%s permit_upload=%s",
        job.job_uuid,
        effective_scrape_mode,
        bool(permit_paths),
    )

    output_file = output_dir / "etc_enriched.xlsx"
    cmd = [
        sys.executable,
        str(runner),
        "--etc-folder",
        str(etc_dir),
        "--vrn-folder",
        str(vrn_dir),
        "--plaza-identifier",
        job.plaza_identifier,
        "--rates-file",
        str(rates_paths[0]),
        "--output-file",
        str(output_file),
        "--permit-cache-dir",
        str(permit_cache_dir),
        "--update-metrics",
        _publish_arg(),
        "--upload-output",
        _job_output_upload_arg(job),
    ]
    if permit_paths:
        cmd.extend(["--permit-folder", str(permit_dir)])
    else:
        cmd.extend(["--scrape-mode", effective_scrape_mode])

    child = _popen_job(
        cmd,
        cwd=str(e6_root),
        env=env,
    )
    _register_active_child(child)

    try:
        stdout = _stream_child_output(job, child)
    except Exception:
        _kill_process_tree(child)
        raise

    combined = (stdout or "").strip()
    cached_count = _publish_new_permit_scrape_cache(permit_cache_dir)
    if cached_count:
        logger.info(
            "Added %s new permit cache delta(s) for E06 job %s",
            cached_count,
            job.job_uuid,
        )
    if combined:
        progress_error = _save_child_output(job, combined)
    else:
        progress_error = None
    _raise_if_scrape_export(
        job,
        returncode=child.returncode,
        stdout=combined,
        search_dirs=[output_dir, process_dir, e6_root / "output"],
    )
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"E6 failed with exit code {child.returncode}"
        )
    _raise_progress_write_error(progress_error, label="E6")
    return process_dir, child


def _run_e7_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    plaza = Plaza.query.filter_by(plaza_identifier=job.plaza_identifier).first()
    if plaza is None:
        raise RuntimeError(f"Plaza not found: {job.plaza_identifier}")

    previous_process_name = str(job.process_name or "").strip()
    process_name = f"e7_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = "Downloading E07 pass files from S3…"
    db.session.commit()

    e7_root = e7_program_root()
    if not e7_root.is_dir():
        raise RuntimeError(f"E7 program folder not found at {e7_root}")

    jobs_root = e7_root / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    pass_dir = process_dir / "pass"
    concessionaire_dir = process_dir / "concessionaire"
    output_dir = process_dir / "output"
    pass_dir.mkdir(parents=True, exist_ok=True)
    concessionaire_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    files = (
        ExceptionJobFile.query.filter_by(job_id=job.id, slot="pass")
        .order_by(ExceptionJobFile.id.asc())
        .all()
    )
    if not files:
        raise RuntimeError("No pass files on this E07 job.")

    used_names: set[str] = set()
    for row in files:
        base_name = shorten_local_filename(Path(row.original_file_name).name)
        if base_name.lower() in used_names:
            stem = Path(base_name).stem[:40]
            suffix = Path(base_name).suffix
            base_name = f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"
        used_names.add(base_name.lower())
        dest = pass_dir / base_name
        download_to_path(row.s3_key, dest)

    concessionaire_paths = _download_slot_files(
        job, "concessionaire", concessionaire_dir
    )

    job.progress_message = "Running E07 (VC4 pass Loss → metrics → S3)…"
    db.session.commit()

    runner = e7_root / "run_website_e7_job.py"
    if not runner.is_file():
        raise RuntimeError(f"E7 runner script missing: {runner}")

    output_file = output_dir / "e7_vc4_loss.csv"
    env = _build_e4_subprocess_env()
    if concessionaire_paths:
        env["E7_CONCESSIONAIRE_INPUT_FOLDER"] = str(concessionaire_dir)

    cmd = [
        sys.executable,
        str(runner),
        "--pass-folder",
        str(pass_dir),
        "--plaza-identifier",
        job.plaza_identifier,
        "--output-file",
        str(output_file),
        "--update-metrics",
        # Metrics are independent of publishing the downloadable workbook.
        # In particular, E07 must record empty_filter for each issuance month
        # when the pass input produces no VC4 loss rows, even if S3 publishing
        # is disabled for this job.
        "1",
        "--upload-output",
        _job_output_upload_arg(job),
    ]
    child = _popen_job(
        cmd,
        cwd=str(e7_root),
        env=env,
    )
    _register_active_child(child)

    try:
        stdout, _ = child.communicate()
    except Exception:
        _kill_process_tree(child)
        raise

    combined = (stdout or "").strip()
    progress_error = _save_child_output(job, combined)
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"E7 failed with exit code {child.returncode}"
        )
    _raise_progress_write_error(progress_error, label="E7")
    return process_dir, child


def _run_e9_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    plaza = Plaza.query.filter_by(plaza_identifier=job.plaza_identifier).first()
    if plaza is None:
        raise RuntimeError(f"Plaza not found: {job.plaza_identifier}")

    previous_process_name = str(job.process_name or "").strip()
    process_name = f"e9_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = "Downloading E09 ETC files from S3…"
    db.session.commit()

    e9_root = e9_program_root()
    if not e9_root.is_dir():
        raise RuntimeError(f"E9 program folder not found at {e9_root}")

    jobs_root = e9_root / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    etc_dir = process_dir / "etc"
    output_dir = process_dir / "output"
    etc_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    etc_paths = _download_slot_files(job, "etc", etc_dir)
    if not etc_paths:
        raise RuntimeError("No ETC files on this E09 job.")

    job.progress_message = "Running E09 (UNSETTLED totals → metrics → S3)…"
    db.session.commit()

    runner = e9_root / "run_website_e9_job.py"
    if not runner.is_file():
        raise RuntimeError(f"E9 runner script missing: {runner}")

    output_file = output_dir / "e9_unsettled.csv"
    env = _build_e4_subprocess_env()

    child = _popen_job(
        [
            sys.executable,
            str(runner),
            "--etc-folder",
            str(etc_dir),
            "--plaza-identifier",
            job.plaza_identifier,
            "--output-file",
            str(output_file),
            "--update-metrics",
            _publish_arg(),
            "--upload-output",
            _job_output_upload_arg(job),
        ],
        cwd=str(e9_root),
        env=env,
    )
    _register_active_child(child)

    try:
        stdout, _ = child.communicate()
    except Exception:
        _kill_process_tree(child)
        raise

    combined = (stdout or "").strip()
    progress_error = _save_child_output(job, combined)
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"E9 failed with exit code {child.returncode}"
        )
    _raise_progress_write_error(progress_error, label="E9")
    return process_dir, child


def _run_e10_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    previous_process_name = str(job.process_name or "").strip()
    process_name = f"e10_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = "Downloading E10 inputs…"
    db.session.commit()

    e10_root = e10_program_root()
    if not e10_root.is_dir():
        raise RuntimeError(f"E10 program folder not found at {e10_root}")

    jobs_root = e10_root / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    vrn_dir = process_dir / "vrn"
    etc_dir = process_dir / "etc"
    output_dir = process_dir / "output"
    vrn_dir.mkdir(parents=True, exist_ok=True)
    etc_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    vrn_paths = _download_slot_files(job, "vrn", vrn_dir)
    if not vrn_paths:
        raise RuntimeError("No VRN files on this E10 job.")
    etc_paths = _download_slot_files(job, "etc", etc_dir)
    if not etc_paths:
        raise RuntimeError("No ETC files on this E10 job.")
    rates_dir = process_dir / "rates"
    rates_dir.mkdir(parents=True, exist_ok=True)
    rates_paths = _download_slot_files(job, "rates", rates_dir)
    if len(rates_paths) != 1:
        raise RuntimeError("E10 requires exactly one uploaded rates workbook.")

    job.progress_message = (
        "Running E10 (VRN+weight+ETC → E10-A/B/C metrics + segment S3)…"
    )
    db.session.commit()

    runner = e10_root / "run_website_e10_job.py"
    if not runner.is_file():
        raise RuntimeError(f"E10 runner script missing: {runner}")

    output_file = output_dir / "e10_vrn_etc_merged.csv"
    env = _build_e4_subprocess_env()

    child = _popen_job(
        [
            sys.executable,
            str(runner),
            "--vrn-folder",
            str(vrn_dir),
            "--etc-folder",
            str(etc_dir),
            "--plaza-identifier",
            job.plaza_identifier,
            "--rates-file",
            str(rates_paths[0]),
            "--output-file",
            str(output_file),
            "--update-metrics",
            _publish_arg(),
            "--upload-output",
            _job_output_upload_arg(job),
        ],
        cwd=str(e10_root),
        env=env,
    )
    _register_active_child(child)

    try:
        stdout, _ = child.communicate()
    except Exception:
        _kill_process_tree(child)
        raise

    combined = (stdout or "").strip()
    progress_error = _save_child_output(job, combined)
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"E10 failed with exit code {child.returncode}"
        )
    _raise_progress_write_error(progress_error, label="E10")
    return process_dir, child


def _run_e11_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    plaza = Plaza.query.filter_by(plaza_identifier=job.plaza_identifier).first()
    if plaza is None or not str(plaza.plaza_name or "").strip():
        raise RuntimeError(f"Plaza name not found for {job.plaza_identifier}")
    entity_name = str(plaza.entity_name or "").strip()
    if not entity_name:
        entity_map_path = exception_programs_root() / "common" / "plaza_entity_map.json"
        if entity_map_path.is_file():
            try:
                with entity_map_path.open("r", encoding="utf-8") as handle:
                    entity_map = json.load(handle).get(
                        "plaza_identifier_to_entity_name",
                        {},
                    )
                entity_name = str(
                    entity_map.get(job.plaza_identifier, "")
                ).strip()
            except (json.JSONDecodeError, OSError):
                entity_name = ""
    if not entity_name:
        entity_name = str(plaza.plaza_name).strip().lower()
        entity_name = re.sub(r"[\s-]+", "_", entity_name)
    previous_process_name = str(job.process_name or "").strip()
    process_name = f"e11_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = f"Downloading E11 VRN files for {entity_name}…"
    db.session.commit()

    e11_root = e11_program_root()
    if not e11_root.is_dir():
        raise RuntimeError(f"E11 program folder not found at {e11_root}")

    jobs_root = e11_root / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    vrn_dir = process_dir / "vrn"
    output_dir = process_dir / "output"
    vrn_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    vrn_paths = _download_slot_files(job, "vrn", vrn_dir)
    if not vrn_paths:
        raise RuntimeError("No VRN files on this E11 job.")

    job.progress_message = "Running E11 (AVC pivot → metrics → S3)…"
    db.session.commit()

    runner = e11_root / "run_website_e11_job.py"
    if not runner.is_file():
        raise RuntimeError(f"E11 runner script missing: {runner}")

    env = _build_e4_subprocess_env()
    cmd = [
        sys.executable,
        str(runner),
        "--vrn-folder",
        str(vrn_dir),
        "--plaza-identifier",
        job.plaza_identifier,
        "--entity-name",
        entity_name,
        "--output-dir",
        str(output_dir),
        "--update-metrics",
        _publish_arg(),
        "--upload-output",
        _job_output_upload_arg(job),
    ]
    child = _popen_job(
        cmd,
        cwd=str(e11_root),
        env=env,
    )
    _register_active_child(child)

    try:
        stdout, _ = child.communicate()
    except Exception:
        _kill_process_tree(child)
        raise

    combined = (stdout or "").strip()
    progress_error = _save_child_output(job, combined)
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"E11 failed with exit code {child.returncode}"
        )
    e11_output_dir = output_dir / entity_name
    expected_outputs = (
        e11_output_dir / "monthly_right_avc.csv",
        e11_output_dir / f"{entity_name}_avc_accuracy.xlsx",
    )
    missing_outputs = [path.name for path in expected_outputs if not path.is_file()]
    if missing_outputs:
        raise RuntimeError(
            "E11 runner exited successfully but did not create its required "
            f"output file(s) in {e11_output_dir}: {', '.join(missing_outputs)}. "
            "The job is marked failed so missing metrics/output cannot appear "
            "as a successful run."
        )
    if publish_exception_results_enabled():
        from app.models.audit_exception import (
            AuditExceptionMetric,
            AuditExceptionOutputFile,
        )

        started_at = job.started_at or job.created_at
        metric_rows = AuditExceptionMetric.query.filter_by(
            plaza_identifier=job.plaza_identifier,
            exception_type_id=11,
        ).filter(AuditExceptionMetric.updated_at >= started_at).count()
        output_rows = AuditExceptionOutputFile.query.filter_by(
            plaza_identifier=job.plaza_identifier,
            exception_type_id=11,
            is_final_output=True,
        ).filter(AuditExceptionOutputFile.created_at >= started_at).count()
        missing_publish_results = []
        if not metric_rows:
            missing_publish_results.append("E11 percentage metrics")
        if not output_rows:
            missing_publish_results.append("E11 final output record")
        if missing_publish_results:
            raise RuntimeError(
                "E11 runner exited successfully but did not publish "
                f"{', '.join(missing_publish_results)} to the audit exception "
                "tables. The job is marked failed so missing results are not "
                "reported as a successful run."
            )
    _raise_progress_write_error(progress_error, label="E11")
    return process_dir, child


def _run_e15_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    previous_process_name = str(job.process_name or "").strip()
    process_name = f"e15_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = "Downloading E15 inputs…"
    db.session.commit()

    e15_root = e15_program_root()
    if not e15_root.is_dir():
        raise RuntimeError(f"E15 program folder not found at {e15_root}")

    jobs_root = e15_root / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    from_dir = process_dir / "from_plaza"
    vrn_dir = process_dir / "vrn"
    output_dir = process_dir / "output"
    from_dir.mkdir(parents=True, exist_ok=True)
    vrn_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    from_paths = _download_slot_files(job, "from_plaza", from_dir)
    if not from_paths:
        raise RuntimeError("No From-plaza exempt files on this E15 job.")
    vrn_paths = _download_slot_files(job, "vrn", vrn_dir)
    if not vrn_paths:
        raise RuntimeError("No To-plaza VRN files on this E15 job.")
    rates_dir = process_dir / "rates"
    rates_dir.mkdir(parents=True, exist_ok=True)
    rates_paths = _download_slot_files(job, "rates", rates_dir)
    if len(rates_paths) != 1:
        raise RuntimeError("E15 requires exactly one uploaded rates workbook.")

    job.progress_message = (
        "Running E15 (From-To merge → rates → metrics → S3)…"
    )
    db.session.commit()

    runner = e15_root / "run_website_e15_job.py"
    if not runner.is_file():
        raise RuntimeError(f"E15 runner script missing: {runner}")

    output_file = output_dir / "from_to_combined.xlsx"
    env = _build_e4_subprocess_env()
    env["E15_MATCH_MAX_HOURS"] = str(job.e15_match_max_hours if job.e15_match_max_hours is not None else 2)

    cmd = [
        sys.executable,
        str(runner),
        "--from-folder",
        str(from_dir),
        "--vrn-folder",
        str(vrn_dir),
        "--plaza-identifier",
        job.plaza_identifier,
        "--rates-file",
        str(rates_paths[0]),
        "--output-file",
        str(output_file),
        "--update-metrics",
        _publish_arg(),
        "--upload-output",
        _job_output_upload_arg(job),
    ]
    child = _popen_job(
        cmd,
        cwd=str(e15_root),
        env=env,
    )
    _register_active_child(child)

    try:
        stdout, _ = child.communicate()
    except Exception:
        _kill_process_tree(child)
        raise

    combined = (stdout or "").strip()
    progress_error = _save_child_output(job, combined)
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"E15 failed with exit code {child.returncode}"
        )
    _raise_progress_write_error(progress_error, label="E15")
    return process_dir, child


def _run_analytics_vrn_etc_job(job: ExceptionJob) -> tuple[Path, subprocess.Popen | None]:
    plaza = Plaza.query.filter_by(plaza_identifier=job.plaza_identifier).first()
    if plaza is None:
        raise RuntimeError(f"Plaza not found: {job.plaza_identifier}")

    previous_process_name = str(job.process_name or "").strip()
    process_name = f"an_{job.job_uuid.replace('-', '')[:8]}_{uuid.uuid4().hex[:6]}"
    job.process_name = process_name
    job.progress_message = "Downloading VRN/ETC inputs from S3…"
    db.session.commit()

    plaza_root = plaza_db_update_root()
    if not plaza_root.is_dir():
        raise RuntimeError(f"Plaza_db_update folder not found at {plaza_root}")

    jobs_root = plaza_root / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    if previous_process_name and previous_process_name != process_name:
        _safe_rmtree(jobs_root / previous_process_name)

    process_dir = jobs_root / process_name
    vrn_dir = process_dir / "vrn"
    etc_dir = process_dir / "etc"
    vrn_dir.mkdir(parents=True, exist_ok=True)
    etc_dir.mkdir(parents=True, exist_ok=True)

    vrn_paths = _download_slot_files(job, "vrn", vrn_dir)
    etc_paths = _download_slot_files(job, "etc", etc_dir)
    if not vrn_paths and not etc_paths:
        raise RuntimeError("No VRN or ETC files on this analytics job.")

    job.progress_message = (
        "Running plaza ETL ("
        f"{len(vrn_paths)} VRN, {len(etc_paths)} ETC)…"
    )
    db.session.commit()

    runner = plaza_root / "run_website_analytics_job.py"
    if not runner.is_file():
        raise RuntimeError(f"Analytics runner missing: {runner}")

    env = _build_e4_subprocess_env()

    cmd = [
        sys.executable,
        str(runner),
        "--plaza-identifier",
        job.plaza_identifier,
        "--plaza-name",
        str(plaza.plaza_name or "").strip() or job.plaza_identifier,
        "--start-date-limit",
        "2000-01-01",
    ]
    if vrn_paths:
        cmd.extend(["--vrn-folder", str(vrn_dir)])
    if etc_paths:
        cmd.extend(["--etc-folder", str(etc_dir)])

    child = _popen_job(
        cmd,
        cwd=str(plaza_root),
        env=env,
    )
    _register_active_child(child)

    try:
        stdout, _ = child.communicate()
    except Exception:
        _kill_process_tree(child)
        raise

    combined = (stdout or "").strip()
    if combined:
        job.progress_message = (
            "Analytics ETL completed; saving plaza data."
            if child.returncode == 0
            else "Analytics ETL failed; recording error details."
        )
        try:
            db.session.commit()
        except Exception:  # noqa: BLE001
            # Captured ETL logs belong in error_message, not progress_message.
            # A progress-only write must not hide the child's real exit status.
            db.session.rollback()
            logger.exception(
                "Could not save analytics progress for job %s", job.job_uuid
            )
    if child.returncode != 0:
        raise RuntimeError(
            _job_failure_message(combined)
            if combined
            else f"Analytics ETL failed with exit code {child.returncode}"
        )
    return process_dir, child
