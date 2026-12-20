"""Tests for the single-mailbox Zoho OAuth diagnostic.

No real Zoho credentials or network calls: requests and the Zoho helpers are
mocked. Run with `python -m unittest discover -s tests` or
`python -m pytest tests`.
"""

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

import bounce_parser  # noqa: E402
import zoho_auth_check  # noqa: E402
import zoho_mail  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


class ZohoAuthCheckTests(unittest.TestCase):
    def _run_main(self, args=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = zoho_auth_check.main(args)
        return rc, out.getvalue()

    def test_default_label_is_zone_and_only_that_account_is_checked(self):
        checked = []

        def fake_refresh(account):
            checked.append(account)
            return "tok-zone"

        with mock.patch.object(zoho_mail, "refresh_access_token", side_effect=fake_refresh) as refresh, \
                mock.patch.object(zoho_mail, "get_account_id",
                                  return_value=("acct-zone", "https://mail.zoho.in")) as get_acct, \
                mock.patch.dict(os.environ, {}, clear=True):
            rc, output = self._run_main([])

        self.assertEqual(rc, 0)
        self.assertEqual(len(checked), 1)
        self.assertEqual(checked[0]["label"], "zone")
        self.assertEqual(checked[0]["mailbox"], "ganitveer@ganitveerzone.in")
        refresh.assert_called_once_with(checked[0])
        get_acct.assert_called_once_with("tok-zone")
        self.assertIn("RESULT: PASS", output)
        self.assertIn("account_label=zone", output)
        self.assertIn("mailbox=ganitveer@ganitveerzone.in", output)
        self.assertIn("token_refresh=PASS", output)
        self.assertIn("account_id_lookup=PASS", output)

    def test_explicit_label_is_case_insensitive_and_uses_env_fallback(self):
        with mock.patch.object(zoho_mail, "refresh_access_token",
                               side_effect=lambda acct: f"tok-{acct['label']}"), \
                mock.patch.object(zoho_mail, "get_account_id",
                                  return_value=("acct-kits", "https://mail.zoho.in")):
            rc, output = self._run_main(["KITS"])

        self.assertEqual(rc, 0)
        self.assertIn("account_label=kits", output)
        self.assertIn("mailbox=ganitveer@getsomekits.com", output)

    def test_unknown_label_fails_without_calling_zoho(self):
        with mock.patch.object(zoho_mail, "refresh_access_token") as refresh, \
                mock.patch.object(zoho_mail, "get_account_id") as get_acct:
            rc, output = self._run_main(["does-not-exist"])

        self.assertEqual(rc, 1)
        refresh.assert_not_called()
        get_acct.assert_not_called()
        self.assertIn("RESULT: FAIL", output)
        self.assertIn("not in ACCOUNTS", output)

    def test_token_failure_prints_raw_zoho_error_body_and_skips_account_lookup(self):
        env = {
            "ZOHO_CLIENT_ID_ZONE": "cid",
            "ZOHO_CLIENT_SECRET_ZONE": "wrong-secret",
            "ZOHO_REFRESH_TOKEN_ZONE": "rt",
        }
        raw = '{"error":"invalid_client_secret"}'
        with mock.patch.object(zoho_mail.requests, "post",
                               return_value=FakeResponse(400, {"error": "invalid_client_secret"}, raw)), \
                mock.patch.object(zoho_mail, "get_account_id") as get_acct, \
                mock.patch.dict(os.environ, env, clear=True):
            rc, output = self._run_main(["zone"])

        self.assertEqual(rc, 1)
        get_acct.assert_not_called()
        self.assertIn("Token refresh: FAIL", output)
        self.assertIn("raw Zoho error body: " + raw, output)
        self.assertIn("Account ID lookup: SKIPPED", output)
        self.assertIn("RESULT: FAIL", output)
        self.assertIn("token_refresh=FAIL", output)
        self.assertIn("account_id_lookup=FAIL", output)

    def test_http_200_without_access_token_also_reports_raw_body(self):
        env = {
            "ZOHO_CLIENT_ID_ZONE": "cid",
            "ZOHO_CLIENT_SECRET_ZONE": "wrong-secret",
            "ZOHO_REFRESH_TOKEN_ZONE": "rt",
        }
        raw = '{"error":"invalid_client_secret","more":"detail"}'
        with mock.patch.object(zoho_mail.requests, "post",
                               return_value=FakeResponse(200, {"error": "invalid_client_secret"}, raw)), \
                mock.patch.object(zoho_mail, "get_account_id") as get_acct, \
                mock.patch.dict(os.environ, env, clear=True):
            rc, output = self._run_main(["zone"])

        self.assertEqual(rc, 1)
        get_acct.assert_not_called()
        self.assertIn("raw Zoho error body: " + raw, output)

    def test_missing_env_vars_fail_cleanly(self):
        with mock.patch.object(zoho_mail.requests, "post") as post, \
                mock.patch.object(zoho_mail, "get_account_id") as get_acct, \
                mock.patch.dict(os.environ, {}, clear=True):
            rc, output = self._run_main(["zone"])

        self.assertEqual(rc, 1)
        post.assert_not_called()
        get_acct.assert_not_called()
        self.assertIn("Token refresh: FAIL", output)
        self.assertIn("missing env var", output)
        self.assertIn("RESULT: FAIL", output)

    def test_account_id_failure_marks_run_failed_and_reports_raw_body(self):
        raw = '{"error":"invalid_token"}'
        errors = [{"url": "https://mail.zoho.in/api/accounts", "http_status": 401, "raw_body": raw}]
        with mock.patch.object(zoho_mail, "refresh_access_token", return_value="tok"), \
                mock.patch.object(zoho_mail, "get_account_id", return_value=(None, None)), \
                mock.patch.object(zoho_mail, "LAST_ACCOUNT_ERRORS", errors):
            rc, output = self._run_main(["zone"])

        self.assertEqual(rc, 1)
        self.assertIn("Token refresh: PASS", output)
        self.assertIn("Account ID lookup: FAIL", output)
        self.assertIn("raw Zoho error body", output)
        self.assertIn(raw, output)
        self.assertIn("RESULT: FAIL", output)
        self.assertIn("token_refresh=PASS", output)
        self.assertIn("account_id_lookup=FAIL", output)

    def test_accounts_list_is_shared_from_bounce_parser(self):
        self.assertIs(zoho_auth_check.ACCOUNTS, bounce_parser.ACCOUNTS)
        self.assertEqual(
            [a["label"] for a in zoho_auth_check.ACCOUNTS],
            ["outreach", "reach", "kits", "champs", "connect", "info", "learn", "notify", "zone"],
        )


if __name__ == "__main__":
    unittest.main()
