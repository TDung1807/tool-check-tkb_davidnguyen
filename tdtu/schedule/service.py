"""
Schedule service for orchestrating HTTP timetable retrieval and semester selection.
"""

import datetime as dt
import logging
import time
from typing import Any, NamedTuple

from bs4 import BeautifulSoup

from tdtu.client import TDTUClient
from tdtu.exceptions import TDTUProtocolError
from tdtu.schedule.parser import (
    _deduplicate_schedule,
    parse_active_semester,
    parse_semester_options,
    parse_week_start,
    parse_weekly_grid_table,
)
from tdtu.semester import (
    find_next_semester_options,
    is_near_semester_end,
    resolve_target_semester,
)

logger = logging.getLogger(__name__)


def get_current_semester_http(client: TDTUClient) -> str:
    """Retrieve current active semester string from portal via HTTP."""
    page = client.open_schedule_page()
    semester = parse_active_semester(page.html)
    if not semester:
        raise TDTUProtocolError("Active semester string could not be resolved from portal page")
    logger.info("[tdtu.schedule] Active semester resolved: %s", semester)
    return semester


def _select_and_verify_semester(page: Any, target_sem: str) -> dict[str, Any]:
    """Select semester via ThoiKhoaBieu1$cboHocKy postback and strictly verify selection."""
    options = parse_semester_options(page.html)
    if not options:
        raise TDTUProtocolError(f"Requested schedule semester {target_sem!r} but dropdown control is missing on page")

    # Numeric option values can also occur inside another option's year.
    target_opt = next((o for o in options if o["value"] == target_sem), None)
    if not target_opt:
        target_opt = next((o for o in options if o["text"].casefold() == target_sem.casefold()), None)
    if not target_opt:
        matches = [o for o in options if target_sem.casefold() in o["text"].casefold()]
        if len(matches) == 1:
            target_opt = matches[0]

    if not target_opt:
        raise TDTUProtocolError(f"Requested schedule semester {target_sem!r} not found in dropdown options")

    if not target_opt.get("selected"):
        logger.info("[tdtu.schedule] Switching semester to: %s (value=%s)", target_opt["text"], target_opt["value"])
        page.postback(
            event_target="ThoiKhoaBieu1$cboHocKy",
            extra={"ThoiKhoaBieu1$cboHocKy": target_opt["value"]},
        )

    options_after = parse_semester_options(page.html)
    if not options_after:
        raise TDTUProtocolError("Schedule semester select control missing after postback")
    selected_opt = next((o for o in options_after if o.get("selected")), None)
    if not selected_opt:
        raise TDTUProtocolError("No schedule semester option is currently selected after postback")

    sem_val = selected_opt["value"]
    sem_txt = selected_opt["text"].strip()
    if sem_val != target_opt["value"]:
        raise TDTUProtocolError(
            f"Schedule semester postback failed to select {target_sem!r} (currently selected: {sem_txt!r}, value={sem_val!r})"
        )
    return selected_opt


class ScheduleBatch(NamedTuple):
    """Keep the verified start even when the first week has no classes."""

    rows: list[dict[str, Any]]
    week_start: dt.date


def _crawl_weekly_schedule(
    page: Any,
    sid: str,
    max_weeks: int | None,
    expected_week_start: dt.date | None,
) -> ScheduleBatch:
    """Switch to weekly view and crawl up to max_weeks consecutive weeks."""
    selected = next((o for o in parse_semester_options(page.html) if o["selected"]), None)
    fields = {"ThoiKhoaBieu1$radChonLua": "radXemTKBTheoTuan"}
    if selected:
        fields["ThoiKhoaBieu1$cboHocKy"] = selected["value"]
    # A semester change can return a populated weekly grid directly. Posting
    # the same radio button again clears that grid on the TDTU portal.
    soup = BeautifulSoup(page.html, "html.parser")
    grid = soup.select_one("table[id*=tbTKBTheoTuan] tr")
    week_entries = None
    if grid is None:
        weekly_radio = soup.select_one('input[id*=radXemTKBTheoTuan][checked]')
        if weekly_radio:
            started = time.perf_counter()
            week_entries = parse_weekly_grid_table(page.html, student_id=sid)
            logger.info("[tdtu.schedule.timing] existing_grid_parse_ms=%.1f", (time.perf_counter() - started) * 1000)
            if week_entries is not None:
                grid = weekly_radio
    if grid is None:
        if "radXemTKBTheoTuan" not in page.html:
            raise TDTUProtocolError("Weekly schedule control 'radXemTKBTheoTuan' missing from schedule page")
        started = time.perf_counter()
        page.postback(
            event_target="ThoiKhoaBieu1$radXemTKBTheoTuan",
            extra=fields,
        )
        logger.info("[tdtu.schedule.timing] weekly_view_ms=%.1f", (time.perf_counter() - started) * 1000)
    started = time.perf_counter()
    if week_entries is None:
        week_entries = parse_weekly_grid_table(page.html, student_id=sid)
    if week_entries is None:
        raise TDTUProtocolError("Weekly schedule grid table missing or malformed on initial weekly view page")
    first_week_start = parse_week_start(page.html)
    logger.info("[tdtu.schedule.timing] weekly_parse_ms=%.1f", (time.perf_counter() - started) * 1000)
    if expected_week_start is not None and first_week_start != expected_week_start:
        raise TDTUProtocolError(
            f"Schedule starts at {first_week_start}, expected {expected_week_start}"
        )

    entries: list[dict[str, Any]] = list(week_entries)

    weeks_to_fetch = max_weeks if (max_weeks and max_weeks > 1) else 1
    for week_idx in range(1, weeks_to_fetch):
        if "btnTuanSau" not in page.html:
            raise TDTUProtocolError(f"Cannot reach schedule week +{week_idx}; next-week control is missing")
        logger.debug("[tdtu.schedule] Navigating to week +%d via btnTuanSau", week_idx)
        page.postback(
            event_target="ThoiKhoaBieu1$btnTuanSau",
            extra={**fields, "ThoiKhoaBieu1$btnTuanSau": ">>"},
        )
        actual_week_start = parse_week_start(page.html)
        expected_next_week = first_week_start + dt.timedelta(weeks=week_idx)
        if actual_week_start != expected_next_week:
            raise TDTUProtocolError(
                f"Schedule week +{week_idx} starts at {actual_week_start}, expected {expected_next_week}"
            )
        w_entries = parse_weekly_grid_table(page.html, student_id=sid)
        if w_entries is None:
            raise TDTUProtocolError(f"Weekly schedule grid table missing or malformed on week +{week_idx} postback page")
        entries.extend(w_entries)

    rows = _deduplicate_schedule(entries)
    logger.info(
        "[tdtu.schedule] Checked %d week(s) from %s: %d sessions (%d in first week)",
        weeks_to_fetch, first_week_start, len(rows), len(week_entries),
    )
    return ScheduleBatch(rows, first_week_start)


def fetch_schedule_http(
    client: TDTUClient,
    selected_semester: str | None = None,
    max_weeks: int | None = None,
    expected_week_start: dt.date | None = None,
) -> list[dict[str, Any]]:
    """Compatibility API for callers that only need the timetable rows."""
    return fetch_schedule_batch_http(client, selected_semester, max_weeks, expected_week_start).rows


def fetch_schedule_batch_http(
    client: TDTUClient,
    selected_semester: str | None = None,
    max_weeks: int | None = None,
    expected_week_start: dt.date | None = None,
) -> ScheduleBatch:
    """
    Fetch schedule entries via authenticated HTTP.
    Optionally switches semester if selected_semester or TARGET_SEMESTER is specified.
    Near semester end, automatically tries next semester(s) if the current one is empty.
    Weekly view is authoritative: raises TDTUProtocolError if weekly control is missing
    or grid table is missing/malformed.
    """
    started = time.perf_counter()
    page = client.open_schedule_page()
    logger.info("[tdtu.schedule.timing] open_page_ms=%.1f", (time.perf_counter() - started) * 1000)
    sid = client.student_id
    target_sem = resolve_target_semester(selected_semester)

    if target_sem:
        started = time.perf_counter()
        _select_and_verify_semester(page, target_sem)
        logger.info("[tdtu.schedule.timing] select_semester_ms=%.1f", (time.perf_counter() - started) * 1000)
        expected_week_start = None

    initial_options = parse_semester_options(page.html)
    batch = _crawl_weekly_schedule(page, sid, max_weeks, expected_week_start)

    if not target_sem and not batch.rows:
        options = parse_semester_options(page.html) or initial_options
        current_opt = next((o for o in options if o.get("selected")), None)
        if not is_near_semester_end(current_semester=current_opt["text"] if current_opt else ""):
            return batch
        for candidate in find_next_semester_options(options, current_opt):
            started = time.perf_counter()
            page = client.open_schedule_page()
            logger.info("[tdtu.schedule.timing] rollover_open_page_ms=%.1f", (time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            _select_and_verify_semester(page, candidate["value"])
            logger.info("[tdtu.schedule.timing] rollover_select_ms=%.1f", (time.perf_counter() - started) * 1000)
            following = _crawl_weekly_schedule(page, sid, max_weeks, expected_week_start=None)
            if following.rows:
                logger.info("[tdtu.schedule] Auto-switched to %s", candidate["text"])
                batch = following
                break

    logger.info("[tdtu.schedule] Fetched %d weekly schedule entries via HTTP", len(batch.rows))
    return batch
