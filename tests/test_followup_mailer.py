"""Unit tests for followup_mailer.py (mocked SMTP/HTTP, no live sends)."""

import contextlib
import email
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import followup_mailer  # noqa: E402
import github_mailer  # noqa: E402


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


ACTIVE_DOMAIN = {
    "id": 7,
    "domain": "mail.example.test",
    "enabled": 1,
    "smtp_host": "smtp.example.test",
    "smtp_port": 465,
    "smtp_username": "smtp-user",
    "smtp_password": "smtp-pass",
    "from_email": "hello@example.test",
    "from_name": "GanitVeer Test",
    "daily_cap": 100,
    "today_sends": 3,
}

PENDING_SCHOOL = {
    "id": 42,
    "school_name": "Example School",
    "email": "principal@school.example.test",
    "state": "Tamil Nadu",
    "city": "Chennai",
    "message_id": "<original-msg@example.test>",
    "pushed_at": "2026-12-01 00:00:00",
}


class RenderAndHeaderTests(unittest.TestCase):
    def test_render_followup_uses_followup_templates_and_placeholders(self):
        rendered = followup_mailer.render_followup(
            school_name="St. Mary's School",
            register_url="https://www.ganitveer.com/register?ally=GV%2FS2%2BTEST",
            ally_code="GV/S2+TEST",
            unsubscribe_url=(
                "https://www.ganitveer.com/unsubscribe?email="
                "principal%40school.example.test"
            ),
        )
        self.assertEqual(
            rendered["subject"],
            (ROOT_DIR / "templates/season2/followup_subject.txt")
            .read_text(encoding="utf-8")
            .strip(),
        )
        self.assertTrue(rendered["subject"].startswith("Re:"))
        self.assertIn("St. Mary's School", rendered["text_body"])
        self.assertIn(
            "https://www.ganitveer.com/register?ally=GV%2FS2%2BTEST",
            rendered["text_body"],
        )
        self.assertIn("GV/S2+TEST", rendered["text_body"])
        self.assertIn(
            "https://www.ganitveer.com/unsubscribe?email="
            "principal%40school.example.test",
            rendered["text_body"],
        )
        self.assertNotIn("{school_name}", rendered["text_body"])
        self.assertIsNone(rendered["html_body"])
        self.assertEqual(rendered["template_id"], "s2_followup_text")

    def test_send_smtp_sets_threading_headers_and_fresh_message_id(self):
        captured = {}

        class _FakeSMTP:
            def __init__(self, host, port, timeout=None):
                captured["connect"] = (host, port, timeout)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def login(self, username, password):
                captured["login"] = (username, password)

            def sendmail(self, from_email, to_addrs, raw):
                captured["sendmail"] = (from_email, to_addrs, raw)

        with mock.patch.object(
            github_mailer.smtplib, "SMTP_SSL", _FakeSMTP
        ):
            message_id = github_mailer.send_smtp(
                {
                    "host": "smtp.example.test",
                    "username": "user",
                    "password": "pass",
                },
                "hello@example.test",
                "GanitVeer Team",
                "principal@school.example.test",
                "Re: GanitVeer Season 2",
                "follow-up body",
                html_body=None,
                attachment_paths=[],
                in_reply_to="<original-msg@example.test>",
                references="<original-msg@example.test>",
            )

        self.assertTrue(message_id.startswith("<"))
        self.assertTrue(message_id.endswith("@example.test>"))
        self.assertNotEqual(message_id, "<original-msg@example.test>")
        raw = captured["sendmail"][2]
        parsed = email.message_from_string(raw)
        self.assertEqual(parsed["Message-ID"], message_id)
        self.assertEqual(parsed["In-Reply-To"], "<original-msg@example.test>")
        self.assertEqual(parsed["References"], "<original-msg@example.test>")
        self.assertEqual(parsed["To"], "principal@school.example.test")
        self.assertEqual(parsed["Subject"], "Re: GanitVeer Season 2")
        self.assertEqual(
            parsed["List-Unsubscribe"],
            "<mailto:contact@ganitveer.com>, "
            "<https://gap-finder-ganitveer-production.up.railway.app"
            "/api/gv-mailer/unsubscribe?email="
            "principal%40school.example.test>",
        )
        self.assertEqual(
            parsed["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click"
        )
        first_part = parsed.get_payload()[0]
        body = first_part.get_payload(decode=True).decode("utf-8")
        self.assertEqual(body, "follow-up body")
        self.assertNotIn("multipart/alternative", raw)


class FollowupRunTests(unittest.TestCase):
    def _env(self, **extra):
        env = {
            "RAILWAY_API_URL": "https://railway.example.test",
            "CRON_SECRET": "railway-cron-secret",
            "GV_ADMIN_URL": "https://admin.example.test",
            "GV_CRON_SECRET": "admin-cron-secret",
            "PARENT_BROCHURE_FORMAT": "jpg",
            "MAX_PER_RUN": "1",
        }
        env.update(extra)
        return env

    def _run_main(self, pending, *, env_extra=None, send_side_effect=None,
                  active_domain=ACTIVE_DOMAIN, ally_code="GV/S2+TEST"):
        get_calls = []
        post_calls = []

        def fake_get(url, **kwargs):
            get_calls.append((url, kwargs))
            if url.endswith("/cron/status"):
                return _FakeResponse({"mailer_enabled": True})
            if url.endswith("/cron/active-domain"):
                return _FakeResponse(active_domain)
            if url.endswith("/cron/pending-followups"):
                return _FakeResponse(pending)
            raise AssertionError(f"unexpected GET {url}")

        def fake_post(url, **kwargs):
            post_calls.append((url, kwargs))
            if url.endswith("/api/admin/ally-referral-codes"):
                return _FakeResponse({"code": ally_code})
            if url.endswith("/cron/mark-followup-sent"):
                return _FakeResponse({"success": True})
            if url.endswith("/cron/mark-followup-failed"):
                return _FakeResponse({"success": True})
            raise AssertionError(f"unexpected POST {url}")

        with mock.patch.dict(os.environ, self._env(**(env_extra or {})), clear=True), \
                mock.patch.object(
                    followup_mailer.requests, "get", side_effect=fake_get
                ), \
                mock.patch.object(
                    followup_mailer.requests, "post", side_effect=fake_post
                ), \
                mock.patch.object(
                    github_mailer, "send_smtp",
                    side_effect=send_side_effect,
                ) as send_smtp, \
                mock.patch.object(followup_mailer.time, "sleep") as sleep, \
                mock.patch.object(
                    github_mailer, "_resolve_attachment_paths",
                    return_value=["parent.jpg", "report.pdf"],
                ):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = followup_mailer.main()

        return {
            "rc": rc,
            "output": output.getvalue(),
            "get_calls": get_calls,
            "post_calls": post_calls,
            "send_smtp": send_smtp,
            "sleep": sleep,
        }

    @staticmethod
    def _posts_for(result, suffix):
        return [kw["json"] for url, kw in result["post_calls"] if url.endswith(suffix)]

    def test_successful_followup_sends_threaded_and_marks_sent(self):
        result = self._run_main(
            [PENDING_SCHOOL],
            send_side_effect=lambda *a, **kw: "<followup-new@example.test>",
        )
        self.assertEqual(result["rc"], 0)

        # Domain-balanced fetch requested only the per-run remaining limit.
        pending_gets = [
            kw for url, kw in result["get_calls"]
            if url.endswith("/cron/pending-followups")
        ]
        self.assertEqual(len(pending_gets), 1)
        self.assertEqual(
            pending_gets[0]["params"], {"limit": 1}
        )
        self.assertEqual(
            result["get_calls"][0][0],
            "https://railway.example.test/api/gv-mailer/cron/active-domain",
        )

        result["send_smtp"].assert_called_once()
        args = result["send_smtp"].call_args.args
        kwargs = result["send_smtp"].call_args.kwargs
        self.assertEqual(args[0]["host"], "smtp.example.test")
        self.assertEqual(args[1], "hello@example.test")
        self.assertEqual(args[2], "GanitVeer Test")
        self.assertEqual(args[3], "principal@school.example.test")

        expected = followup_mailer.render_followup(
            school_name="Example School",
            register_url="https://www.ganitveer.com/register?ally=GV%2FS2%2BTEST",
            ally_code="GV/S2+TEST",
            unsubscribe_url=(
                "https://www.ganitveer.com/unsubscribe?email="
                "principal%40school.example.test"
            ),
        )
        self.assertEqual(args[4], expected["subject"])
        self.assertEqual(args[5], expected["text_body"])
        self.assertIsNone(kwargs["html_body"])
        self.assertEqual(kwargs["attachment_paths"], ["parent.jpg", "report.pdf"])
        self.assertEqual(kwargs["in_reply_to"], "<original-msg@example.test>")
        self.assertEqual(kwargs["references"], "<original-msg@example.test>")

        mark_sent = self._posts_for(result, "/cron/mark-followup-sent")
        self.assertEqual(
            mark_sent,
            [{
                "school_id": 42,
                "message_id": "<followup-new@example.test>",
                "domain_id": 7,
            }],
        )
        self.assertEqual(
            self._posts_for(result, "/cron/mark-followup-failed"), []
        )

    def test_one_failure_does_not_abort_batch_and_releases_claim(self):
        school2 = dict(PENDING_SCHOOL, id=43, email="two@school.example.test")
        calls = []

        def fake_send(*args, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("smtp boom")
            return "<followup-new-43@example.test>"

        result = self._run_main(
            [PENDING_SCHOOL, school2],
            env_extra={"MAX_PER_RUN": "2"},
            send_side_effect=fake_send,
        )
        self.assertEqual(result["rc"], 0)
        self.assertEqual(result["send_smtp"].call_count, 2)
        result["sleep"].assert_called_once()  # paced before second send

        failed_posts = self._posts_for(result, "/cron/mark-followup-failed")
        self.assertEqual(failed_posts, [{"school_id": 42}])
        sent_posts = self._posts_for(result, "/cron/mark-followup-sent")
        self.assertEqual(
            sent_posts,
            [{
                "school_id": 43,
                "message_id": "<followup-new-43@example.test>",
                "domain_id": 7,
            }],
        )
        self.assertIn("send FAILED", result["output"])
        self.assertIn("total sent=1 failed=1", result["output"])

    def test_missing_ally_code_releases_claim_and_continues(self):
        school2 = dict(
            PENDING_SCHOOL,
            id=44,
            school_name="Other School",
            email="two@school.example.test",
        )
        post_calls = []

        def fake_post(url, **kwargs):
            post_calls.append((url, kwargs.get("json")))
            if url.endswith("/api/admin/ally-referral-codes"):
                name = kwargs["json"]["institutionName"]
                if name == "Example School":
                    return _FakeResponse({"code": ""})
                return _FakeResponse({"code": "GV/S2+TEST"})
            if url.endswith("/cron/mark-followup-sent"):
                return _FakeResponse({"success": True})
            if url.endswith("/cron/mark-followup-failed"):
                return _FakeResponse({"success": True})
            raise AssertionError(f"unexpected POST {url}")

        def fake_get(url, **kwargs):
            if url.endswith("/cron/status"):
                return _FakeResponse({"mailer_enabled": True})
            if url.endswith("/cron/active-domain"):
                return _FakeResponse(ACTIVE_DOMAIN)
            if url.endswith("/cron/pending-followups"):
                return _FakeResponse([PENDING_SCHOOL, school2])
            raise AssertionError(f"unexpected GET {url}")

        with mock.patch.dict(
            os.environ, self._env(MAX_PER_RUN="2"), clear=True
        ), mock.patch.object(
            followup_mailer.requests, "get", side_effect=fake_get
        ), mock.patch.object(
            followup_mailer.requests, "post", side_effect=fake_post
        ), mock.patch.object(
            github_mailer, "send_smtp",
            return_value="<followup-44@example.test>",
        ) as send_smtp, mock.patch.object(
            followup_mailer.time, "sleep"
        ), mock.patch.object(
            github_mailer, "_resolve_attachment_paths",
            return_value=["parent.jpg", "report.pdf"],
        ):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = followup_mailer.main()

        self.assertEqual(rc, 0)
        send_smtp.assert_called_once()
        self.assertEqual(
            send_smtp.call_args.args[3], "two@school.example.test"
        )
        failed_posts = [
            payload for url, payload in post_calls
            if url.endswith("/cron/mark-followup-failed")
        ]
        self.assertEqual(failed_posts, [{"school_id": 42}])
        sent_posts = [
            payload for url, payload in post_calls
            if url.endswith("/cron/mark-followup-sent")
        ]
        self.assertEqual(
            sent_posts,
            [{
                "school_id": 44,
                "message_id": "<followup-44@example.test>",
                "domain_id": 7,
            }],
        )

    def test_followup_batch_carries_rfc8058_list_unsubscribe_headers(self):
        captured = {}

        class _FakeSMTP:
            def __init__(self, host, port, timeout=None):
                captured["connect"] = (host, port, timeout)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def login(self, username, password):
                captured["login"] = (username, password)

            def sendmail(self, from_email, to_addrs, raw):
                captured["sendmail"] = (from_email, to_addrs, raw)

        with mock.patch.object(
            github_mailer, "_get_mailer_enabled", return_value=True
        ), mock.patch.object(
            github_mailer, "_issue_ally_code", return_value="GV/S2+TEST"
        ), mock.patch.object(
            github_mailer, "_resolve_attachment_paths", return_value=[]
        ), mock.patch.object(
            followup_mailer, "_mark_followup_sent"
        ), mock.patch.object(
            github_mailer.smtplib, "SMTP_SSL", _FakeSMTP
        ):
            sent, failed, did_smtp = followup_mailer._send_followup_batch(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                [PENDING_SCHOOL], ACTIVE_DOMAIN, False,
            )

        self.assertEqual((sent, failed, did_smtp), (1, 0, True))
        parsed = email.message_from_string(captured["sendmail"][2])
        expected_url = (
            "https://gap-finder-ganitveer-production.up.railway.app"
            "/api/gv-mailer/unsubscribe?email="
            "principal%40school.example.test"
        )
        self.assertEqual(
            parsed["List-Unsubscribe"],
            f"<mailto:contact@ganitveer.com>, <{expected_url}>",
        )
        self.assertEqual(
            parsed["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click"
        )
        self.assertEqual(parsed["In-Reply-To"], "<original-msg@example.test>")
        self.assertEqual(parsed["References"], "<original-msg@example.test>")

    def test_all_domains_capped_fetches_no_followups(self):
        result = self._run_main([], active_domain=None)
        self.assertEqual(result["rc"], 0)
        pending_gets = [
            url for url, _ in result["get_calls"]
            if url.endswith("/cron/pending-followups")
        ]
        self.assertEqual(pending_gets, [])
        result["send_smtp"].assert_not_called()
        self.assertEqual(result["post_calls"], [])


class FollowupPauseKillSwitchTests(unittest.TestCase):
    def test_followup_batch_aborts_and_releases_claims_when_paused(self):
        school2 = dict(PENDING_SCHOOL, id=43,
                       email="two@school.example.test")
        with mock.patch.object(
            github_mailer, "_get_mailer_enabled", return_value=False
        ), mock.patch.object(
            followup_mailer, "_release_followup_claims", return_value=2
        ) as release, mock.patch.object(
            github_mailer, "_resolve_attachment_paths", return_value=[]
        ), mock.patch.object(
            github_mailer, "send_smtp"
        ) as send_smtp, mock.patch.object(
            followup_mailer, "_mark_followup_sent"
        ) as mark_sent, mock.patch.object(
            followup_mailer, "_mark_followup_failed"
        ) as mark_failed:
            with self.assertRaises(github_mailer.MailerPaused) as ctx:
                followup_mailer._send_followup_batch(
                    "https://railway.example.test/api/gv-mailer",
                    {"X-Cron-Secret": "secret"},
                    [PENDING_SCHOOL, school2], ACTIVE_DOMAIN, False,
                )
        exc = ctx.exception
        self.assertEqual((exc.sent, exc.failed, exc.released, exc.remaining),
                         (0, 0, 2, 2))
        send_smtp.assert_not_called()
        mark_sent.assert_not_called()
        mark_failed.assert_not_called()
        self.assertEqual(release.call_args.args[2], [42, 43])

    def test_followup_run_stops_cleanly_on_pause(self):
        def fake_get(url, **kwargs):
            if url.endswith("/cron/active-domain"):
                return _FakeResponse(ACTIVE_DOMAIN)
            if url.endswith("/cron/pending-followups"):
                return _FakeResponse([PENDING_SCHOOL])
            raise AssertionError(f"unexpected GET {url}")

        with mock.patch.dict(
            os.environ, {"MAX_PER_RUN": "1"}, clear=True
        ), mock.patch.object(
            followup_mailer.requests, "get", side_effect=fake_get
        ), mock.patch.object(
            followup_mailer, "_send_followup_batch",
            side_effect=github_mailer.MailerPaused(sent=0, failed=0, released=1),
        ):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = followup_mailer.run_followups(
                    "https://railway.example.test/api/gv-mailer",
                    {"X-Cron-Secret": "secret"},
                )
        self.assertEqual(rc, 0)
        self.assertIn("paused", output.getvalue().lower())


if __name__ == "__main__":
    unittest.main()
