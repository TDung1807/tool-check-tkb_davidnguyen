"""
Portal Snapshot Service for shared single-login portal sync cycles.
Ensures one authentication session per hourly sync with per-operation FetchResult models.
"""

import datetime as dt
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

import time_utils
from tdtu.client import TDTUClient, sanitize_url
from tdtu.exams.service import fetch_exam_schedule_http
from tdtu.exceptions import TDTUError
from tdtu.schedule.service import fetch_schedule_batch_http, get_current_semester_http
from tdtu.semester import resolve_target_semester

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass
class FetchResult(Generic[T]):
    """Represents the outcome of an individual crawler operation."""

    success: bool
    data: T | None
    error: str | None = None
    source: str = "http"


@dataclass
class PortalSnapshot:
    """Represents a complete authenticated crawl snapshot with isolated per-operation results."""

    semester: FetchResult[str] = field(default_factory=lambda: FetchResult(success=False, data=None))
    schedule: FetchResult[list[dict[str, Any]]] = field(default_factory=lambda: FetchResult(success=False, data=None))
    exams: FetchResult[list[dict[str, Any]]] = field(default_factory=lambda: FetchResult(success=False, data=None))
    schedule_window: tuple[dt.datetime, dt.datetime] | None = None


def resolve_crawler_weeks_ahead() -> int:
    """Number of future weeks, excluding the current week."""
    raw = (os.environ.get("CRAWLER_WEEKS_AHEAD") or "2").strip()
    try:
        return min(12, max(0, int(raw)))
    except ValueError:
        logger.warning("Invalid CRAWLER_WEEKS_AHEAD=%r, using 2.", raw)
        return 2


def fetch_portal_snapshot(
    student_id: str,
    password: str,
    weeks_ahead: int | None = None,
    selected_semester: str | None = None,
    expected_week_start: dt.date | None = None,
    *,
    schedule_only: bool = False,
) -> PortalSnapshot:
    """
    Perform a complete hourly portal sync using ONE login session.
    Isolated per-operation error handling so failure in exams does NOT discard schedule.
    The Telegram preview only needs the timetable and skips the other page requests.
    """
    logger.info("[tdtu.snapshot] Starting single-login portal snapshot")
    snapshot = PortalSnapshot()
    target_sem = resolve_target_semester(selected_semester)

    try:
        auth_started = time.perf_counter()
        with TDTUClient(student_id=student_id, password=password) as client:
            if schedule_only:
                logger.info("[tdtu.snapshot.timing] authentication_ms=%.1f", (time.perf_counter() - auth_started) * 1000)
            if not schedule_only:
                # 1. Semester operation
                try:
                    sem = get_current_semester_http(client)
                    snapshot.semester = FetchResult(success=True, data=sem, source="http")
                except Exception as exc:
                    err_msg = sanitize_url(exc)
                    logger.warning("[tdtu.snapshot] Semester HTTP fetch failed: %s", err_msg)
                    snapshot.semester = FetchResult(success=False, data=None, error=err_msg, source="http")

                # Choosing a future timetable can change the exam semester in this session.
                # Read the default exam tabs before changing the timetable filter.
                try:
                    exams = fetch_exam_schedule_http(
                        client,
                        selected_semester=target_sem,
                    )
                    snapshot.exams = FetchResult(success=True, data=exams, source="http")
                except Exception as exc:
                    err_msg = sanitize_url(exc)
                    logger.warning("[tdtu.snapshot] Exam HTTP fetch failed: %s", err_msg)
                    snapshot.exams = FetchResult(success=False, data=None, error=err_msg, source="http")

            # Schedule operation
            try:
                schedule_started = time.perf_counter()
                batch = fetch_schedule_batch_http(
                    client,
                    selected_semester=target_sem,
                    max_weeks=weeks_ahead,
                    expected_week_start=expected_week_start,
                )
                start = dt.datetime.combine(batch.week_start, dt.time.min, tzinfo=time_utils.local_now().tzinfo)
                snapshot.schedule_window = (start, start + dt.timedelta(weeks=max(1, weeks_ahead or 1)))
                snapshot.schedule = FetchResult(success=True, data=batch.rows, source="http")
                if schedule_only:
                    logger.info("[tdtu.snapshot.timing] schedule_ms=%.1f", (time.perf_counter() - schedule_started) * 1000)
            except Exception as exc:
                err_msg = sanitize_url(exc)
                logger.warning("[tdtu.snapshot] Schedule HTTP fetch failed: %s", err_msg)
                snapshot.schedule = FetchResult(success=False, data=None, error=err_msg, source="http")

    except TDTUError as exc:
        err_msg = sanitize_url(exc)
        logger.warning("[tdtu.snapshot] Client authentication / connection failed: %s", err_msg)
        snapshot.semester = FetchResult(success=False, data=None, error=err_msg, source="http")
        snapshot.schedule = FetchResult(success=False, data=None, error=err_msg, source="http")
        snapshot.exams = FetchResult(success=False, data=None, error=err_msg, source="http")
    except Exception as exc:
        err_msg = sanitize_url(f"Unexpected error: {exc}")
        logger.error("[tdtu.snapshot] Unexpected error during portal snapshot: %s", err_msg)
        snapshot.semester = FetchResult(success=False, data=None, error=err_msg, source="http")
        snapshot.schedule = FetchResult(success=False, data=None, error=err_msg, source="http")
        snapshot.exams = FetchResult(success=False, data=None, error=err_msg, source="http")

    return snapshot
