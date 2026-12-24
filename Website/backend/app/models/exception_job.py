"""Exception processing jobs (upload inputs → run pipeline → metrics)."""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone

from app.extensions import db


def parse_e15_match_hours(value) -> float:
    if value is None or (isinstance(value, str) and not value.strip()):
        return 2.0
    try:
        hours = float(str(value).strip())
    except ValueError:
        raise ValueError("E15 time difference must be a non-negative number of hours.") from None
    if not math.isfinite(hours) or hours < 0:
        raise ValueError("E15 time difference must be a finite, non-negative number of hours.")
    return hours


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(value: datetime | None) -> str | None:
    """Serialize datetimes as UTC ISO-8601 (…Z). DB stays UTC; UI converts to local."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


JOB_STATUSES = (
    "draft",
    "queued",
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "interrupted",
)


class ExceptionJob(db.Model):
    __tablename__ = "exception_jobs"

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    job_uuid = db.Column(
        db.String(36),
        unique=True,
        nullable=False,
        index=True,
        default=lambda: str(uuid.uuid4()),
    )
    # Catalog key, e.g. full_exempt_e1_e2_e3_e13_e14
    program_code = db.Column(db.String(64), nullable=False, index=True)
    e15_match_max_hours = db.Column(db.Float, nullable=True)
    display_name = db.Column(db.String(255), nullable=True)
    plaza_identifier = db.Column(
        db.String(36),
        db.ForeignKey("plazas.plaza_identifier", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # Key expected by Full Exempt codes_dump / annexure config (e.g. BASSI)
    pipeline_plaza_key = db.Column(db.String(100), nullable=False)
    status = db.Column(db.String(32), nullable=False, default="draft", index=True)
    progress_message = db.Column(db.Text, nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    # Local process folder name under the exempt portal File_Process tree
    process_name = db.Column(db.String(255), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)
    # Exact duration for the most recent completed attempt; UI formats as h/m.
    total_runtime_seconds = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
    )

    files = db.relationship(
        "ExceptionJobFile",
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="ExceptionJobFile.id",
    )
    plaza = db.relationship("Plaza", foreign_keys=[plaza_identifier])

    def update_total_runtime(self) -> None:
        """Record elapsed wall time once this attempt has a finish timestamp."""
        if self.started_at is None or self.finished_at is None:
            self.total_runtime_seconds = None
            return

        started = self.started_at
        finished = self.finished_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if finished.tzinfo is None:
            finished = finished.replace(tzinfo=timezone.utc)
        elapsed = (finished - started).total_seconds()
        self.total_runtime_seconds = max(0, int(round(elapsed)))

    def to_dict(self, *, include_files: bool = True, include_program_in_name: bool = False) -> dict:
        plaza_name = self.plaza.plaza_name if self.plaza else None
        # Name is plaza only — UI appends local-time created_at (DB remains UTC).
        job_name = str(plaza_name or self.pipeline_plaza_key or "Job")
        if include_program_in_name:
            # Short program hint only when the UI lists jobs across programs.
            code = str(self.program_code or "").strip()
            short = {
                "full_exempt_e1_e2_e3_e13_e14": "Exempt Query",
                "e04": "E04",
                "e05_group": "E05",
                "valid_invalid_lookup": "Valid/Invalid",
                "e05": "E05",
                "e06": "E06",
                "e07": "E07",
                "e09": "E09",
                "e10": "E10",
                "e11": "E11",
                "e15": "E15",
            }.get(code, code)
            job_name = f"{short} · {job_name}"

        payload = {
            "id": self.id,
            "job_uuid": self.job_uuid,
            "display_name": self.display_name,
            "job_name": job_name,
            "program_code": self.program_code,
            "e15_match_max_hours": self.e15_match_max_hours,
            "plaza_identifier": self.plaza_identifier,
            "pipeline_plaza_key": self.pipeline_plaza_key,
            "status": self.status,
            "progress_message": self.progress_message,
            "error_message": self.error_message,
            "process_name": self.process_name,
            "started_at": _iso_utc(self.started_at),
            "finished_at": _iso_utc(self.finished_at),
            "total_runtime_seconds": self.total_runtime_seconds,
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
            "plaza_name": plaza_name,
        }
        if include_files:
            payload["files"] = [f.to_dict() for f in self.files]
        return payload



class ExceptionJobFile(db.Model):
    __tablename__ = "exception_job_files"
    __table_args__ = (
        db.UniqueConstraint("job_id", "idr_document_id", name="uq_job_file_idr_document"),
    )

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    job_id = db.Column(
        db.BigInteger,
        db.ForeignKey("exception_jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_job_uuid = db.Column(db.String(36), nullable=True)
    source_job_display_name = db.Column(db.String(255), nullable=True)
    idr_document_id = db.Column(db.BigInteger, nullable=True)
    # e.g. lc_etc, vrn, pass, concessionaire, rates, approved_exemption
    slot = db.Column(db.String(64), nullable=False, index=True)
    original_file_name = db.Column(db.String(512), nullable=False)
    s3_key = db.Column(db.String(1024), nullable=False)
    file_url = db.Column(db.String(2048), nullable=True)
    file_size_bytes = db.Column(db.BigInteger, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utc_now)

    job = db.relationship("ExceptionJob", back_populates="files")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "job_id": self.job_id,
            "source_job_uuid": self.source_job_uuid,
            "source_job_display_name": self.source_job_display_name,
            "idr_document_id": self.idr_document_id,
            "slot": self.slot,
            "original_file_name": self.original_file_name,
            "s3_key": self.s3_key,
            "file_url": self.file_url,
            "file_size_bytes": (
                int(self.file_size_bytes) if self.file_size_bytes is not None else None
            ),
            "created_at": _iso_utc(self.created_at),
        }
