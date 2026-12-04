"""Shared settings for background job execution."""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

DEFAULT_EXCEPTION_JOB_MAX_PARALLEL = 4


def exception_job_max_parallel() -> int:
    """Return the configured number of exception jobs allowed at once."""
    raw = os.getenv("EXCEPTION_JOB_MAX_PARALLEL", "").strip()
    if not raw:
        return DEFAULT_EXCEPTION_JOB_MAX_PARALLEL
    try:
        return max(1, int(raw))
    except ValueError:
        logger.warning(
            "Invalid EXCEPTION_JOB_MAX_PARALLEL=%r; using default %s",
            raw,
            DEFAULT_EXCEPTION_JOB_MAX_PARALLEL,
        )
        return DEFAULT_EXCEPTION_JOB_MAX_PARALLEL
