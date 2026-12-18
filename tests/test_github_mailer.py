"""Unit tests for github_mailer.py's manual --send-test mode."""

import contextlib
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
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class SendTestModeTests(unittest.TestCase):
    def test_send_test_isolated_from_queue_and_uses_real_service_functions(self):
        env = {
            "GV_ADMIN_URL": "https://admin.example.test",
            "GV_CRON_SECRET": "cron-secret-for-test",
            "SMTP_HOST": "smtp.example.test",
            "SMTP_USERNAME": "smtp-user",
            "SMTP_PASSWORD": "smtp-pass",
            "FROM_EMAIL": "hello@example.test",
            "FROM_NAME": "GanitVeer Test",
            "PARENT_BROCHURE_FORMAT": "jpg",
        }
        fake_ally_response = _FakeResponse({
            "code": "GV/S2+TEST",
            "institutionName": github_mailer.TEST_SEND_DEFAULT_SCHOOL_NAME,
        })

        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(github_mailer.requests, "get") as mock_get, \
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

        self.assertEqual(rc, 0)

        # Never touches the school queue or send/fail bookkeeping.
        mock_get.assert_not_called()
        mock_mark_sent.assert_not_called()
        mock_mark_failed.assert_not_called()
        self.assertEqual(mock_post.call_count, 1)
        post_url = mock_post.call_args.args[0]
        self.assertEqual(
            post_url,
            "https://admin.example.test/api/admin/ally-referral-codes",
        )
        for forbidden in ("pending-schools", "mark-sent", "mark-failed"):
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

        # Real send_smtp path with production-identical rendered content and
        # both production attachments.
        mock_send_smtp.assert_called_once()
        send_args = mock_send_smtp.call_args.args
        send_kwargs = mock_send_smtp.call_args.kwargs
        self.assertEqual(
            send_args[0],
            {
                "host": "smtp.example.test",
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
        )
        self.assertEqual(send_args[4], expected["subject"])
        self.assertEqual(send_args[5], expected["text_body"])
        self.assertEqual(send_kwargs["html_body"], expected["html_body"])
        attachment_names = [p.name for p in send_kwargs["attachment_paths"]]
        self.assertEqual(
            attachment_names,
            ["GanitVeer_For_Parents.jpg", "GanitVeer_Sample_Skill_Report.pdf"],
        )

        # Clear, prefixed operator output.
        stdout = output.getvalue()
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


if __name__ == "__main__":
    unittest.main()
