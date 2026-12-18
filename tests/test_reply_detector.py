"""Tests for the date-windowed, cursor-based reply detector.

No real Zoho credentials or network calls: requests is mocked and message
timestamps/contents are synthetic. Run with either
`python -m unittest discover -s tests` or `python -m pytest tests`.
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

import reply_detector  # noqa: E402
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


def _mime(from_addr, subject="Re: GanitVeer", extra_headers="", body="Yes, interested."):
    lines = [
        f"From: {from_addr}",
        "To: ganitveer@ganitveeroutreach.in",
        f"Subject: {subject}",
    ]
    if extra_headers:
        lines.extend(extra_headers.strip().splitlines())
    lines.append("")
    lines.append(body)
    return "\r\n".join(lines)


class ReplyWindowTests(unittest.TestCase):
    NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)

    def test_default_lookback_is_fourteen_days(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(reply_detector._load_lookback_days(), 14)
        self.assertEqual(reply_detector.DEFAULT_LOOKBACK_DAYS, 14)

    def test_lookback_env_override_and_invalid_fallbacks(self):
        with mock.patch.dict(os.environ, {"REPLY_LOOKBACK_DAYS": "21"}):
            self.assertEqual(reply_detector._load_lookback_days(), 21)
        with mock.patch.dict(os.environ, {"REPLY_LOOKBACK_DAYS": "0"}):
            self.assertEqual(reply_detector._load_lookback_days(), 14)
        with mock.patch.dict(os.environ, {"REPLY_LOOKBACK_DAYS": "abc"}):
            self.assertEqual(reply_detector._load_lookback_days(), 14)

    def test_first_run_falls_back_to_plain_lookback_window(self):
        since = reply_detector.compute_sweep_since(None, self.NOW, 14)
        self.assertEqual(since, self.NOW - timedelta(days=14))

    def test_cursor_minus_one_day_overlap_beats_lookback_floor(self):
        cursor = self.NOW - timedelta(days=2)
        since = reply_detector.compute_sweep_since(cursor, self.NOW, 14)
        self.assertEqual(since, cursor - timedelta(days=1))

    def test_lookback_floor_wins_when_cursor_is_older(self):
        cursor = self.NOW - timedelta(days=30)
        since = reply_detector.compute_sweep_since(cursor, self.NOW, 14)
        self.assertEqual(since, self.NOW - timedelta(days=14))

    def test_cursor_sql_timestamp_shape_and_unparseable_fallback(self):
        since = reply_detector.compute_sweep_since(
            "2026-12-16 12:00:00", self.NOW, 14
        )
        self.assertEqual(since, datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc))
        since_bad = reply_detector.compute_sweep_since("not-a-date", self.NOW, 14)
        self.assertEqual(since_bad, self.NOW - timedelta(days=14))


class HeaderAndExclusionTests(unittest.TestCase):
    def test_extracts_in_reply_to_preferred_over_references(self):
        content = _mime(
            "Principal <principal@school.edu.in>",
            extra_headers=(
                "In-Reply-To: <direct@example.test>\r\n"
                "References: <root@example.test> <direct@example.test>"
            ),
        )
        headers = reply_detector.parse_message_headers(content)
        self.assertEqual(
            reply_detector.extract_from_address(headers),
            "principal@school.edu.in",
        )
        self.assertEqual(
            reply_detector.extract_reply_message_id(headers),
            "<direct@example.test>",
        )

    def test_references_fallback_takes_newest_parent_id(self):
        content = _mime(
            "teacher@school.edu.in",
            extra_headers="References: <oldest@example.test> <sent@example.test>",
        )
        headers = reply_detector.parse_message_headers(content)
        self.assertEqual(
            reply_detector.extract_reply_message_id(headers),
            "<sent@example.test>",
        )

    def test_no_reply_headers_yields_none_message_id(self):
        content = _mime("admin@school.edu.in")
        headers = reply_detector.parse_message_headers(content)
        self.assertIsNone(reply_detector.extract_reply_message_id(headers))

    def test_summary_fields_used_when_content_lacks_headers(self):
        headers = reply_detector.parse_message_headers(
            "Just body text",
            {
                "fromAddress": "Name <Admin@School.edu.in>",
                "subject": "Re: Hello",
                "inReplyTo": "<sent@example.test>",
            },
        )
        self.assertEqual(
            reply_detector.extract_from_address(headers), "admin@school.edu.in"
        )
        self.assertEqual(
            reply_detector.extract_reply_message_id(headers), "<sent@example.test>"
        )

    def test_own_domain_and_bounce_classification(self):
        self.assertTrue(
            reply_detector._is_own_domain("ganitveer@ganitveeroutreach.in")
        )
        self.assertTrue(reply_detector._is_own_domain("x@ganitveer.com"))
        self.assertFalse(reply_detector._is_own_domain("teacher@school.edu.in"))

        self.assertTrue(
            reply_detector._is_bounce_subject("Undelivered Mail Returned to Sender")
        )
        self.assertTrue(
            reply_detector._is_bounce_subject("Re: Delivery Status Notification")
        )
        self.assertFalse(reply_detector._is_bounce_subject("Re: Partnership with school"))
        self.assertTrue(
            reply_detector._is_bounce_sender("MAILER-DAEMON@example.test")
        )
        self.assertTrue(
            reply_detector.is_bounce_message(
                "Re: Hello", "someone@school.edu.in",
                "Final-Recipient: rfc822; dead@school.edu.in",
            )
        )
        self.assertFalse(
            reply_detector.is_bounce_message(
                "Re: Hello", "teacher@school.edu.in",
                "Thanks for reaching out, let's schedule a call.",
            )
        )


class ReplySweepMainTests(unittest.TestCase):
    def _run_main(self, accounts, get_handler, post_handler, search_handler,
                  content_handler):
        env = {
            "RAILWAY_API_URL": "https://railway.example.test",
            "CRON_SECRET": "cron-secret",
            "REPLY_LOOKBACK_DAYS": "14",
        }
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(reply_detector, "ACCOUNTS", accounts), \
                mock.patch.object(reply_detector.requests, "get", side_effect=get_handler), \
                mock.patch.object(reply_detector.requests, "post", side_effect=post_handler) as post, \
                mock.patch.object(reply_detector, "_refresh_access_token",
                                  side_effect=lambda acct: f"tok-{acct['label']}"), \
                mock.patch.object(reply_detector, "_get_account_id",
                                  side_effect=lambda tok: (f"acct-{tok}", "https://mail.zoho.in")), \
                mock.patch.object(reply_detector, "_search_messages",
                                  side_effect=search_handler), \
                mock.patch.object(reply_detector, "_get_message_content",
                                  side_effect=content_handler):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = reply_detector.main()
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

    def test_reply_window_exclusions_and_cursor_kind(self):
        now = datetime.now(timezone.utc)
        old_ts = now - timedelta(days=20)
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
            self.assertEqual(kwargs["params"], {"kind": "reply"})
            return FakeResponse(payload=[
                {"mailbox": "one@example.test", "kind": "reply",
                 "last_swept_at": cursor_recent, "last_message_id": None,
                 "updated_at": cursor_recent},
                # A legacy bounce cursor for mailbox two must be ignored.
                {"mailbox": "two@example.test", "kind": "bounce",
                 "last_swept_at": cursor_recent, "last_message_id": None,
                 "updated_at": cursor_recent},
            ])

        def fake_post(url, **kwargs):
            if url.endswith("/cron/mark-replied"):
                return FakeResponse(payload={"status": "replied"})
            return FakeResponse(payload={"success": True})

        def fake_search(token, account_id, base, search_key, received_since=None):
            if token == "tok-one":
                searched.append(("one", received_since, search_key))
                return [
                    {"messageId": "old", "folderId": "f",
                     "receivedTime": _ms(old_ts),
                     "fromAddress": "old@school.edu.in"},
                    {"messageId": "own", "folderId": "f",
                     "receivedTime": _ms(new_ts),
                     "fromAddress": "GanitVeer <ganitveer@ganitveeroutreach.in>"},
                    {"messageId": "bounce-subj", "folderId": "f",
                     "receivedTime": _ms(new_ts),
                     "subject": "Undelivered Mail Returned to Sender",
                     "fromAddress": "someone@school.edu.in"},
                    {"messageId": "reply-hdr", "folderId": "f",
                     "receivedTime": _ms(new_ts)},
                    {"messageId": "reply-ref", "folderId": "f",
                     "receivedTime": _ms(new_ts)},
                    {"messageId": "reply-email", "folderId": "f",
                     "receivedTime": _ms(new_ts)},
                    {"messageId": "bounce-body", "folderId": "f",
                     "receivedTime": _ms(new_ts)},
                ]
            searched.append(("two", received_since, search_key))
            return []

        def fake_content(token, account_id, message_id, folder_id, base):
            fetched.append(message_id)
            if message_id == "reply-hdr":
                return _mime(
                    "Principal <principal@school.edu.in>",
                    extra_headers=(
                        "In-Reply-To: <sent-1@example.test>\r\n"
                        "References: <older@x.test> <sent-1@example.test>"
                    ),
                )
            if message_id == "reply-ref":
                return _mime(
                    "teacher@school2.edu.in",
                    extra_headers="References: <old@x.test> <sent-2@example.test>",
                )
            if message_id == "reply-email":
                return _mime("admin@school3.edu.in")
            if message_id == "bounce-body":
                return _mime(
                    "weird@school4.edu.in",
                    body="Final-Recipient: rfc822; dead@school.edu.in",
                )
            raise AssertionError(f"unexpected content fetch {message_id}")

        rc, post_calls, out = self._run_main(
            accounts, fake_get, fake_post, fake_search, fake_content
        )
        self.assertEqual(rc, 0, out)

        # Own-domain and bounce-subject messages are excluded before content fetch;
        # old messages are never fetched.
        self.assertEqual(
            sorted(fetched), ["bounce-body", "reply-email", "reply-hdr", "reply-ref"]
        )
        self.assertNotIn("old", fetched)
        self.assertNotIn("own", fetched)
        self.assertNotIn("bounce-subj", fetched)

        # Search window: mailbox one uses cursor-1day (~3 days), mailbox two has
        # only a bounce cursor so it falls back to the 14-day reply lookback.
        since_by_label = {label: since for label, since, _ in searched}
        self.assertLess(
            abs((since_by_label["one"] - (now - timedelta(days=3))).total_seconds()),
            15,
        )
        self.assertLess(
            abs((since_by_label["two"] - (now - timedelta(days=14))).total_seconds()),
            15,
        )
        self.assertTrue(all("in:inbox" in key for _, _, key in searched))

        mark_posts = [
            c.kwargs["json"] for c in post_calls
            if c.args[0].endswith("/cron/mark-replied")
        ]
        self.assertEqual(len(mark_posts), 3, mark_posts)
        by_email = {p.get("email"): p for p in mark_posts}
        self.assertEqual(
            by_email["principal@school.edu.in"]["message_id"],
            "<sent-1@example.test>",
        )
        self.assertEqual(
            by_email["teacher@school2.edu.in"]["message_id"],
            "<sent-2@example.test>",
        )
        self.assertNotIn("message_id", by_email["admin@school3.edu.in"])
        self.assertNotIn("weird@school4.edu.in", by_email)

        cursor_posts = [
            c.kwargs["json"] for c in post_calls
            if c.args[0].endswith("/cron/mailbox-sweeps")
        ]
        self.assertEqual(
            {p["mailbox"] for p in cursor_posts},
            {"one@example.test", "two@example.test"},
        )
        for payload in cursor_posts:
            self.assertEqual(payload["kind"], "reply")
            self.assertTrue(payload["last_swept_at"].endswith("Z"))
        self.assertIn("Marked replied in DB: 3", out)

    def test_scan_error_leaves_only_failed_mailbox_cursor_alone(self):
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
            return [{"messageId": "good-new", "folderId": "f",
                     "receivedTime": _ms(now - timedelta(hours=1))}]

        def fake_content(token, account_id, message_id, folder_id, base):
            return _mime("teacher@school.edu.in")

        rc, post_calls, out = self._run_main(
            accounts, fake_get, fake_post, fake_search, fake_content
        )
        self.assertEqual(rc, 0)
        cursor_posts = [
            c.kwargs["json"] for c in post_calls
            if c.args[0].endswith("/cron/mailbox-sweeps")
        ]
        self.assertEqual([p["mailbox"] for p in cursor_posts], ["good@example.test"])
        self.assertEqual(cursor_posts[0]["kind"], "reply")
        self.assertIn("cursor NOT advanced", out)

    def test_bad_message_content_does_not_abort_sweep_or_advance_cursor(self):
        now = datetime.now(timezone.utc)
        accounts = [
            self._account("flaky", "flaky@example.test"),
            self._account("ok", "ok@example.test"),
        ]

        def fake_get(url, **kwargs):
            return FakeResponse(payload=[])

        def fake_post(url, **kwargs):
            return FakeResponse(payload={"success": True})

        def fake_search(token, account_id, base, search_key, received_since=None):
            return [{"messageId": f"{token}-m1", "folderId": "f",
                     "receivedTime": _ms(now - timedelta(hours=1))}]

        def fake_content(token, account_id, message_id, folder_id, base):
            if token == "tok-flaky":
                raise RuntimeError("content endpoint blew up")
            return _mime("teacher@school.edu.in")

        rc, post_calls, out = self._run_main(
            accounts, fake_get, fake_post, fake_search, fake_content
        )
        self.assertEqual(rc, 0)
        cursor_posts = [
            c.kwargs["json"] for c in post_calls
            if c.args[0].endswith("/cron/mailbox-sweeps")
        ]
        self.assertEqual([p["mailbox"] for p in cursor_posts], ["ok@example.test"])
        mark_posts = [
            c.kwargs["json"] for c in post_calls
            if c.args[0].endswith("/cron/mark-replied")
        ]
        self.assertEqual(len(mark_posts), 1)
        self.assertEqual(mark_posts[0]["email"], "teacher@school.edu.in")

    def test_mark_replied_not_in_db_and_endpoint_resilience(self):
        now = datetime.now(timezone.utc)
        accounts = [self._account("one", "one@example.test")]

        def fake_get(url, **kwargs):
            return FakeResponse(payload=[])

        def fake_post(url, **kwargs):
            if url.endswith("/cron/mark-replied"):
                return FakeResponse(
                    status_code=404, payload={"error": "school not found"}
                )
            return FakeResponse(payload={"success": True})

        def fake_search(token, account_id, base, search_key, received_since=None):
            return [{"messageId": "m1", "folderId": "f",
                     "receivedTime": _ms(now - timedelta(hours=1))}]

        def fake_content(token, account_id, message_id, folder_id, base):
            return _mime(
                "unknown@school.edu.in",
                extra_headers="In-Reply-To: <not-stored@example.test>",
            )

        rc, post_calls, out = self._run_main(
            accounts, fake_get, fake_post, fake_search, fake_content
        )
        self.assertEqual(rc, 0)
        self.assertIn("not in DB: 1", out)
        # Scan was clean even though the school was absent: cursor still advances.
        cursor_posts = [
            c.kwargs["json"] for c in post_calls
            if c.args[0].endswith("/cron/mailbox-sweeps")
        ]
        self.assertEqual(len(cursor_posts), 1)

        # Direct helper behavior on other HTTP outcomes.
        env = {
            "RAILWAY_API_URL": "https://railway.example.test",
            "CRON_SECRET": "cron-secret",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            reply_detector._load_db_config()
            with mock.patch.object(
                reply_detector.requests, "post",
                return_value=FakeResponse(status_code=404, payload={"foo": "bar"}),
            ):
                self.assertEqual(
                    reply_detector._mark_replied(email="a@b.test"), "skipped"
                )
            with mock.patch.object(
                reply_detector.requests, "post",
                return_value=FakeResponse(status_code=500, text="boom"),
            ):
                self.assertEqual(
                    reply_detector._mark_replied(email="a@b.test"), "failed"
                )
            with mock.patch.object(
                reply_detector.requests, "post",
                side_effect=RuntimeError("network down"),
            ):
                self.assertEqual(
                    reply_detector._mark_replied(email="a@b.test"), "failed"
                )
            with mock.patch.dict(os.environ, {"CRON_SECRET": ""}):
                reply_detector._load_db_config()
                self.assertEqual(
                    reply_detector._mark_replied(email="a@b.test"), "skipped"
                )

    def test_all_auth_failures_exits_one(self):
        accounts = [
            self._account("a", "a@example.test"),
            self._account("b", "b@example.test"),
        ]
        with mock.patch.dict(
            os.environ,
            {"RAILWAY_API_URL": "https://railway.example.test",
             "CRON_SECRET": "cron-secret", "REPLY_LOOKBACK_DAYS": "14"},
            clear=True,
        ), mock.patch.object(reply_detector, "ACCOUNTS", accounts), \
                mock.patch.object(reply_detector.requests, "get",
                                  return_value=FakeResponse(payload=[])), \
                mock.patch.object(reply_detector.requests, "post",
                                  return_value=FakeResponse(payload={"success": True})), \
                mock.patch.object(reply_detector, "_refresh_access_token",
                                  return_value=None):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = reply_detector.main()
        self.assertEqual(rc, 1)
        self.assertIn("all 2 Zoho accounts failed to authenticate", out.getvalue())


if __name__ == "__main__":
    unittest.main()
