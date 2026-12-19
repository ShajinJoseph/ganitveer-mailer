"""Tests for the date-windowed, cursor-based bounce sweep.

No real Zoho credentials or network calls: requests is mocked and message
timestamps are synthetic. Run with either `python -m unittest discover -s tests`
or `python -m pytest tests`.
"""

import contextlib
import io
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import bounce_parser  # noqa: E402
import zoho_mail  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {"Content-Type": "application/json"}

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class SweepWindowTests(unittest.TestCase):
    NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)

    def test_first_run_falls_back_to_plain_lookback_window(self):
        since = bounce_parser.compute_sweep_since(None, self.NOW, 7)
        self.assertEqual(since, self.NOW - timedelta(days=7))

    def test_cursor_minus_one_day_overlap_is_used_when_newer_than_lookback(self):
        cursor = self.NOW - timedelta(days=2)
        since = bounce_parser.compute_sweep_since(cursor, self.NOW, 7)
        self.assertEqual(since, cursor - timedelta(days=1))

    def test_lookback_floor_wins_when_cursor_is_very_old(self):
        cursor = self.NOW - timedelta(days=30)
        since = bounce_parser.compute_sweep_since(cursor, self.NOW, 7)
        self.assertEqual(since, self.NOW - timedelta(days=7))

    def test_cursor_sql_timestamp_format_is_parsed_as_utc(self):
        cursor = "2026-12-16 12:00:00"  # SQLite datetime('now') shape
        since = bounce_parser.compute_sweep_since(cursor, self.NOW, 7)
        self.assertEqual(since, datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc))

    def test_unparseable_cursor_falls_back_to_lookback(self):
        since = bounce_parser.compute_sweep_since("not-a-date", self.NOW, 3)
        self.assertEqual(since, self.NOW - timedelta(days=3))

    def test_lookback_env_default_and_override(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bounce_parser._load_lookback_days(), 7)
        with mock.patch.dict(os.environ, {"BOUNCE_LOOKBACK_DAYS": "3"}):
            self.assertEqual(bounce_parser._load_lookback_days(), 3)
        with mock.patch.dict(os.environ, {"BOUNCE_LOOKBACK_DAYS": "0"}):
            self.assertEqual(bounce_parser._load_lookback_days(), 7)
        with mock.patch.dict(os.environ, {"BOUNCE_LOOKBACK_DAYS": "abc"}):
            self.assertEqual(bounce_parser._load_lookback_days(), 7)


class TimestampFilterTests(unittest.TestCase):
    def test_parse_timestamp_shapes(self):
        expected = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(zoho_mail.parse_timestamp(_ms(expected)), expected)
        self.assertEqual(zoho_mail.parse_timestamp(int(expected.timestamp())), expected)
        self.assertEqual(zoho_mail.parse_timestamp("2026-12-18T12:00:00Z"), expected)
        self.assertEqual(zoho_mail.parse_timestamp("2026-12-18 12:00:00"), expected)

    def test_client_side_filter_excludes_old_and_keeps_new(self):
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        since = now - timedelta(days=2)
        old = {"messageId": "old", "receivedTime": _ms(now - timedelta(days=10))}
        fresh = {"messageId": "new", "receivedTime": _ms(now - timedelta(hours=1))}
        no_ts = {"messageId": "nots"}
        self.assertFalse(zoho_mail.message_within_window(old, since))
        self.assertTrue(zoho_mail.message_within_window(fresh, since))
        # Missing timestamp is kept (fail-open) so response-shape changes can't hide bounces.
        self.assertTrue(zoho_mail.message_within_window(no_ts, since))

    def test_search_sends_received_time_and_filters_old_results(self):
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        since = now - timedelta(days=2)
        payload = {
            "data": [
                {"messageId": "old", "receivedTime": _ms(now - timedelta(days=30))},
                {"messageId": "new", "receivedTime": str(_ms(now - timedelta(hours=2)))},
            ]
        }
        resp = FakeResponse(payload=payload)
        with mock.patch.object(zoho_mail.requests, "get", return_value=resp) as get:
            results = zoho_mail.search_messages(
                "tok", "acct", "https://mail.zoho.in", "subject:delivery::inclspamtrash:true",
                received_since=since,
            )
        self.assertEqual([m["messageId"] for m in results], ["new"])
        get.assert_called_once()
        url = get.call_args.args[0]
        params = get.call_args.kwargs["params"]
        self.assertEqual(url, "https://mail.zoho.in/api/accounts/acct/messages/search")
        self.assertEqual(params["searchKey"], "subject:delivery::inclspamtrash:true")
        self.assertEqual(params["receivedTime"], _ms(since))
        self.assertEqual(params["start"], 0)
        self.assertEqual(params["limit"], zoho_mail.SEARCH_LIMIT)

    def test_search_omits_received_time_without_since(self):
        resp = FakeResponse(payload={"data": []})
        with mock.patch.object(zoho_mail.requests, "get", return_value=resp) as get:
            zoho_mail.search_messages("tok", "acct", "https://mail.zoho.in", "subject:delivery")
        self.assertNotIn("receivedTime", get.call_args.kwargs["params"])

    def test_search_raise_on_error_flag(self):
        resp = FakeResponse(status_code=500, text="server error")
        with mock.patch.object(zoho_mail.requests, "get", return_value=resp):
            # Default stays best-effort (returns collected results/empty).
            self.assertEqual(
                zoho_mail.search_messages(
                    "tok", "acct", "https://mail.zoho.in", "subject:delivery"
                ),
                [],
            )
            with self.assertRaises(RuntimeError):
                zoho_mail.search_messages(
                    "tok", "acct", "https://mail.zoho.in", "subject:delivery",
                    raise_on_error=True,
                )


class BounceSweepMainTests(unittest.TestCase):
    def _run_main(self, accounts, get_handler, post_handler, search_handler,
                  content_handler):
        env = {
            "RAILWAY_API_URL": "https://railway.example.test",
            "CRON_SECRET": "cron-secret",
            "BOUNCE_LOOKBACK_DAYS": "7",
        }
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(bounce_parser, "ACCOUNTS", accounts), \
                mock.patch.object(bounce_parser.requests, "get", side_effect=get_handler), \
                mock.patch.object(bounce_parser.requests, "post", side_effect=post_handler) as post, \
                mock.patch.object(bounce_parser, "_refresh_access_token",
                                  side_effect=lambda acct: f"tok-{acct['label']}"), \
                mock.patch.object(bounce_parser, "_get_account_id",
                                  side_effect=lambda tok: (f"acct-{tok}", "https://mail.zoho.in")), \
                mock.patch.object(bounce_parser, "_search_messages",
                                  side_effect=search_handler), \
                mock.patch.object(bounce_parser, "_get_message_content",
                                  side_effect=content_handler):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = bounce_parser.main()
        return rc, post.call_args_list, out.getvalue()

    @staticmethod
    def _account(label, mailbox):
        return {
            "label": label,
            "mailbox": mailbox,
            "client_id": "C",
            "client_secret": "S",
            "refresh_token": "R",
        }

    def test_only_new_messages_are_fetched_and_cursors_advanced(self):
        now = datetime.now(timezone.utc)
        old_ts = now - timedelta(days=10)
        new_ts = now - timedelta(hours=1)
        cursor_recent = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")

        accounts = [
            self._account("one", "one@example.test"),
            self._account("two", "two@example.test"),
        ]
        searched = []
        fetched = []

        def fake_get(url, **kwargs):
            self.assertTrue(url.endswith("/cron/mailbox-sweeps"))
            self.assertEqual(kwargs["headers"]["X-Cron-Secret"], "cron-secret")
            return FakeResponse(payload=[
                {"mailbox": "one@example.test", "last_swept_at": cursor_recent,
                 "last_message_id": None, "updated_at": cursor_recent},
            ])

        def fake_post(url, **kwargs):
            if url.endswith("/cron/mark-bounced"):
                return FakeResponse(payload={"status": "bounced"})
            return FakeResponse(payload={"success": True})

        def fake_search(token, account_id, base, search_key, received_since=None):
            if search_key.startswith("subject:mailer-daemon"):
                searched.append((token, received_since))
                return [
                    {"messageId": f"{token}-old", "folderId": "f",
                     "receivedTime": _ms(old_ts)},
                    {"messageId": f"{token}-new", "folderId": "f",
                     "receivedTime": _ms(new_ts)},
                ]
            return []

        def fake_content(token, account_id, message_id, folder_id, base):
            fetched.append(message_id)
            return "Final-Recipient: rfc822;dead@school.edu.in"

        rc, post_calls, _out = self._run_main(
            accounts, fake_get, fake_post, fake_search, fake_content
        )
        self.assertEqual(rc, 0)

        # Old candidates returned by an API that ignored receivedTime must not
        # be content-fetched; only the newer one per mailbox is.
        self.assertEqual(
            sorted(fetched),
            ["tok-one-new", "tok-two-new"],
        )
        self.assertNotIn("tok-one-old", fetched)
        self.assertNotIn("tok-two-old", fetched)

        # since for mailbox one uses cursor-1day (~3 days ago); mailbox two has
        # no cursor and uses the 7-day lookback floor.
        since_by_token = {tok: since for tok, since in searched}
        self.assertLess(abs((since_by_token["tok-one"] - (now - timedelta(days=3))).total_seconds()), 15)
        self.assertLess(abs((since_by_token["tok-two"] - (now - timedelta(days=7))).total_seconds()), 15)

        cursor_posts = [
            c.kwargs["json"] for c in post_calls
            if c.args[0].endswith("/cron/mailbox-sweeps")
        ]
        self.assertEqual({p["mailbox"] for p in cursor_posts},
                         {"one@example.test", "two@example.test"})
        for p in cursor_posts:
            self.assertTrue(p["last_swept_at"].endswith("Z"))
            self.assertIn("last_message_id", p)

        marked_posts = [
            c.kwargs["json"] for c in post_calls
            if c.args[0].endswith("/cron/mark-bounced")
        ]
        self.assertTrue(marked_posts)

    def test_failed_mailbox_does_not_advance_its_cursor(self):
        now = datetime.now(timezone.utc)
        accounts = [
            self._account("bad", "bad@example.test"),
            self._account("good", "good@example.test"),
        ]

        def fake_get(url, **kwargs):
            return FakeResponse(payload=[])

        def fake_post(url, **kwargs):
            return FakeResponse(payload={"success": True})

        def fake_search(token, account_id, base, search_key, received_since=None):
            if token == "tok-bad":
                raise RuntimeError("zoho search exploded")
            if search_key.startswith("subject:mailer-daemon"):
                return [{"messageId": "good-new", "folderId": "f",
                         "receivedTime": _ms(now - timedelta(hours=1))}]
            return []

        def fake_content(token, account_id, message_id, folder_id, base):
            return ""

        rc, post_calls, _out = self._run_main(
            accounts, fake_get, fake_post, fake_search, fake_content
        )
        self.assertEqual(rc, 0)
        cursor_posts = [
            c.kwargs["json"] for c in post_calls
            if c.args[0].endswith("/cron/mailbox-sweeps")
        ]
        self.assertEqual([p["mailbox"] for p in cursor_posts], ["good@example.test"])


class BounceClassificationTests(unittest.TestCase):
    def test_classify_soft_and_hard_from_smtp_codes(self):
        soft = bounce_parser.classify_bounce(
            "Diagnostic-Code: smtp; 421 4.4.2 Connection timed out, try later"
        )
        self.assertEqual(soft["bounce_type"], "soft")
        self.assertIn("421", soft["bounce_reason"])
        self.assertIn("timed out", soft["bounce_reason"])

        hard = bounce_parser.classify_bounce(
            "550 5.1.1 The email account that you tried to reach does not exist."
        )
        self.assertEqual(hard["bounce_type"], "hard")
        self.assertIn("550", hard["bounce_reason"])

        enhanced_only = bounce_parser.classify_bounce("Status: 4.7.1 Try again later")
        self.assertEqual(enhanced_only["bounce_type"], "soft")

    def test_unparseable_bounce_defaults_to_hard(self):
        info = bounce_parser.classify_bounce(
            "Delivery failed permanently for reasons unknown"
        )
        self.assertEqual(info["bounce_type"], "hard")
        self.assertEqual(info["bounce_reason"],
                         "Delivery failed permanently for reasons unknown")
        self.assertEqual(bounce_parser.classify_bounce(""),
                         {"bounce_type": "hard", "bounce_reason": ""})

    def test_reason_is_whitespace_collapsed_and_capped(self):
        info = bounce_parser.classify_bounce("451  4.3.0   " + "x" * 900)
        self.assertEqual(info["bounce_type"], "soft")
        self.assertLessEqual(len(info["bounce_reason"]),
                             bounce_parser.MAX_BOUNCE_REASON_LENGTH)
        self.assertNotIn("  ", info["bounce_reason"])

    def test_mark_bounced_posts_classification_fields(self):
        with mock.patch.object(bounce_parser, "_BASE_URL",
                               "https://railway.example.test/api/gv-mailer"), \
                mock.patch.object(bounce_parser, "_CRON_SECRET", "cron-secret"), \
                mock.patch.object(
                    bounce_parser.requests, "post",
                    return_value=FakeResponse(status_code=200, payload={"status": "bounced"}),
                ) as post:
            result = bounce_parser._mark_bounced(
                "dead@school.edu.in", bounce_type="soft",
                bounce_reason="421 timeout",
            )
        self.assertEqual(result, "marked")
        self.assertEqual(post.call_args.kwargs["json"], {
            "email": "dead@school.edu.in",
            "bounce_type": "soft",
            "bounce_reason": "421 timeout",
        })

    def test_main_sends_soft_classification_and_hard_wins_on_conflict(self):
        now = datetime.now(timezone.utc)
        account = {
            "label": "one", "mailbox": "one@example.test",
            "client_id": "C", "client_secret": "S", "refresh_token": "R",
        }

        def fake_get(url, **kwargs):
            return FakeResponse(payload=[])

        def fake_post(url, **kwargs):
            return FakeResponse(payload={"status": "bounced"})

        def fake_search(token, account_id, base, search_key, received_since=None):
            if search_key.startswith("subject:mailer-daemon"):
                return [
                    {"messageId": "m-soft", "folderId": "f",
                     "receivedTime": _ms(now - timedelta(hours=2))},
                    {"messageId": "m-hard", "folderId": "f",
                     "receivedTime": _ms(now - timedelta(hours=1))},
                ]
            return []

        def fake_content(token, account_id, message_id, folder_id, base):
            if message_id == "m-soft":
                return ("421 4.4.2 temporary failure\n"
                        "Final-Recipient: rfc822;temp@school.edu.in")
            return ("550 5.1.1 user unknown\n"
                    "Final-Recipient: rfc822;temp@school.edu.in")

        env = {
            "RAILWAY_API_URL": "https://railway.example.test",
            "CRON_SECRET": "cron-secret",
            "BOUNCE_LOOKBACK_DAYS": "7",
        }
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(bounce_parser, "ACCOUNTS", [account]), \
                mock.patch.object(bounce_parser.requests, "get", side_effect=fake_get), \
                mock.patch.object(bounce_parser.requests, "post", side_effect=fake_post) as post, \
                mock.patch.object(bounce_parser, "_refresh_access_token",
                                  side_effect=lambda acct: "tok"), \
                mock.patch.object(bounce_parser, "_get_account_id",
                                  side_effect=lambda tok: ("acct", "https://mail.zoho.in")), \
                mock.patch.object(bounce_parser, "_search_messages",
                                  side_effect=fake_search), \
                mock.patch.object(bounce_parser, "_get_message_content",
                                  side_effect=fake_content):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = bounce_parser.main()
        self.assertEqual(rc, 0)
        marked = [
            c.kwargs["json"] for c in post.call_args_list
            if c.args[0].endswith("/cron/mark-bounced")
        ]
        self.assertEqual(len(marked), 1)
        self.assertEqual(marked[0]["email"], "temp@school.edu.in")
        self.assertEqual(marked[0]["bounce_type"], "hard")
        self.assertIn("550", marked[0]["bounce_reason"])

if __name__ == "__main__":
    unittest.main()
