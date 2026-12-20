"""Unit tests for github_mailer.py's manual --send-test mode."""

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

CAPPED_DOMAIN = {
    "id": 9,
    "domain": "capped.example.test",
    "enabled": 1,
    "smtp_host": "smtp-capped.example.test",
    "smtp_port": 465,
    "smtp_username": "capped-user",
    "smtp_password": "capped-pass",
    "from_email": "capped@example.test",
    "from_name": "GanitVeer Capped",
    "daily_cap": 100,
    "today_sends": 100,
}

DISABLED_DOMAIN = {
    "id": 8,
    "domain": "disabled.example.test",
    "enabled": 0,
    "smtp_host": "smtp-disabled.example.test",
    "smtp_port": 465,
    "smtp_username": "disabled-user",
    "smtp_password": "disabled-pass",
    "from_email": "disabled@example.test",
    "from_name": "GanitVeer Disabled",
    "daily_cap": 100,
    "today_sends": 0,
}


class SendTestModeTests(unittest.TestCase):
    def _run_send_test(self, get_side_effect, env_extra=None):
        env = {
            "GV_ADMIN_URL": "https://admin.example.test",
            "GV_CRON_SECRET": "cron-secret-for-test",
            "RAILWAY_API_URL": "https://railway.example.test",
            "CRON_SECRET": "railway-cron-secret",
            "PARENT_BROCHURE_FORMAT": "jpg",
        }
        if env_extra:
            env.update(env_extra)
        fake_ally_response = _FakeResponse({
            "code": "GV/S2+TEST",
            "institutionName": github_mailer.TEST_SEND_DEFAULT_SCHOOL_NAME,
        })

        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(
                    github_mailer.random, "randrange", return_value=0
                ), \
                mock.patch.object(
                    github_mailer.requests, "get",
                    side_effect=get_side_effect,
                ) as mock_get, \
                mock.patch.object(
                    github_mailer.requests, "post",
                    return_value=fake_ally_response,
                ) as mock_post, \
                mock.patch.object(
                    github_mailer, "send_smtp",
                    return_value="<test-message@example.test>",
                ) as mock_send_smtp, \
                mock.patch.object(github_mailer, "_mark_sent") as mock_mark_sent, \
                mock.patch.object(github_mailer, "_mark_failed") as mock_mark_failed, \
                mock.patch.object(
                    sys, "argv",
                    ["github_mailer.py", "--send-test", "--to",
                     "founder@example.com"],
                ):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = github_mailer.main()

        return {
            "rc": rc,
            "output": output.getvalue(),
            "mock_get": mock_get,
            "mock_post": mock_post,
            "mock_send_smtp": mock_send_smtp,
            "mock_mark_sent": mock_mark_sent,
            "mock_mark_failed": mock_mark_failed,
        }

    def test_send_test_isolated_from_queue_and_uses_real_service_functions(self):
        def fake_get(url, **kwargs):
            if url.endswith("/cron/active-domain"):
                return _FakeResponse(ACTIVE_DOMAIN)
            if url.endswith("/cron/active-template"):
                return _FakeResponse({"detail": "no active template"}, 404)
            raise AssertionError(f"unexpected GET {url}")

        result = self._run_send_test(fake_get)
        self.assertEqual(result["rc"], 0)
        mock_get = result["mock_get"]
        mock_post = result["mock_post"]
        mock_send_smtp = result["mock_send_smtp"]

        # Domain lookup + read-only active-template probe (404 = use repo
        # default). Both are read-only GETs.
        self.assertEqual(mock_get.call_count, 2)
        get_call = mock_get.call_args_list[0]
        get_url = get_call.args[0]
        self.assertEqual(
            get_url,
            "https://railway.example.test/api/gv-mailer/cron/active-domain",
        )
        self.assertEqual(
            get_call.kwargs["headers"],
            {"X-Cron-Secret": "railway-cron-secret"},
        )
        self.assertEqual(
            get_call.kwargs["timeout"],
            github_mailer.HTTP_TIMEOUT,
        )
        template_call = mock_get.call_args_list[1]
        self.assertEqual(
            template_call.args[0],
            "https://railway.example.test/api/gv-mailer/cron/active-template",
        )
        self.assertEqual(template_call.kwargs["params"], {"key": "first_outreach"})

        # Never touches the school queue or send/fail bookkeeping.
        result["mock_mark_sent"].assert_not_called()
        result["mock_mark_failed"].assert_not_called()
        self.assertEqual(mock_post.call_count, 1)
        post_url = mock_post.call_args.args[0]
        self.assertEqual(
            post_url,
            "https://admin.example.test/api/admin/ally-referral-codes",
        )
        for forbidden in ("pending-schools", "mark-sent", "mark-failed"):
            self.assertNotIn(forbidden, get_url)
            self.assertNotIn(forbidden, post_url)
        for call in mock_post.call_args_list:
            self.assertNotIn("pending-schools", call.args[0])
            self.assertNotIn("mark-sent", call.args[0])
            self.assertNotIn("mark-failed", call.args[0])

        # Real Ally-code request shape, with unmistakable default test school.
        post_kwargs = mock_post.call_args.kwargs
        self.assertEqual(
            post_kwargs["headers"],
            {"X-Cron-Secret": "cron-secret-for-test"},
        )
        self.assertEqual(
            post_kwargs["json"],
            {
                "institutionName": "GanitVeer Internal Test — do not contact",
                "city": "Bengaluru",
                "sourceChannel": "cold_email",
            },
        )

        # Real send_smtp path with SMTP creds resolved from the domain record
        # via _smtp_config(), production-identical content, and both attachments.
        mock_send_smtp.assert_called_once()
        send_args = mock_send_smtp.call_args.args
        send_kwargs = mock_send_smtp.call_args.kwargs
        self.assertEqual(
            send_args[0],
            {
                "host": "smtp.example.test",
                "port": 465,
                "username": "smtp-user",
                "password": "smtp-pass",
            },
        )
        self.assertEqual(send_args[1], "hello@example.test")
        self.assertEqual(send_args[2], "GanitVeer Test")
        self.assertEqual(send_args[3], "founder@example.com")

        expected = github_mailer.render_first_outreach(
            school_name=github_mailer.TEST_SEND_DEFAULT_SCHOOL_NAME,
            register_url="https://www.ganitveer.com/register?ally=GV%2FS2%2BTEST",
            ally_code="GV/S2+TEST",
            unsubscribe_url="https://www.ganitveer.com/unsubscribe?email=founder%40example.com",
            variant_index=0,
        )
        self.assertEqual(send_args[4], expected["subject"])
        self.assertEqual(send_args[5], expected["text_body"])
        self.assertEqual(send_kwargs["html_body"], expected["html_body"])
        self.assertEqual(
            send_kwargs["list_unsubscribe_url"],
            "https://gap-finder-ganitveer-production.up.railway.app"
            "/api/gv-mailer/unsubscribe?email=founder%40example.com",
        )
        attachment_names = [p.name for p in send_kwargs["attachment_paths"]]
        self.assertEqual(
            attachment_names,
            ["GanitVeer_For_Parents.jpg", "GanitVeer_Sample_Skill_Report.pdf"],
        )

        # Clear, prefixed operator output.
        stdout = result["output"]
        self.assertIn(
            "[github-mailer] TEST SEND — recipient: founder@example.com",
            stdout,
        )
        self.assertIn("[github-mailer] TEST SEND — Ally code: GV/S2+TEST", stdout)
        self.assertIn(
            "[github-mailer] TEST SEND — register URL: "
            "https://www.ganitveer.com/register?ally=GV%2FS2%2BTEST",
            stdout,
        )

    def test_send_test_falls_back_to_first_enabled_domain_when_all_capped(self):
        def fake_get(url, **kwargs):
            if url.endswith("/cron/active-domain"):
                return _FakeResponse(None)
            if url.endswith("/cron/domains"):
                return _FakeResponse({
                    "count": 3,
                    "domains": [DISABLED_DOMAIN, CAPPED_DOMAIN],
                })
            if url.endswith("/cron/active-template"):
                return _FakeResponse({"detail": "no active template"}, 404)
            raise AssertionError(f"unexpected GET {url}")

        result = self._run_send_test(fake_get)
        self.assertEqual(result["rc"], 0)

        get_urls = [call.args[0] for call in result["mock_get"].call_args_list]
        self.assertEqual(
            get_urls,
            [
                "https://railway.example.test/api/gv-mailer/cron/active-domain",
                "https://railway.example.test/api/gv-mailer/cron/domains",
                "https://railway.example.test/api/gv-mailer/cron/active-template",
            ],
        )
        for url in get_urls:
            for forbidden in ("pending-schools", "mark-sent", "mark-failed"):
                self.assertNotIn(forbidden, url)

        # Picks the first enabled domain even though it is at its daily cap.
        result["mock_send_smtp"].assert_called_once()
        send_args = result["mock_send_smtp"].call_args.args
        self.assertEqual(
            send_args[0],
            {
                "host": "smtp-capped.example.test",
                "port": 465,
                "username": "capped-user",
                "password": "capped-pass",
            },
        )
        self.assertEqual(send_args[1], "capped@example.test")
        self.assertEqual(send_args[2], "GanitVeer Capped")
        self.assertEqual(send_args[3], "founder@example.com")
        result["mock_mark_sent"].assert_not_called()
        result["mock_mark_failed"].assert_not_called()

    def test_send_test_fails_cleanly_when_no_enabled_domain_exists(self):
        def fake_get(url, **kwargs):
            if url.endswith("/cron/active-domain"):
                return _FakeResponse(None)
            if url.endswith("/cron/domains"):
                return _FakeResponse({"count": 1, "domains": [DISABLED_DOMAIN]})
            raise AssertionError(f"unexpected GET {url}")

        result = self._run_send_test(fake_get)
        self.assertEqual(result["rc"], 1)
        result["mock_send_smtp"].assert_not_called()
        result["mock_post"].assert_not_called()
        result["mock_mark_sent"].assert_not_called()
        result["mock_mark_failed"].assert_not_called()


class MessageIdPersistenceTests(unittest.TestCase):
    def test_mark_sent_payload_includes_message_id_when_given(self):
        with mock.patch.object(
            github_mailer.requests, "post",
            return_value=_FakeResponse({"success": True}),
        ) as post:
            github_mailer._mark_sent(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                12, 7, "Hello", message_id="<abc-123@example.test>",
            )
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["school_id"], 12)
        self.assertEqual(payload["domain_id"], 7)
        self.assertEqual(payload["subject"], "Hello")
        self.assertEqual(payload["message_id"], "<abc-123@example.test>")

    def test_mark_sent_payload_omits_message_id_when_absent(self):
        with mock.patch.object(
            github_mailer.requests, "post",
            return_value=_FakeResponse({"success": True}),
        ) as post:
            github_mailer._mark_sent(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                12, 7, "Hello",
            )
        self.assertNotIn("message_id", post.call_args.kwargs["json"])

    def test_mark_sent_payload_includes_template_id_when_given(self):
        with mock.patch.object(
            github_mailer.requests, "post",
            return_value=_FakeResponse({"success": True}),
        ) as post:
            github_mailer._mark_sent(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                12, 7, "Hello", message_id="<abc@example.test>",
                template_id="s2_first_text_html",
            )
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["template_id"], "s2_first_text_html")

    def test_mark_sent_payload_omits_template_id_when_absent(self):
        with mock.patch.object(
            github_mailer.requests, "post",
            return_value=_FakeResponse({"success": True}),
        ) as post:
            github_mailer._mark_sent(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                12, 7, "Hello",
            )
        self.assertNotIn("template_id", post.call_args.kwargs["json"])

    def test_send_batch_captures_send_smtp_message_id_for_mark_sent(self):
        school = {
            "id": 5,
            "email": "school@example.test",
            "school_name": "Example School",
            "city": "Bengaluru",
        }
        template = {
            "subject": "GanitVeer for Example School",
            "text_body": "plain body",
            "html_body": "<p>html body</p>",
            "template_id": "s2_first_text_html",
        }
        with mock.patch.object(
            github_mailer, "_get_mailer_enabled", return_value=True
        ), mock.patch.object(
            github_mailer, "_issue_ally_code", return_value="GV/S2+TEST"
        ), mock.patch.object(
            github_mailer, "_resolve_attachment_paths", return_value=[]
        ), mock.patch.object(
            github_mailer, "render_first_outreach", return_value=template
        ), mock.patch.object(
            github_mailer, "send_smtp",
            return_value="<captured-id@example.test>",
        ) as send_smtp, mock.patch.object(
            github_mailer, "_mark_sent"
        ) as mark_sent:
            sent, failed, did_smtp = github_mailer._send_batch(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                [school], ACTIVE_DOMAIN, False,
            )
        self.assertEqual((sent, failed, did_smtp), (1, 0, True))
        send_smtp.assert_called_once()
        mark_sent.assert_called_once()
        self.assertEqual(mark_sent.call_args.args[:5], (
            "https://railway.example.test/api/gv-mailer",
            {"X-Cron-Secret": "secret"},
            5,
            7,
            template["subject"],
        ))
        self.assertEqual(
            mark_sent.call_args.kwargs["message_id"],
            "<captured-id@example.test>",
        )
        self.assertEqual(
            mark_sent.call_args.kwargs["template_id"],
            "s2_first_text_html",
        )


class FailedSendAttributionTests(unittest.TestCase):
    def test_mark_failed_payload_includes_domain_id_when_given(self):
        with mock.patch.object(
            github_mailer.requests, "post",
            return_value=_FakeResponse({"success": True}),
        ) as post:
            github_mailer._mark_failed(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                12, "SMTP timeout", domain_id=7,
            )
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["school_id"], 12)
        self.assertEqual(payload["error"], "SMTP timeout")
        self.assertEqual(payload["domain_id"], 7)

    def test_mark_failed_payload_omits_domain_id_when_absent(self):
        with mock.patch.object(
            github_mailer.requests, "post",
            return_value=_FakeResponse({"success": True}),
        ) as post:
            github_mailer._mark_failed(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                12, "SMTP timeout",
            )
        self.assertNotIn("domain_id", post.call_args.kwargs["json"])

    def test_send_batch_passes_domain_id_to_mark_failed(self):
        school = {
            "id": 5,
            "email": "school@example.test",
            "school_name": "Example School",
            "city": "Bengaluru",
        }
        template = {
            "subject": "GanitVeer for Example School",
            "text_body": "plain body",
            "html_body": "<p>html body</p>",
            "template_id": "s2_first_text_html",
        }
        with mock.patch.object(
            github_mailer, "_get_mailer_enabled", return_value=True
        ), mock.patch.object(
            github_mailer, "_issue_ally_code", return_value="GV/S2+TEST"
        ), mock.patch.object(
            github_mailer, "_resolve_attachment_paths", return_value=[]
        ), mock.patch.object(
            github_mailer, "render_first_outreach", return_value=template
        ), mock.patch.object(
            github_mailer, "send_smtp",
            side_effect=RuntimeError("SMTP timeout"),
        ), mock.patch.object(
            github_mailer, "_mark_failed"
        ) as mark_failed:
            sent, failed, did_smtp = github_mailer._send_batch(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                [school], ACTIVE_DOMAIN, False,
            )
        self.assertEqual((sent, failed, did_smtp), (0, 1, True))
        mark_failed.assert_called_once_with(
            "https://railway.example.test/api/gv-mailer",
            {"X-Cron-Secret": "secret"},
            5,
            "RuntimeError: SMTP timeout",
            domain_id=7,
        )


class ShardOverflowRequestTests(unittest.TestCase):
    def test_fetch_pending_sends_overflow_only_when_requested(self):
        with mock.patch.object(
            github_mailer.requests,
            "get",
            return_value=_FakeResponse([]),
        ) as get:
            github_mailer._fetch_pending(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                limit=10,
                shard=3,
                shard_count=9,
            )
        self.assertEqual(
            get.call_args.kwargs["params"],
            {"limit": 10, "shard": 3, "shard_count": 9},
        )

        with mock.patch.object(
            github_mailer.requests,
            "get",
            return_value=_FakeResponse([]),
        ) as get:
            github_mailer._fetch_pending(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                limit=10,
                shard=3,
                shard_count=9,
                overflow=True,
            )
        self.assertEqual(
            get.call_args.kwargs["params"],
            {
                "limit": 10,
                "shard": 3,
                "shard_count": 9,
                "overflow": "true",
            },
        )

    def test_single_domain_run_requests_overflow_with_shard(self):
        pending_school = {
            "id": 42,
            "email": "school@example.test",
            "school_name": "Example School",
            "city": "Bengaluru",
        }

        def fake_get(url, **kwargs):
            if url.endswith("/cron/domain-by-name"):
                return _FakeResponse(ACTIVE_DOMAIN)
            if url.endswith("/cron/pending-schools"):
                return _FakeResponse([pending_school])
            if url.endswith("/cron/active-template"):
                return _FakeResponse({"detail": "no active template"}, 404)
            raise AssertionError(f"unexpected GET {url}")

        env = {
            "MAILER_DOMAIN": "mail.example.test",
            "MAILER_SHARD": "3",
            "MAILER_SHARD_COUNT": "9",
            "MAX_PER_RUN": "100",
        }
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(
                    github_mailer.requests, "get", side_effect=fake_get
                ) as mock_get, \
                mock.patch.object(
                    github_mailer, "_send_batch", return_value=(1, 0, True)
                ) as mock_send_batch:
            rc = github_mailer._run_single_domain(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                "mail.example.test",
            )

        self.assertEqual(rc, 0)
        pending_calls = [
            c for c in mock_get.call_args_list
            if c.args[0].endswith("/cron/pending-schools")
        ]
        self.assertEqual(len(pending_calls), 1)
        self.assertEqual(
            pending_calls[0].kwargs["params"],
            {
                "limit": 97,
                "shard": 3,
                "shard_count": 9,
                "overflow": "true",
            },
        )
        mock_send_batch.assert_called_once()
        self.assertEqual(mock_send_batch.call_args.args[2], [pending_school])


class ListUnsubscribeHeaderTests(unittest.TestCase):
    def test_first_touch_send_carries_rfc8058_list_unsubscribe_headers(self):
        school = {
            "id": 5,
            "email": "school@example.test",
            "school_name": "Example School",
            "city": "Bengaluru",
        }
        template = {
            "subject": "GanitVeer for Example School",
            "text_body": "plain body",
            "html_body": "<p>html body</p>",
            "template_id": "s2_first_text_html",
        }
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
            github_mailer, "render_first_outreach", return_value=template
        ), mock.patch.object(
            github_mailer, "_mark_sent"
        ), mock.patch.object(
            github_mailer.smtplib, "SMTP_SSL", _FakeSMTP
        ):
            sent, failed, did_smtp = github_mailer._send_batch(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
                [school], ACTIVE_DOMAIN, False,
            )

        self.assertEqual((sent, failed, did_smtp), (1, 0, True))
        parsed = email.message_from_string(captured["sendmail"][2])
        expected_url = (
            "https://gap-finder-ganitveer-production.up.railway.app"
            "/api/gv-mailer/unsubscribe?email="
            "school%40example.test"
        )
        self.assertEqual(
            parsed["List-Unsubscribe"],
            f"<mailto:contact@ganitveer.com>, <{expected_url}>",
        )
        self.assertEqual(
            parsed["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click"
        )


class PauseKillSwitchTests(unittest.TestCase):
    def _school(self, sid, email):
        return {
            "id": sid,
            "email": email,
            "school_name": f"School {sid}",
            "city": "Bengaluru",
        }

    def test_get_mailer_enabled_parses_status_and_fails_closed(self):
        with mock.patch.object(
            github_mailer.requests, "get",
            return_value=_FakeResponse({"mailer_enabled": True}),
        ):
            self.assertTrue(github_mailer._get_mailer_enabled(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
            ))
        with mock.patch.object(
            github_mailer.requests, "get",
            return_value=_FakeResponse({"mailer_enabled": False}),
        ):
            self.assertFalse(github_mailer._get_mailer_enabled(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
            ))
        with mock.patch.object(
            github_mailer.requests, "get",
            return_value=_FakeResponse({"unexpected": True}),
        ):
            self.assertFalse(github_mailer._get_mailer_enabled(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
            ))
        with mock.patch.object(
            github_mailer.requests, "get",
            side_effect=RuntimeError("backend unreachable"),
        ):
            self.assertFalse(github_mailer._get_mailer_enabled(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "secret"},
            ))

    def test_send_batch_aborts_before_first_send_when_paused(self):
        schools = [self._school(1, "a@example.test"),
                   self._school(2, "b@example.test")]
        with mock.patch.object(
            github_mailer, "_get_mailer_enabled", return_value=False
        ), mock.patch.object(
            github_mailer, "_release_claims", return_value=2
        ) as release, mock.patch.object(
            github_mailer, "_resolve_attachment_paths", return_value=[]
        ), mock.patch.object(
            github_mailer, "send_smtp"
        ) as send_smtp, mock.patch.object(
            github_mailer, "_mark_sent"
        ) as mark_sent, mock.patch.object(
            github_mailer, "_mark_failed"
        ) as mark_failed:
            with self.assertRaises(github_mailer.MailerPaused) as ctx:
                github_mailer._send_batch(
                    "https://railway.example.test/api/gv-mailer",
                    {"X-Cron-Secret": "secret"},
                    schools, ACTIVE_DOMAIN, False,
                )
        exc = ctx.exception
        self.assertEqual((exc.sent, exc.failed, exc.released, exc.remaining),
                         (0, 0, 2, 2))
        send_smtp.assert_not_called()
        mark_sent.assert_not_called()
        mark_failed.assert_not_called()
        self.assertEqual(release.call_args.args[2], [1, 2])

    def test_send_batch_aborts_after_sleep_before_second_send(self):
        schools = [self._school(1, "a@example.test"),
                   self._school(2, "b@example.test")]
        template = {
            "subject": "Hello",
            "text_body": "plain",
            "html_body": "<p>html</p>",
            "template_id": "s2_first_text_html",
        }
        # Top of iter 1 (True), top of iter 2 (True), post-sleep (False).
        with mock.patch.object(
            github_mailer, "_get_mailer_enabled",
            side_effect=[True, True, False],
        ), mock.patch.object(
            github_mailer, "_release_claims", return_value=1
        ) as release, mock.patch.object(
            github_mailer, "_inter_send_delay", return_value=0.1
        ), mock.patch.object(
            github_mailer.time, "sleep"
        ) as sleep, mock.patch.object(
            github_mailer, "_issue_ally_code", return_value="GV/S2+TEST"
        ), mock.patch.object(
            github_mailer, "_resolve_attachment_paths", return_value=[]
        ), mock.patch.object(
            github_mailer, "render_first_outreach", return_value=template
        ), mock.patch.object(
            github_mailer, "send_smtp", return_value="<m1@example.test>"
        ) as send_smtp, mock.patch.object(
            github_mailer, "_mark_sent"
        ) as mark_sent:
            with self.assertRaises(github_mailer.MailerPaused) as ctx:
                github_mailer._send_batch(
                    "https://railway.example.test/api/gv-mailer",
                    {"X-Cron-Secret": "secret"},
                    schools, ACTIVE_DOMAIN, False,
                )
        exc = ctx.exception
        self.assertEqual((exc.sent, exc.failed, exc.released, exc.remaining),
                         (1, 0, 1, 1))
        self.assertEqual(send_smtp.call_count, 1)
        self.assertEqual(mark_sent.call_count, 1)
        sleep.assert_called_once()
        self.assertEqual(release.call_args.args[2], [2])

    def test_single_domain_run_returns_clean_zero_on_pause(self):
        def fake_get(url, **kwargs):
            if url.endswith("/cron/domain-by-name"):
                return _FakeResponse(ACTIVE_DOMAIN)
            if url.endswith("/cron/pending-schools"):
                return _FakeResponse([self._school(1, "a@example.test")])
            raise AssertionError(f"unexpected GET {url}")

        env = {"MAILER_DOMAIN": "mail.example.test", "MAX_PER_RUN": "100"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(
                    github_mailer.requests, "get", side_effect=fake_get
                ), mock.patch.object(
                    github_mailer, "_send_batch",
                    side_effect=github_mailer.MailerPaused(sent=0, failed=0,
                                                           released=1),
                ):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = github_mailer._run_single_domain(
                    "https://railway.example.test/api/gv-mailer",
                    {"X-Cron-Secret": "secret"},
                    "mail.example.test",
                )
        self.assertEqual(rc, 0)
        self.assertIn("paused", output.getvalue().lower())


if __name__ == "__main__":
    unittest.main()
