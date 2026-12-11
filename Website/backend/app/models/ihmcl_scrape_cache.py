"""Shared IHMCL scrape cache objects stored in S3."""

from __future__ import annotations

from datetime import datetime, timezone

from app.extensions import db


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class IhmclScrapeCacheFile(db.Model):
    """Database index for shared, short-lived IHMCL scrape cache files."""

    __tablename__ = "ihmcl_scrape_cache_files"

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    source_job_uuid = db.Column(db.String(36), nullable=True, index=True)
    original_file_name = db.Column(db.String(512), nullable=False)
    s3_key = db.Column(db.String(1024), nullable=False, unique=True)
    file_size_bytes = db.Column(db.BigInteger, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utc_now, index=True)

    def __repr__(self) -> str:
        return (
            f"<IhmclScrapeCacheFile id={self.id} "
            f"source_job_uuid={self.source_job_uuid!r} "
            f"file={self.original_file_name!r}>"
        )
