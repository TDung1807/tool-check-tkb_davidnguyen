"""
run_hour.py – Hourly data collection and sync orchestrator.

This script runs the data-collection pipeline:

    1. Crawl the TDTU portal for the latest timetable.
    2. Push raw crawler results directly to Google Calendar.
    3. Finish after Calendar reconciliation.

Modes:
    python run_hour.py            – Legacy single-user sync (uses env vars)
    python run_hour.py --morning  – Multi-user morning sync (uses Supabase DB)
    python run_hour.py --check    – Read-only timetable check without notifications

Can be scheduled to run hourly via cron, Railway Scheduled Jobs, or similar.
The multi-user morning mode sends change notifications through ``notifier.py``.
The old single-user notification entrypoint is no longer part of production.
"""

import datetime as dt
import logging
import os
import sys
import time

import time_utils


# -----------------------------------------------------------------------
# Logging
# -----------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)

logger = logging.getLogger(__name__)


def _load_dotenv() -> None:
    """Load .env file into os.environ when running locally."""
    try:
        from dotenv import load_dotenv  # type: ignore[import]

        loaded = load_dotenv()
        if loaded:
            logger.info(".env file loaded successfully.")
    except ImportError:
        pass


def _handle_error(context: str, exc: Exception) -> None:
    """Log error and send alert if possible."""
    error_msg = f"{context}: {exc}"
    logger.exception(error_msg)

    try:
        from notifier import send_error_alert

        send_error_alert(error_msg)
    except Exception as alert_exc:
        logger.error(
            "Could not send error alert: %s",
            alert_exc,
        )

    sys.exit(1)


def _log_step_elapsed(
    step_name: str,
    started_at: float,
) -> None:
    """Log how long a step took in seconds."""
    elapsed = time.perf_counter() - started_at

    logger.info(
        "%s finished in %.2fs",
        step_name,
        elapsed,
    )


def _adjust_schedule_window_for_crawled_sessions(
    schedule: list[dict] | None,
    schedule_window: tuple[dt.datetime, dt.datetime],
    weeks_ahead: int,
    timezone: dt.tzinfo | None,
) -> tuple[dt.datetime, dt.datetime]:
    """Recompute schedule_window from crawled session_date bounds when sessions fall outside today's window."""
    if not schedule:
        return schedule_window

    dates: list[dt.date] = []
    for row in schedule:
        raw_date = row.get("session_date")
        if isinstance(raw_date, str) and raw_date.strip():
            try:
                dates.append(dt.date.fromisoformat(raw_date.strip()))
            except ValueError:
                continue

    if not dates:
        return schedule_window

    win_start_date = schedule_window[0].date()
    win_end_date = schedule_window[1].date()
    if all(win_start_date <= d < win_end_date for d in dates):
        return schedule_window

    earliest_monday = min(dates) - dt.timedelta(days=min(dates).weekday())
    latest_monday = max(dates) - dt.timedelta(days=max(dates).weekday())
    new_end = max(
        latest_monday + dt.timedelta(weeks=1),
        earliest_monday + dt.timedelta(weeks=weeks_ahead + 1),
    )
    adjusted = (
        dt.datetime.combine(earliest_monday, dt.time.min, tzinfo=timezone),
        dt.datetime.combine(new_end, dt.time.min, tzinfo=timezone),
    )
    logger.info(
        "Adjusted schedule reconciliation window for crawled sessions: %s -> %s",
        adjusted[0].isoformat(),
        adjusted[1].isoformat(),
    )
    return adjusted


# -----------------------------------------------------------------------
# Multi-user morning sync (NEW)
# -----------------------------------------------------------------------


def run_schedule_check() -> None:
    """Exercise the real portal path without updating Calendar, DB or Telegram."""
    import crypto
    import db
    from user_sync import fetch_user_snapshot

    _load_dotenv()
    users = db.get_all_active_users()
    if not users:
        raise RuntimeError("No active users to check")

    failed = empty = sessions = exams = 0
    for user in users:
        try:
            snapshot = fetch_user_snapshot(user.mssv, crypto.decrypt(user.encrypted_pass))
        except Exception as exc:
            logger.error("Could not check timetable (%s)", type(exc).__name__)
            failed += 1
            continue
        if not snapshot.schedule.success or snapshot.schedule.data is None or not snapshot.schedule_window:
            failed += 1
            continue
        rows = snapshot.schedule.data
        sessions += len(rows)
        empty += int(not rows)
        exams += len(snapshot.exams.data or [])

    logger.info(
        "Read-only check: users=%d, sessions=%d, exams=%d, empty=%d, failed=%d",
        len(users), sessions, exams, empty, failed,
    )
    if failed:
        raise RuntimeError("Timetable check failed")


def run_morning_sync() -> None:
    """Crawl all active users, sync Calendar, notify only on changes.

    This is triggered by ``python run_hour.py --morning`` or the
    GitHub Actions Morning Schedule Sync workflow.
    """
    _load_dotenv()

    import db
    from notifier import send_change_notification
    from user_sync import sync_one_user

    users = db.get_all_active_users()
    logger.info("Morning sync: %d active user(s)", len(users))

    if not users:
        logger.info("No active users found. Nothing to do.")
        return

    success_count = 0
    change_count = 0
    fail_count = 0

    for user in users:
        started = time.perf_counter()
        try:
            result = sync_one_user(user)

            if result.error:
                logger.error(
                    "Sync error for user %s: %s", user.telegram_id, result.error
                )
                db.log_sync(user.telegram_id, "failed", result.error, sync_type="morning")
                fail_count += 1
                continue

            if result.has_changes:
                logger.info("Schedule changed (%d classes, %d exams)", result.schedule_count, result.exam_count)
                try:
                    send_change_notification(user.telegram_id, result.changes_summary)
                except Exception as notify_exc:
                    logger.warning(
                        "Could not send change notification to user %s: %s",
                        user.telegram_id,
                        notify_exc,
                    )
                db.log_sync(
                    user.telegram_id, "success", result.changes_summary, sync_type="morning"
                )
                change_count += 1
            else:
                db.log_sync(
                    user.telegram_id, "no_change", "Không có thay đổi", sync_type="morning"
                )

            success_count += 1

        except Exception as exc:
            logger.exception("Unexpected error syncing user %s", user.telegram_id)
            try:
                db.log_sync(user.telegram_id, "failed", str(exc)[:500], sync_type="morning")
            except Exception:
                pass
            fail_count += 1

        elapsed = time.perf_counter() - started
        logger.info(
            "User %s sync took %.2fs", user.telegram_id, elapsed
        )

    logger.info(
        "=== Morning sync complete: %d success, %d changed, %d failed ===",
        success_count,
        change_count,
        fail_count,
    )
    if fail_count:
        raise RuntimeError(f"Morning sync failed for {fail_count} user(s)")


# -----------------------------------------------------------------------
# Legacy single-user sync
# -----------------------------------------------------------------------


def run_hourly_sync() -> None:
    """Execute the crawler and synchronize successful results to Calendar."""
    _load_dotenv()

    student_id = os.environ.get("STUDENT_ID")
    password = os.environ.get("PASSWORD")

    # -------------------------------------------------------------------
    # Pre-check & Step 1:
    # Crawl using shared portal snapshot (1 login)
    # -------------------------------------------------------------------

    step_started = time.perf_counter()

    logger.info(
        "Step 1: Crawling schedule & exam data from TDTU portal"
    )

    try:
        from tdtu import fetch_portal_snapshot
        from tdtu.semester import resolve_target_semester

        from tdtu.snapshot import resolve_crawler_weeks_ahead

        weeks_ahead = resolve_crawler_weeks_ahead()
        today = time_utils.local_today()
        week_start_date = today - dt.timedelta(days=today.weekday())
        timezone = time_utils.local_now().tzinfo
        window_start = dt.datetime.combine(week_start_date, dt.time.min, tzinfo=timezone)
        schedule_window = (window_start, window_start + dt.timedelta(weeks=weeks_ahead + 1))

        logger.debug(
            "Crawler will fetch current week + %d future week(s).",
            weeks_ahead,
        )

        # None has an important meaning here:
        #
        # None:
        #   crawler could not reliably determine the current data.
        #   Calendar must PRESERVE existing events for that source.
        #
        # []:
        #   crawler completed successfully and confirmed that there
        #   are currently zero rows.
        #   Calendar may reconcile/delete stale events.
        schedule = None
        exams = None

        http_required = (
            os.environ
            .get("TDTU_HTTP_REQUIRED", "")
            .lower()
            in ("true", "1", "yes")
        )

        # ---------------------------------------------------------------
        # Attempt shared single-login HTTP snapshot
        # ---------------------------------------------------------------

        target_sem = resolve_target_semester()
        if target_sem:
            logger.info("TARGET_SEMESTER override active: %s", target_sem)
        expected_week_start = None if target_sem else week_start_date

        snapshot = fetch_portal_snapshot(
            student_id,
            password,
            weeks_ahead=1 + weeks_ahead,
            selected_semester=target_sem,
            expected_week_start=expected_week_start,
        )

        # ---------------------------------------------------------------
        # 1. Semester logging
        # ---------------------------------------------------------------

        if snapshot.semester.success and snapshot.semester.data:
            logger.info(
                "Active semester on portal: %s",
                snapshot.semester.data,
            )

        else:
            if http_required:
                raise RuntimeError(
                    "Semester HTTP fetch failed while "
                    "TDTU_HTTP_REQUIRED=true: "
                    f"{snapshot.semester.error}"
                )

            try:
                from crawler import _get_current_semester_playwright

                sem = _get_current_semester_playwright(
                    student_id,
                    password,
                )

                logger.info(
                    "Active semester on portal "
                    "(Playwright fallback): %s",
                    sem,
                )

            except Exception as exc:
                logger.warning(
                    "Could not determine active semester: %s",
                    exc,
                )

        # ---------------------------------------------------------------
        # 2. Schedule operation
        # ---------------------------------------------------------------

        if snapshot.schedule.success:
            schedule = snapshot.schedule.data

            logger.info(
                "Schedule HTTP crawler returned %d row(s).",
                len(schedule)
                if schedule is not None
                else 0,
            )

        else:
            if http_required:
                raise RuntimeError(
                    "Schedule HTTP fetch failed while "
                    "TDTU_HTTP_REQUIRED=true: "
                    f"{snapshot.schedule.error}"
                )

            logger.warning(
                "Schedule HTTP crawler failed (%s); "
                "triggering Playwright fallback...",
                snapshot.schedule.error,
            )

            try:
                from crawler import _fetch_schedule_playwright

                schedule = _fetch_schedule_playwright(
                    student_id,
                    password,
                    weeks_ahead=weeks_ahead,
                    expected_week_start=expected_week_start,
                )

                logger.info(
                    "Schedule Playwright fallback "
                    "returned %d row(s).",
                    len(schedule),
                )

            except Exception:
                logger.exception(
                    "Schedule Playwright fallback failed; "
                    "preserving existing schedule data."
                )

                # IMPORTANT:
                # None means Calendar must NOT delete existing
                # schedule events.
                schedule = None

        # ---------------------------------------------------------------
        # 3. Exam operation
        # ---------------------------------------------------------------

        if snapshot.exams.success:
            exams = snapshot.exams.data

            logger.info(
                "Exam HTTP crawler returned %d row(s).",
                len(exams)
                if exams is not None
                else 0,
            )

        else:
            if http_required:
                raise RuntimeError(
                    "Exam HTTP fetch failed while "
                    "TDTU_HTTP_REQUIRED=true: "
                    f"{snapshot.exams.error}"
                )

            logger.warning(
                "Exam HTTP crawler failed (%s); "
                "triggering Playwright fallback...",
                snapshot.exams.error,
            )

            try:
                from crawler import (
                    _fetch_exam_schedule_from_portal,
                )

                fallback_exams = (
                    _fetch_exam_schedule_from_portal(
                        student_id,
                        password,
                        weeks_ahead=weeks_ahead,
                    )
                )

                if fallback_exams:
                    # Playwright successfully found exam data.
                    exams = fallback_exams

                    logger.info(
                        "Exam Playwright fallback "
                        "returned %d row(s).",
                        len(exams),
                    )

                else:
                    # IMPORTANT:
                    #
                    # HTTP already failed.
                    #
                    # Therefore Playwright returning [] is not
                    # trustworthy enough to conclude:
                    #
                    # "There are definitely no exams."
                    #
                    # It could simply be an error page / incomplete
                    # page / upstream TDTU failure.
                    #
                    # Use None so calendar_sync does NOT manage the
                    # exam source in this run and therefore preserves
                    # existing exam events.
                    exams = None

                    logger.warning(
                        "Exam Playwright fallback returned 0 rows "
                        "after HTTP exam fetch failed; "
                        "preserving existing exam data."
                    )

            except Exception:
                logger.exception(
                    "Exam Playwright fallback failed; "
                    "preserving existing exam data."
                )

                exams = None

        # ---------------------------------------------------------------
        # 4. eLearning deadline operation
        # ---------------------------------------------------------------

        elearning_deadlines = None
        deadline_window = None

        try:
            from elearning import PlaywrightElearningCrawler

            elearning_crawler = (
                PlaywrightElearningCrawler()
            )

            crawl_res = (
                elearning_crawler.crawl_deadlines(
                    student_id,
                    password,
                )
            )

            elearning_deadlines = crawl_res.items

            deadline_window = (
                crawl_res.window_start,
                crawl_res.window_end,
            )

            logger.info(
                "eLearning deadline crawler "
                "returned %d row(s).",
                len(elearning_deadlines),
            )

        except Exception:
            logger.exception(
                "eLearning deadline crawl failed; "
                "continuing without a deadline update."
            )

            # Same fail-safe principle:
            #
            # None means:
            # "we do not know the current deadline state"
            #
            # Calendar must preserve existing deadline events.
            elearning_deadlines = None
            deadline_window = None

    except Exception as exc:
        logger.exception(
            "Step 1 failed after %.2fs",
            time.perf_counter() - step_started,
        )

        _handle_error(
            "Crawler failed",
            exc,
        )

        return

    _log_step_elapsed(
        "Step 1",
        step_started,
    )

    # -------------------------------------------------------------------
    # Step 2:
    # Direct Google Calendar sync
    # -------------------------------------------------------------------

    # Use raw crawler results so Calendar is updated immediately
    # after crawling.

    step_started = time.perf_counter()

    logger.info(
        "Step 2: Syncing raw crawler data directly "
        "to Google Calendar"
    )

    try:
        from calendar_sync import (
            sync_crawled_data_to_google_calendar,
        )

        schedule_window = snapshot.schedule_window or _adjust_schedule_window_for_crawled_sessions(
            schedule,
            schedule_window,
            weeks_ahead,
            timezone,
        )

        if schedule is not None:
            logger.info(
                "Schedule reconciliation window: %s -> %s",
                schedule_window[0].isoformat(),
                schedule_window[1].isoformat(),
            )

        _, did_sync = (
            sync_crawled_data_to_google_calendar(
                schedule,
                exams,
                student_id=student_id,
                deadlines=elearning_deadlines,
                deadline_window=deadline_window,
                schedule_window=schedule_window if schedule is not None else None,
            )
        )

        if did_sync:
            logger.info(
                "Google Calendar sync complete."
            )

        else:
            # did_sync=False can mean more than just missing
            # credentials. For example, all crawler sources may
            # have failed and therefore there is intentionally
            # nothing safe to reconcile.
            logger.info(
                "Google Calendar sync skipped; "
                "no eligible crawler data or "
                "Calendar configuration was unavailable."
            )

    except Exception as exc:
        logger.exception(
            "Step 2 failed after %.2fs",
            time.perf_counter() - step_started,
        )

        _handle_error(
            "Google Calendar sync failed",
            exc,
        )

        return

    _log_step_elapsed(
        "Step 2",
        step_started,
    )

    logger.info(
        "=== Hourly data collection and sync complete. ==="
    )


if __name__ == "__main__":
    if "--check" in sys.argv:
        run_schedule_check()
    elif "--morning" in sys.argv:
        run_morning_sync()
    else:
        run_hourly_sync()
