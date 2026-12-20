"""Tests for #29 template overrides + #30 DNS/SMTP deliverability diagnostics
in ganitveer-mailer (all network/SMTP mocked)."""

import contextlib
import io
import os
import smtplib
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import domain_health_check as dhc  # noqa: E402
import followup_mailer  # noqa: E402
import github_mailer  # noqa: E402


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")
        return None

    def json(self):
        return self._payload


class _NXDomain(Exception):
    pass


class _FakeResolver:
    """Map (name, rdtype) -> list of rdatas or an exception instance to raise."""

    def __init__(self, mapping):
        self.mapping = mapping
        self.queries = []

    def resolve(self, name, rdtype):
        self.queries.append((name, rdtype))
        key = (name, rdtype)
        if key not in self.mapping:
            raise _NXDomain(f"{name} {rdtype}")
        value = self.mapping[key]
        if isinstance(value, Exception):
            raise value
        return value


class _FakeRdata:
    """Mimics a dnspython TXT rdata with split .strings chunks."""

    def __init__(self, *chunks):
        self.strings = tuple(c.encode() if isinstance(c, str) else c for c in chunks)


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
    "board": "CBSE",
    "principal_name": "Dr. A & B",
    "message_id": "<original-msg@example.test>",
    "pushed_at": "2026-12-01 00:00:00",
}

REQUIRED = (
    "{school_name} {register_url} {ally_code} {unsubscribe_url}"
)
TEMPLATE_TEXT = (
    "Hello {principal_name}, {school_name} in {city}, {state}, {board}. "
    + REQUIRED
)
TEMPLATE_HTML = (
    "<p>Hello {principal_name}, {school_name} in {city}, {state}, {board}.</p>"
    "<p>{register_url} {ally_code} {unsubscribe_url}</p>"
)


# ---------------------------------------------------------------------------
# DNS checks
# ---------------------------------------------------------------------------

class DnsChecksTests(unittest.TestCase):
    def test_spf_pass_single_record(self):
        resolver = _FakeResolver({
            ("mail.example.test", "TXT"): [
                _FakeRdata("v=spf1 ", "include:zoho.in ~all"),
                "unrelated-verification=abc",
            ],
        })
        out = dhc.check_spf("mail.example.test", resolver)
        self.assertEqual(out["status"], "pass")
        # Split TXT chunks are joined.
        self.assertEqual(out["record"], "v=spf1 include:zoho.in ~all")
        self.assertIsNone(out["detail"])

    def test_spf_missing_multiple_and_error(self):
        missing = dhc.check_spf(
            "mail.example.test",
            _FakeResolver({("mail.example.test", "TXT"): ["google-site-verification=x"]}),
        )
        self.assertEqual(missing["status"], "missing")

        multi = dhc.check_spf(
            "mail.example.test",
            _FakeResolver({
                ("mail.example.test", "TXT"): [
                    "v=spf1 include:zoho.in ~all",
                    "v=spf1 include:_spf.google.com ~all",
                ],
            }),
        )
        self.assertEqual(multi["status"], "warn")
        self.assertIn("2 SPF", multi["detail"])

        err = dhc.check_spf(
            "mail.example.test",
            _FakeResolver({("mail.example.test", "TXT"): TimeoutError("dns timeout")}),
        )
        self.assertEqual(err["status"], "error")
        self.assertIn("TimeoutError", err["detail"])

    def test_dkim_pass_txt_and_cname_and_missing(self):
        resolver = _FakeResolver({
            ("zoho._domainkey.mail.example.test", "TXT"): [
                _FakeRdata("v=DKIM1; k=rsa; p=ABC123"),
            ],
        })
        out = dhc.check_dkim("mail.example.test", resolver)
        self.assertEqual(out["status"], "pass")
        self.assertEqual(out["selector"], "zoho")
        self.assertIn("p=ABC123", out["record"])

        cname_resolver = _FakeResolver({
            ("selector1._domainkey.mail.example.test", "CNAME"): [
                "selector1._domainkey.provider.example.",
            ],
        })
        out2 = dhc.check_dkim(
            "mail.example.test", cname_resolver, selectors=("selector1",)
        )
        self.assertEqual(out2["status"], "pass")
        self.assertEqual(out2["selector"], "selector1")
        self.assertIn("provider.example", out2["record"])
        self.assertIn("CNAME", out2["detail"])

        out3 = dhc.check_dkim(
            "mail.example.test", _FakeResolver({}), selectors=("zoho", "default")
        )
        self.assertEqual(out3["status"], "missing")
        self.assertIn("zoho, default", out3["detail"])

    def test_dkim_error_when_all_lookups_fail(self):
        err = TimeoutError("resolver down")
        resolver = _FakeResolver({
            ("zoho._domainkey.mail.example.test", "TXT"): err,
            ("zmail._domainkey.mail.example.test", "TXT"): err,
        })
        out = dhc.check_dkim(
            "mail.example.test", resolver, selectors=("zoho", "zmail")
        )
        self.assertEqual(out["status"], "error")
        self.assertIn("TimeoutError", out["detail"])

    def test_dmarc_pass_warn_missing_multiple_error(self):
        def run(record=None, exc=None):
            rec = _FakeResolver({
                ("_dmarc.mail.example.test", "TXT"): exc or (
                    [record] if record is not None else []
                )
            })
            return dhc.check_dmarc("mail.example.test", rec)

        passed = run("v=DMARC1; p=quarantine; rua=mailto:a@example.test")
        self.assertEqual(passed["status"], "pass")
        self.assertIn("p=quarantine", passed["record"])

        none_policy = run("v=DMARC1; p=none; rua=mailto:a@example.test")
        self.assertEqual(none_policy["status"], "warn")
        self.assertIn("p=none", none_policy["detail"])

        no_policy = run("v=DMARC1; rua=mailto:a@example.test")
        self.assertEqual(no_policy["status"], "warn")

        missing = run()
        self.assertEqual(missing["status"], "missing")

        multiple = dhc.check_dmarc(
            "mail.example.test",
            _FakeResolver({
                ("_dmarc.mail.example.test", "TXT"): [
                    "v=DMARC1; p=reject", "v=DMARC1; p=none",
                ],
            }),
        )
        self.assertEqual(multiple["status"], "warn")
        self.assertIn("2 DMARC", multiple["detail"])

        error = run(exc=RuntimeError("SERVFAIL"))
        self.assertEqual(error["status"], "error")
        self.assertIn("SERVFAIL", error["detail"])

    def test_check_domain_dns_returns_flat_fields_for_all_three(self):
        resolver = _FakeResolver({
            ("mail.example.test", "TXT"): [
                "v=spf1 include:zoho.in ~all",
            ],
            ("zoho._domainkey.mail.example.test", "TXT"): [
                "v=DKIM1; k=rsa; p=KEY",
            ],
            ("_dmarc.mail.example.test", "TXT"): [
                "v=DMARC1; p=reject",
            ],
        })
        out = dhc.check_domain_dns("mail.example.test", resolver=resolver)
        self.assertEqual(out["spf_status"], "pass")
        self.assertEqual(out["dkim_status"], "pass")
        self.assertEqual(out["dkim_selector"], "zoho")
        self.assertEqual(out["dmarc_status"], "pass")
        for field in ("spf_record", "dkim_record", "dmarc_record"):
            self.assertIn(field, out)

    def test_build_domain_result_and_post_results(self):
        resolver = _FakeResolver({
            ("mail.example.test", "TXT"): ["v=spf1 ~all"],
            ("zoho._domainkey.mail.example.test", "TXT"): ["v=DKIM1; p=K"],
            ("_dmarc.mail.example.test", "TXT"): ["v=DMARC1; p=none"],
        })
        domain = {
            "domain": "mail.example.test",
            "from_email": "hello@example.test",
        }
        with mock.patch.object(
            dhc, "send_test_email", return_value=(True, None, 87)
        ):
            result = dhc.build_domain_result(
                domain, "test@example.org", "2026-12-19 04:17 UTC",
                resolver=resolver,
            )
        self.assertEqual(result["domain"], "mail.example.test")
        self.assertEqual(result["smtp_status"], "passed")
        self.assertEqual(result["status"], "PASSED")
        self.assertEqual(result["smtp_latency_ms"], 87)
        self.assertEqual(result["error"], None)
        self.assertEqual(result["spf_status"], "pass")
        self.assertEqual(result["dkim_status"], "pass")
        self.assertEqual(result["dmarc_status"], "warn")
        self.assertTrue(result["checked_at"])

        posted = _FakeResponse({"success": True, "recorded": 1})
        with mock.patch.object(
            dhc.requests, "post", return_value=posted
        ) as post:
            ok, recorded, err = dhc.post_results(
                "https://railway.example.test",
                {"X-Cron-Secret": "s"},
                [result],
            )
        self.assertEqual((ok, recorded, err), (True, 1, None))
        call = post.call_args
        self.assertEqual(
            call.args[0],
            "https://railway.example.test/api/gv-mailer/cron/domain-health-results",
        )
        self.assertEqual(call.kwargs["headers"], {"X-Cron-Secret": "s"})
        self.assertEqual(call.kwargs["json"]["results"][0]["domain"],
                         "mail.example.test")

        with mock.patch.object(
            dhc.requests, "post", side_effect=RuntimeError("network down")
        ):
            ok2, recorded2, err2 = dhc.post_results(
                "https://railway.example.test", {}, [result]
            )
        self.assertFalse(ok2)
        self.assertEqual(recorded2, 0)
        self.assertIn("network down", err2)

        # Empty results never hits the network.
        with mock.patch.object(dhc.requests, "post") as post2:
            self.assertEqual(
                dhc.post_results("https://x", {}, []), (True, 0, None)
            )
        post2.assert_not_called()


# ---------------------------------------------------------------------------
# Template rendering overrides / optional placeholders
# ---------------------------------------------------------------------------

class TemplateOverrideTests(unittest.TestCase):
    def test_render_first_outreach_override_escapes_optional_values(self):
        template = {
            "subject": "For {school_name} in {city}",
            "text_body": TEMPLATE_TEXT,
            "html_body": TEMPLATE_HTML,
            "template_id": "db:first_outreach:v3",
        }
        values = {
            "school_name": "St. Mary's & Sons",
            "register_url": "https://www.ganitveer.com/register?ally=GV/S2+TEST",
            "ally_code": "GV/S2+TEST",
            "unsubscribe_url": "https://www.ganitveer.com/unsubscribe?email=a%40b.test",
        }
        extra = {
            "principal_name": "Dr. A & B <Principal>",
            "city": "Pune",
            "state": "",
            "board": "CBSE",
        }
        out = github_mailer.render_first_outreach(
            **values, template=template, extra_values=extra
        )
        self.assertEqual(out["template_id"], "db:first_outreach:v3")
        self.assertEqual(out["subject"], "For St. Mary's & Sons in Pune")
        self.assertIn("Hello Dr. A & B <Principal>, St. Mary's & Sons", out["text_body"])
        self.assertIn("CBSE", out["text_body"])
        # Optional blank values render as empty string, no unresolved braces.
        self.assertIn("Pune, , CBSE", out["text_body"])
        self.assertNotIn("{", out["text_body"])
        self.assertIn("Dr. A &amp; B &lt;Principal&gt;", out["html_body"])
        self.assertIn("St. Mary&#x27;s &amp; Sons", out["html_body"])
        self.assertNotIn("Dr. A & B <Principal>", out["html_body"])
        self.assertNotIn("{", out["html_body"])

    def test_render_without_override_uses_repo_default_and_ignores_blank_optionals(self):
        out = github_mailer.render_first_outreach(
            school_name="Example School",
            register_url="https://example.test/r",
            ally_code="GV/S2+TEST",
            unsubscribe_url="https://example.test/u",
            extra_values={"principal_name": "Dr. X", "city": "Pune"},
            variant_index=0,
        )
        self.assertEqual(
            out["template_id"],
            f"{github_mailer.SEASON2_FIRST_TEMPLATE_ID}:v1",
        )
        self.assertIn("Example School", out["text_body"])
        self.assertNotIn("{", out["text_body"])

    def test_unknown_token_still_fails(self):
        bad = {
            "subject": "S",
            "text_body": REQUIRED + " {bogus}",
            "html_body": TEMPLATE_HTML,
            "template_id": "db:x",
        }
        with self.assertRaises(github_mailer.TemplateError):
            github_mailer.render_first_outreach(
                school_name="S", register_url="r", ally_code="a",
                unsubscribe_url="u", template=bad,
            )

    def test_render_followup_override_with_optional_tokens(self):
        template = {
            "subject": "Re: {principal_name} at {school_name}",
            "text_body": "Hi {principal_name}, {city}. " + REQUIRED,
            "html_body": None,
            "template_id": "db:followup:v2",
        }
        out = followup_mailer.render_followup(
            school_name="Example School",
            register_url="https://example.test/r",
            ally_code="GV/S2+TEST",
            unsubscribe_url="https://example.test/u",
            template=template,
            extra_values={"principal_name": "Dr. Rao", "city": "Chennai"},
        )
        self.assertEqual(out["subject"], "Re: Dr. Rao at Example School")
        self.assertIn("Hi Dr. Rao, Chennai.", out["text_body"])
        self.assertIsNone(out["html_body"])
        self.assertEqual(out["template_id"], "db:followup:v2")

    def test_school_extra_values_blank_for_missing_fields(self):
        self.assertEqual(
            github_mailer._school_extra_values({"city": "Pune"}),
            {"city": "Pune", "state": "", "board": "", "principal_name": ""},
        )


class FirstOutreachVariationTests(unittest.TestCase):
    VALUES = {
        "school_name": "St. Mary's & Sons",
        "register_url": "https://www.ganitveer.com/register?ally=GV/S2+TEST",
        "ally_code": "GV/S2+TEST",
        "unsubscribe_url": "https://www.ganitveer.com/unsubscribe?email=a%40b.test",
    }

    def test_ten_distinct_paired_variants_share_core_body(self):
        variations = github_mailer.load_first_outreach_variations()
        self.assertEqual(len(variations["subjects"]), 10)
        self.assertEqual(len(variations["openings"]), 10)
        self.assertEqual(len(variations["closings"]), 10)
        for key in ("subjects", "openings", "closings"):
            self.assertEqual(len(set(variations[key])), 10, key)

        for idx in range(10):
            out = github_mailer.render_first_outreach(
                **self.VALUES, variant_index=idx
            )
            subject = variations["subjects"][idx]
            opening = variations["openings"][idx].replace(
                "{school_name}", self.VALUES["school_name"]
            )
            closing = variations["closings"][idx]
            self.assertEqual(out["subject"], subject)
            self.assertEqual(
                out["template_id"],
                f"{github_mailer.SEASON2_FIRST_TEMPLATE_ID}:v{idx + 1}",
            )
            self.assertIn(opening, out["text_body"])
            self.assertIn(closing, out["text_body"])
            self.assertIn(closing, out["html_body"])
            for marker in (
                "Coordinator payouts under your institution code",
                "₹50 before any applicable tax deduction",
                "Silver   |   100+ verified registrations   |   ₹5,000",
                "₹1,00,000 in cash prizes for children",
                "Sunday, 11 April 2027",
                "Ally institution code",
            ):
                self.assertIn(marker, out["text_body"])

    def test_random_selection_keeps_subject_opening_closing_paired(self):
        variations = github_mailer.load_first_outreach_variations()
        with mock.patch.object(
            github_mailer.random, "randrange", return_value=4
        ) as randrange:
            out = github_mailer.render_first_outreach(**self.VALUES)
        randrange.assert_called_once_with(10)
        self.assertEqual(out["subject"], variations["subjects"][4])
        opening = variations["openings"][4].replace(
            "{school_name}", self.VALUES["school_name"]
        )
        self.assertIn(opening, out["text_body"])
        self.assertIn(variations["closings"][4], out["text_body"])
        self.assertEqual(out["template_id"], "s2_first_text_html:v5")

    def test_active_template_override_replaces_all_rotation(self):
        override = {
            "subject": "Single override for {school_name}",
            "text_body": TEMPLATE_TEXT,
            "html_body": TEMPLATE_HTML,
            "template_id": "db:first_outreach:v9",
        }
        out = github_mailer.render_first_outreach(
            **self.VALUES, template=override, variant_index=5
        )
        self.assertEqual(out["subject"], "Single override for St. Mary's & Sons")
        self.assertEqual(out["template_id"], "db:first_outreach:v9")
        self.assertNotIn("Coordinator payouts", out["text_body"])
        self.assertNotIn("₹1,00,000", out["text_body"])

    def test_invalid_variant_index_raises_template_error(self):
        for bad in (-1, 10, "1", True, 1.5):
            with self.assertRaises(github_mailer.TemplateError):
                github_mailer.render_first_outreach(
                    **self.VALUES, variant_index=bad
                )

    def test_all_ten_variations_obey_copy_rules(self):
        for idx in range(10):
            out = github_mailer.render_first_outreach(
                **self.VALUES, variant_index=idx
            )
            combined = "\n".join((
                out["subject"], out["text_body"], out["html_body"]
            ))
            self.assertNotIn("mitra", combined.lower(), f"variant {idx + 1}")
            self.assertNotIn("instant", combined.lower(), f"variant {idx + 1}")
            self.assertNotIn("\u2014", combined, f"variant {idx + 1}")
            self.assertNotIn("&mdash;", combined.lower(), f"variant {idx + 1}")
            self.assertNotIn("GV-Code", combined, f"variant {idx + 1}")
            self.assertNotIn(
                "one question every Sunday", combined, f"variant {idx + 1}"
            )
            for body in (out["text_body"], out["html_body"]):
                self.assertIn(
                    github_mailer.COORDINATOR_SECTION_MARKER, body,
                    f"variant {idx + 1}",
                )
                self.assertIn("₹50", body, f"variant {idx + 1}")

    def test_validate_checks_all_variations_and_passes(self):
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(github_mailer.validate_templates(), 0)

    def test_validate_rejects_mitra_instant_em_dash_and_missing_coordinator(self):
        variations = github_mailer.load_first_outreach_variations()
        for label, mutate in (
            ("mitra", lambda v: v["subjects"].__setitem__(0, "Mitra for schools")),
            ("instant", lambda v: v["openings"].__setitem__(
                0, "Instant Assessment for {school_name}.")),
            ("emdash", lambda v: v["closings"].__setitem__(
                9, variations["closings"][9] + " \u2014 thank you")),
        ):
            bad = {
                key: list(values) for key, values in variations.items()
            }
            mutate(bad)
            with mock.patch.object(
                github_mailer, "load_first_outreach_variations",
                return_value=bad,
            ):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    rc = github_mailer.validate_templates()
            self.assertEqual(rc, 1, label)
            self.assertIn("VALIDATION ERROR", stderr.getvalue(), label)
            self.assertIn("forbidden pattern", stderr.getvalue(), label)

        # A missing Coordinator section is caught too.
        real_read = github_mailer._read_template

        def no_coordinator(name):
            if name in ("first_outreach.txt", "first_outreach.html"):
                return real_read(name).replace(
                    github_mailer.COORDINATOR_SECTION_MARKER, "School note"
                )
            return real_read(name)

        with mock.patch.object(
            github_mailer, "_read_template", side_effect=no_coordinator
        ):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = github_mailer.validate_templates()
        self.assertEqual(rc, 1)
        self.assertIn("missing the Coordinator payouts section", stderr.getvalue())


class FetchActiveTemplateTests(unittest.TestCase):
    BASE = "https://railway.example.test/api/gv-mailer"
    HEADERS = {"X-Cron-Secret": "s"}

    def test_fetch_returns_override_and_template_id(self):
        payload = {
            "template_key": "first_outreach",
            "version": 4,
            "subject": "S",
            "text_body": "T",
            "html_body": "<p>H</p>",
            "template_id": "db:first_outreach:v4",
        }
        with mock.patch.object(
            github_mailer.requests, "get", return_value=_FakeResponse(payload)
        ) as get:
            out = github_mailer._fetch_active_template(
                self.BASE, self.HEADERS, "first_outreach"
            )
        self.assertEqual(out["template_id"], "db:first_outreach:v4")
        self.assertEqual(out["html_body"], "<p>H</p>")
        self.assertEqual(get.call_args.args[0], f"{self.BASE}/cron/active-template")
        self.assertEqual(get.call_args.kwargs["params"], {"key": "first_outreach"})

    def test_fetch_404_means_no_override(self):
        with mock.patch.object(
            github_mailer.requests, "get",
            return_value=_FakeResponse({"detail": "none"}, 404),
        ):
            self.assertIsNone(github_mailer._fetch_active_template(
                self.BASE, self.HEADERS, "first_outreach"
            ))

    def test_fetch_error_or_malformed_fails_open_to_repo_template(self):
        with mock.patch.object(
            github_mailer.requests, "get",
            side_effect=RuntimeError("network down"),
        ):
            self.assertIsNone(github_mailer._fetch_active_template(
                self.BASE, self.HEADERS, "first_outreach"
            ))
        for bad in (
            "not-a-dict",
            {"subject": "", "text_body": "T", "html_body": "H"},
            {"subject": "S", "text_body": "T", "html_body": None},
            {"subject": "S", "text_body": "T"},  # no html for first_outreach
        ):
            with mock.patch.object(
                github_mailer.requests, "get", return_value=_FakeResponse(bad)
            ):
                self.assertIsNone(github_mailer._fetch_active_template(
                    self.BASE, self.HEADERS, "first_outreach"
                ))
        # followup doesn't require html_body.
        with mock.patch.object(
            github_mailer.requests, "get",
            return_value=_FakeResponse({
                "subject": "Re: S", "text_body": "T", "html_body": None,
                "version": 2, "template_key": "followup",
            }),
        ):
            out = github_mailer._fetch_active_template(
                self.BASE, self.HEADERS, "followup"
            )
        self.assertEqual(out["template_id"], "db:followup:v2")
        self.assertIsNone(out["html_body"])

    def test_unknown_key_never_hits_network(self):
        with mock.patch.object(github_mailer.requests, "get") as get:
            self.assertIsNone(github_mailer._fetch_active_template(
                self.BASE, self.HEADERS, "bogus"
            ))
        get.assert_not_called()


# ---------------------------------------------------------------------------
# SMTP code extraction + mark-failed/batch integration
# ---------------------------------------------------------------------------

class SmtpCodeTests(unittest.TestCase):
    def test_extract_smtp_code_from_smtplib_exceptions(self):
        refused = smtplib.SMTPRecipientsRefused({
            "a@example.test": (550, b"5.1.1 user unknown"),
        })
        self.assertEqual(github_mailer.extract_smtp_code(refused), 550)

        data_err = smtplib.SMTPDataError(554, b"5.7.1 rejected")
        self.assertEqual(github_mailer.extract_smtp_code(data_err), 554)

        auth_err = smtplib.SMTPAuthenticationError(535, b"auth failed")
        self.assertEqual(github_mailer.extract_smtp_code(auth_err), 535)

        # Wrapped exceptions fall back to a 4xx/5xx text match.
        self.assertEqual(
            github_mailer.extract_smtp_code(RuntimeError("(450, b'try later')")),
            450,
        )
        self.assertIsNone(
            github_mailer.extract_smtp_code(RuntimeError("SMTP timeout"))
        )
        self.assertIsNone(github_mailer.extract_smtp_code(None))
        # Out-of-range / bool-like attributes are ignored.
        class Weird(Exception):
            smtp_code = 999
            recipients = {}
        self.assertIsNone(github_mailer.extract_smtp_code(Weird()))

    def test_mark_failed_payload_includes_smtp_code_only_when_given(self):
        with mock.patch.object(
            github_mailer.requests, "post",
            return_value=_FakeResponse({"success": True}),
        ) as post:
            github_mailer._mark_failed(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "s"}, 5, "err", domain_id=7, smtp_code=450,
            )
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["smtp_code"], 450)
        self.assertEqual(payload["domain_id"], 7)

        with mock.patch.object(
            github_mailer.requests, "post",
            return_value=_FakeResponse({"success": True}),
        ) as post2:
            github_mailer._mark_failed(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "s"}, 5, "err",
            )
        self.assertNotIn("smtp_code", post2.call_args.kwargs["json"])

    def test_send_batch_uses_active_template_and_reports_smtp_code(self):
        active_template = {
            "subject": "Custom for {school_name}",
            "text_body": TEMPLATE_TEXT,
            "html_body": TEMPLATE_HTML,
            "template_id": "db:first_outreach:v3",
        }
        with mock.patch.object(
            github_mailer, "_get_mailer_enabled", return_value=True
        ), mock.patch.object(
            github_mailer, "_issue_ally_code", return_value="GV/S2+TEST"
        ), mock.patch.object(
            github_mailer, "_resolve_attachment_paths", return_value=[]
        ), mock.patch.object(
            github_mailer, "send_smtp",
            side_effect=RuntimeError("(450, b'try later')"),
        ), mock.patch.object(
            github_mailer, "_mark_failed"
        ) as mark_failed:
            sent, failed, did_smtp = github_mailer._send_batch(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "s"},
                [PENDING_SCHOOL], ACTIVE_DOMAIN, False,
                active_template=active_template,
            )
        self.assertEqual((sent, failed, did_smtp), (0, 1, True))
        mark_failed.assert_called_once_with(
            "https://railway.example.test/api/gv-mailer",
            {"X-Cron-Secret": "s"},
            42,
            "RuntimeError: (450, b'try later')",
            domain_id=7,
            smtp_code=450,
        )

    def test_send_batch_success_renders_override_with_school_personalization(self):
        active_template = {
            "subject": "Custom for {school_name}",
            "text_body": TEMPLATE_TEXT,
            "html_body": TEMPLATE_HTML,
            "template_id": "db:first_outreach:v3",
        }
        with mock.patch.object(
            github_mailer, "_get_mailer_enabled", return_value=True
        ), mock.patch.object(
            github_mailer, "_issue_ally_code", return_value="GV/S2+TEST"
        ), mock.patch.object(
            github_mailer, "_resolve_attachment_paths", return_value=[]
        ), mock.patch.object(
            github_mailer, "send_smtp",
            return_value="<mid@example.test>",
        ) as send_smtp, mock.patch.object(
            github_mailer, "_mark_sent"
        ) as mark_sent:
            sent, failed, _ = github_mailer._send_batch(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "s"},
                [PENDING_SCHOOL], ACTIVE_DOMAIN, False,
                active_template=active_template,
            )
        self.assertEqual((sent, failed), (1, 0))
        args = send_smtp.call_args.args
        kwargs = send_smtp.call_args.kwargs
        self.assertEqual(args[4], "Custom for Example School")
        self.assertIn("Hello Dr. A & B, Example School in Chennai", args[5])
        self.assertNotIn("{", args[5])
        self.assertIn("Dr. A &amp; B", kwargs["html_body"])
        self.assertIn("CBSE", kwargs["html_body"])
        self.assertEqual(mark_sent.call_args.kwargs["template_id"],
                         "db:first_outreach:v3")

    def test_single_domain_run_fetches_active_template_once(self):
        pending_school = {
            "id": 42, "email": "school@example.test",
            "school_name": "Example School", "city": "Bengaluru",
        }

        def fake_get(url, **kwargs):
            if url.endswith("/cron/domain-by-name"):
                return _FakeResponse(ACTIVE_DOMAIN)
            if url.endswith("/cron/pending-schools"):
                return _FakeResponse([pending_school])
            raise AssertionError(f"unexpected GET {url}")

        override = {
            "subject": "S", "text_body": "T", "html_body": "H",
            "template_id": "db:first_outreach:v7",
        }
        env = {"MAX_PER_RUN": "100"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(
                    github_mailer.requests, "get", side_effect=fake_get
                ), \
                mock.patch.object(
                    github_mailer, "_fetch_active_template", return_value=override
                ) as fetch_tpl, \
                mock.patch.object(
                    github_mailer, "_send_batch", return_value=(1, 0, True)
                ) as send_batch:
            rc = github_mailer._run_single_domain(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "s"},
                "mail.example.test",
            )
        self.assertEqual(rc, 0)
        fetch_tpl.assert_called_once()
        self.assertEqual(send_batch.call_args.kwargs["active_template"], override)


class FollowupRunTemplateOverrideTests(unittest.TestCase):
    def test_followup_run_uses_active_db_template(self):
        override = {
            "subject": "Re: {principal_name} at {school_name}",
            "text_body": "Hi {principal_name}, {city}. " + REQUIRED,
            "html_body": None,
            "template_id": "db:followup:v5",
        }

        def fake_get(url, **kwargs):
            if url.endswith("/cron/status"):
                return _FakeResponse({"mailer_enabled": True})
            if url.endswith("/cron/active-domain"):
                return _FakeResponse(ACTIVE_DOMAIN)
            if url.endswith("/cron/pending-followups"):
                return _FakeResponse([PENDING_SCHOOL])
            raise AssertionError(f"unexpected GET {url}")

        def fake_post(url, **kwargs):
            if url.endswith("/api/admin/ally-referral-codes"):
                return _FakeResponse({"code": "GV/S2+TEST"})
            if url.endswith("/cron/mark-followup-sent"):
                return _FakeResponse({"success": True})
            raise AssertionError(f"unexpected POST {url}")

        with mock.patch.dict(os.environ, {"MAX_PER_RUN": "1"}, clear=True), \
                mock.patch.object(
                    followup_mailer.requests, "get", side_effect=fake_get
                ), \
                mock.patch.object(
                    followup_mailer.requests, "post", side_effect=fake_post
                ), \
                mock.patch.object(
                    github_mailer, "_fetch_active_template", return_value=override
                ) as fetch_tpl, \
                mock.patch.object(
                    github_mailer, "_issue_ally_code", return_value="GV/S2+TEST"
                ), \
                mock.patch.object(
                    github_mailer, "send_smtp",
                    return_value="<followup@example.test>",
                ) as send_smtp, \
                mock.patch.object(
                    github_mailer, "_resolve_attachment_paths", return_value=[]
                ):
            rc = followup_mailer.run_followups(
                "https://railway.example.test/api/gv-mailer",
                {"X-Cron-Secret": "s"},
            )
        self.assertEqual(rc, 0)
        fetch_tpl.assert_called_once()
        self.assertEqual(fetch_tpl.call_args.args[2], "followup")
        args = send_smtp.call_args.args
        self.assertEqual(args[4], "Re: Dr. A & B at Example School")
        self.assertIn("Hi Dr. A & B, Chennai.", args[5])
        self.assertNotIn("{", args[5])


if __name__ == "__main__":
    unittest.main()
