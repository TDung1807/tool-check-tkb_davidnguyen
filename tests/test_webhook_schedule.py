"""Schedule requests must use the caller's portal and Calendar independently."""

import datetime as dt
import unittest
from unittest.mock import patch

import db
import webhook_app as app
from tdtu import FetchResult, PortalSnapshot


class WebhookScheduleTests(unittest.TestCase):
    def setUp(self):
        self.user = db.User(
            telegram_id=123,
            mssv="student",
            encrypted_pass="encrypted",
            google_refresh_token="refresh",
            google_calendar_id="student@example.test",
        )
        self.rows = [{"session_date": "2026-12-22", "subject_name": "CSDL", "start_period": 1, "end_period": 3}]
        self.mock("webhook_app._load_env", return_value=("token", "", "secret"))
        self.mock("webhook_app.db.get_user", return_value=self.user)
        self.mock("webhook_app.crypto.decrypt", return_value="password")
        self.mock("webhook_app._telegram_post")
        self.today = self.mock("webhook_app.local_today", return_value=dt.date(2026, 12, 27))
        self.fetch = self.mock(
            "webhook_app.fetch_portal_snapshot",
            return_value=PortalSnapshot(schedule=FetchResult(True, self.rows)),
        )
        self.calendar = self.mock("webhook_app.get_calendar_service")
        self.sync = self.mock("webhook_app.sync_schedule_week_to_google_calendar")
        self.send = self.mock("webhook_app._send_text")
        self.keyboard = self.mock("webhook_app._send_text_with_keyboard")
        for state in (app._SCHEDULE_PREVIEWS, app._ADD_FORM_STATES):
            reset = patch.dict(state, clear=True)
            reset.start()
            self.addCleanup(reset.stop)

    def mock(self, name, **kwargs):
        patcher = patch(name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def request(self, text):
        message = {"chat": {"id": 123, "type": "private"}}
        if text.startswith("/"):
            payload = {"message": {**message, "text": text}}
        else:
            payload = {"callback_query": {"id": "test", "message": message, "data": text}}
        self.assertEqual(app.telegram_webhook(payload, "secret"), {"ok": True})

    def sync_button(self):
        return self.keyboard.call_args.args[3]["inline_keyboard"][0][0]["callback_data"]

    def test_schedule_day_reads_callers_calendar(self):
        read = self.mock("webhook_app.fetch_events_from_calendar", return_value=(self.rows, [], []))
        self.request("/schedule 22/12/2026")
        read.assert_called_once_with(
            dt.date(2026, 12, 22),
            calendar_service=self.calendar.return_value,
            calendar_id=self.user.google_calendar_id,
        )
        self.assertIn("CSDL", self.send.call_args.args[2])
        self.fetch.assert_not_called()

    def test_week_preview_reads_portal_without_opening_calendar(self):
        self.request("/schedule")
        self.fetch.assert_called_once_with(
            "student", "password", weeks_ahead=1, expected_week_start=dt.date(2026, 12, 21), schedule_only=True,
        )
        self.calendar.assert_not_called()
        text = self.keyboard.call_args.args[2]
        self.assertIn("21/12/2026–27/12/2026", text)
        self.assertIn("CSDL", text)
        self.assertIn("06:50–09:20", text)

    def test_webhook_acknowledges_before_slow_portal_request(self):
        import asyncio
        from fastapi import BackgroundTasks

        tasks = BackgroundTasks()
        update = {"message": {"chat": {"id": 123, "type": "private"}, "text": "/schedule"}}
        self.assertEqual(app.telegram_webhook(update, "secret", tasks), {"ok": True})
        self.fetch.assert_not_called()
        asyncio.run(tasks())
        self.fetch.assert_called_once()
        self.assertIn("CSDL", self.keyboard.call_args.args[2])

    def test_menu_without_google_link_is_read_only(self):
        self.user.google_refresh_token = None
        self.request(app.MENU_SCHEDULE_CALLBACK)
        self.assertIn("CSDL", self.send.call_args.args[2])
        self.calendar.assert_not_called()
        self.keyboard.assert_not_called()

    def test_future_term_shows_and_syncs_only_displayed_week(self):
        self.rows[0]["session_date"] = "2027-01-01"
        start = dt.datetime(2026, 12, 28, tzinfo=dt.timezone(dt.timedelta(hours=7)))
        self.fetch.return_value.schedule_window = (start, start + dt.timedelta(weeks=1))
        self.request(app.MENU_SCHEDULE_CALLBACK)
        self.calendar.assert_not_called()
        self.sync.assert_not_called()
        text = self.keyboard.call_args.args[2]
        self.assertIn("28/12/2026–03/01/2027", text)
        self.assertIn("sắp tới", text)
        button = self.sync_button()
        self.request(button)
        self.request(button)
        self.sync.assert_called_once_with(
            self.rows, dt.date(2026, 12, 28), dt.date(2027, 1, 3), "student",
            calendar_service=self.calendar.return_value,
            calendar_id=self.user.google_calendar_id,
        )

    def test_empty_schedule_does_not_offer_sync(self):
        self.rows.clear()
        self.request("/schedule")
        self.assertIn("chưa có buổi học", self.send.call_args.args[2])
        self.keyboard.assert_not_called()
        self.sync.assert_not_called()

    def test_failed_refresh_invalidates_previous_preview(self):
        self.request("/schedule")
        button = self.sync_button()
        self.fetch.return_value = PortalSnapshot(schedule=FetchResult(False, None, "lost session"))
        with self.assertLogs("webhook_app", level="ERROR"):
            self.request("/schedule")
        self.assertIn("Không lấy được", self.send.call_args.args[2])
        self.request(button)
        self.sync.assert_not_called()

    def test_invalid_past_or_mixed_week_rows_are_not_synced(self):
        for dates in (["2026-12-01"], ["bad date"], ["2026-12-22", "2026-12-28"]):
            with self.subTest(dates=dates), self.assertLogs("webhook_app", level="ERROR"):
                self.rows[:] = [{"session_date": day} for day in dates]
                self.request("/schedule")
                self.assertIn("Không lấy được", self.send.call_args.args[2])
                self.keyboard.assert_not_called()

    def test_previous_week_button_cannot_modify_calendar(self):
        self.request("/schedule")
        self.today.return_value = dt.date(2026, 12, 28)
        self.request(self.sync_button())
        self.sync.assert_not_called()

    def test_changed_student_cannot_sync_previous_preview(self):
        self.request("/schedule")
        self.user.mssv = "another-student"
        self.request(self.sync_button())
        self.sync.assert_not_called()

    def test_add_confirmation_keeps_per_user_calendar_and_reminder(self):
        insert = self.mock("webhook_app.insert_calendar_event")
        for action in ("/done", app.ADD_FORM_DONE_CALLBACK):
            with self.subTest(action=action):
                app._ADD_FORM_STATES["123"] = {
                    "step": "confirm", "date": "01/01/2027", "job": "Họp nhóm",
                    "time": "09:00", "end_time": "10:30", "reminder_minutes": 30,
                }
                self.request(action)
                insert.assert_called_once()
                kwargs = insert.call_args.kwargs
                self.assertEqual(kwargs["calendar_id"], self.user.google_calendar_id)
                self.assertIs(kwargs["calendar_service"], self.calendar.return_value)
                self.assertEqual(kwargs["end_time"], "10:30")
                self.assertEqual(kwargs["reminder_minutes"], 30)
                insert.reset_mock()
