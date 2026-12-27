import datetime as dt
import os
import unittest
from unittest.mock import patch

import db
import run_hour
from tdtu.snapshot import FetchResult, PortalSnapshot
from user_sync import SyncResult, _diff_summary, sync_one_user


class UserSyncNotificationTests(unittest.TestCase):
    def test_morning_job_fails_when_a_user_sync_fails(self) -> None:
        user = db.User(telegram_id=123, mssv="123", encrypted_pass="encrypted")
        with patch.object(run_hour, "_load_dotenv"), patch.object(db, "get_all_active_users", return_value=[user]), patch.object(db, "log_sync"), patch("user_sync.sync_one_user", return_value=SyncResult(error="portal unavailable")):
            with self.assertRaisesRegex(RuntimeError, "1 user"):
                run_hour.run_morning_sync()

    def test_failed_schedule_does_not_save_snapshot(self) -> None:
        user = db.User(telegram_id=123, mssv="123", encrypted_pass="encrypted", google_refresh_token="token", google_calendar_id="calendar")
        snapshot = PortalSnapshot(schedule=FetchResult(success=False, data=None, error="portal unavailable"))
        with patch("crypto.decrypt", return_value="password"), patch("tdtu.fetch_portal_snapshot", return_value=snapshot), patch.object(db, "save_snapshot") as save:
            result = sync_one_user(user)
        self.assertIn("portal unavailable", result.error)
        save.assert_not_called()

    def test_missing_calendar_is_reported(self) -> None:
        user = db.User(telegram_id=123, mssv="123", encrypted_pass="encrypted")
        self.assertIn("Google Calendar", sync_one_user(user).error)

    def test_morning_sync_uses_exact_portal_window_and_users_calendar(self):
        user = db.User(123, "mssv", "encrypted", google_refresh_token="token", google_calendar_id="calendar")
        start = dt.datetime(2027, 1, 4, tzinfo=dt.timezone(dt.timedelta(hours=7)))
        window = (start, start + dt.timedelta(weeks=3))
        rows = [{"subject_name": "Web", "session_date": "2027-01-11"}]
        snapshot = PortalSnapshot(schedule=FetchResult(True, rows), schedule_window=window)
        with (
            patch.dict(os.environ, {"TARGET_SEMESTER": "", "CRAWLER_WEEKS_AHEAD": "2"}),
            patch("time_utils.local_today", return_value=dt.date(2026, 12, 27)),
            patch("crypto.decrypt", return_value="password"),
            patch("tdtu.fetch_portal_snapshot", return_value=snapshot) as fetch,
            patch("elearning.PlaywrightElearningCrawler", side_effect=RuntimeError("offline")),
            patch.object(db, "get_snapshot", return_value=None),
            patch.object(db, "save_snapshot") as save,
            patch.object(db, "update_last_sync"),
            patch("google_oauth.get_calendar_service") as service,
            patch("calendar_sync.sync_crawled_data_to_google_calendar", return_value=("", True)) as sync,
        ):
            result = sync_one_user(user)
        self.assertIsNone(result.error)
        self.assertEqual(result.schedule_count, 1)
        fetch.assert_called_once_with(
            "mssv", "password", weeks_ahead=3, selected_semester=None,
            expected_week_start=dt.date(2026, 12, 21),
        )
        sync.assert_called_once_with(
            rows, None, student_id="mssv", deadlines=None, deadline_window=None,
            schedule_window=window, calendar_service=service.return_value, calendar_id="calendar",
        )
        save.assert_called_once()

    def test_check_only_counts_sessions_without_writes_or_notifications(self):
        user = db.User(123, "mssv", "encrypted")
        start = dt.datetime(2027, 1, 4, tzinfo=dt.timezone.utc)
        snapshot = PortalSnapshot(
            schedule=FetchResult(True, [{"subject_name": "Web"}]),
            schedule_window=(start, start + dt.timedelta(weeks=1)),
        )
        with (
            patch.object(run_hour, "_load_dotenv"),
            patch.object(db, "get_all_active_users", return_value=[user]),
            patch("crypto.decrypt", return_value="password"),
            patch("user_sync.fetch_user_snapshot", return_value=snapshot) as fetch,
            patch.object(db, "save_snapshot") as save,
            patch.object(db, "log_sync") as log,
            patch("calendar_sync.sync_crawled_data_to_google_calendar") as sync,
            patch("notifier.send_change_notification") as notify,
            self.assertLogs("run_hour", level="INFO") as logs,
        ):
            run_hour.run_schedule_check()
        fetch.assert_called_once_with("mssv", "password")
        self.assertIn("sessions=1", logs.output[-1])
        self.assertNotIn("mssv", logs.output[-1])
        for action in (save, log, sync, notify):
            action.assert_not_called()

    def test_check_fails_if_no_schedule_window_was_verified(self):
        user = db.User(123, "mssv", "encrypted")
        snapshot = PortalSnapshot(schedule=FetchResult(True, []))
        with (
            patch.object(run_hour, "_load_dotenv"),
            patch.object(db, "get_all_active_users", return_value=[user]),
            patch("crypto.decrypt", return_value="password"),
            patch("user_sync.fetch_user_snapshot", return_value=snapshot),
            self.assertRaisesRegex(RuntimeError, "Timetable check failed"),
        ):
            run_hour.run_schedule_check()

    def test_new_absence_is_reported_with_details(self) -> None:
        old = {
            "schedule": [
                {
                    "subject_name": "Lập trình Web",
                    "session_date": "2026-09-29",
                    "start_time": "14:25:00",
                    "end_time": "17:05:00",
                    "room": "B202",
                    "status": "scheduled",
                }
            ]
        }
        new = [
            {
                "subject_name": "Lập trình Web",
                "session_date": "2026-09-29",
                "start_time": "14:25:00",
                "end_time": "17:05:00",
                "room": "B202",
                "status": "absent",
            }
        ]

        summary = _diff_summary(old, new, [])

        self.assertIn("- Báo vắng: 1 tiết", summary)
        self.assertIn("Lập trình Web", summary)
        self.assertIn("29/09/2026", summary)
        self.assertIn("GV báo vắng", summary)

    def test_same_absence_is_not_reported_as_new(self) -> None:
        schedule = [
            {
                "subject_name": "Lập trình Web",
                "session_date": "2026-09-29",
                "start_time": "14:25:00",
                "room": "B202",
                "status": "absent",
            }
        ]

        summary = _diff_summary({"schedule": schedule}, schedule, [])

        self.assertNotIn("Báo vắng", summary)
        self.assertIn("Có thay đổi trong lịch", summary)


if __name__ == "__main__":
    unittest.main()
