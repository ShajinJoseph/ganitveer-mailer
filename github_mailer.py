"""Standalone GanitVeer school mailer, run by GitHub Actions.

Railway blocks all outbound SMTP, so the actual sending happens here, on a
GitHub Actions runner (which permits outbound SMTP). The Railway backend only
serves the work queue and records results via the /api/gv-mailer/cron/*
endpoints, all gated by the X-Cron-Secret header.

Flow per run:
  1. GET  /cron/pending-schools   -> today's batch (unchanged queue semantics)
  2. GET  /cron/active-domain     -> least-used sender domain (with SMTP creds)
  3. for each school, up to the domain's remaining daily cap:
       - issue/get the school's Ally referral code and build its register URL
       - render the Season 2 first-outreach email (plain text + HTML)
       - send as multipart/mixed (multipart/alternative + attachments)
       - POST /cron/mark-sent  or  /cron/mark-failed
       - sleep random 45-180s between sends
       - stop once the domain's daily cap is reached

The Season 2 templates live in templates/season2/ (loaded relative to this
file); this script stays self-contained apart from `requests` and the stdlib.

Env vars:
  RAILWAY_API_URL, CRON_SECRET,
  GV_ADMIN_URL, GV_CRON_SECRET,
  SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD, FROM_EMAIL, FROM_NAME
  (fallback only; production resolves SMTP creds from the sender domain record),
  PARENT_BROCHURE_FORMAT (optional: "jpg" default, or "pdf" alternative)
  (SMTP_PORT is no longer used: the connection is SSL, hardcoded to port 465.)

Offline CLI modes (no network or SMTP calls):
  python github_mailer.py --preview
  python github_mailer.py --validate

Manual end-to-end test send (real Ally-code issuance + real SMTP, isolated from
the school queue; resolves a real sender domain from the Railway backend):
  python github_mailer.py --send-test --to you@example.com \
      [--school-name NAME] [--city CITY]
"""

import argparse
import html
import json
import os
import random
import re
import smtplib
import sys
import time
from email.encoders import encode_base64
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import make_msgid
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import requests

HTTP_TIMEOUT = 30
SMTP_TIMEOUT = 30

ROOT_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = ROOT_DIR / "templates" / "season2"
ASSETS_DIR = ROOT_DIR / "assets"

# Base URLs on the canonical www host (both apex and www resolve to www).
ALLY_REGISTER_BASE_URL = "https://www.ganitveer.com/register"
UNSUBSCRIBE_BASE_URL = "https://www.ganitveer.com/unsubscribe"
# Public backend endpoint that accepts the RFC 8058 one-click POST (fixed
# body `List-Unsubscribe=One-Click`) as well as rendering the GET confirm page.
UNSUBSCRIBE_POST_BASE_URL = (
    "https://gap-finder-ganitveer-production.up.railway.app"
    "/api/gv-mailer/unsubscribe"
)
UNSUBSCRIBE_MAILTO = "contact@ganitveer.com"

SEASON2_FIRST_TEMPLATE_ID = "s2_first_text_html"
FIRST_OUTREACH_VARIATIONS_FILE = "first_outreach_variations.json"
FIRST_OUTREACH_VARIATION_COUNT = 10
COORDINATOR_SECTION_MARKER = "Coordinator payouts under your institution code"
REQUIRED_PLACEHOLDERS = (
    "school_name",
    "register_url",
    "ally_code",
    "unsubscribe_url",
)
# Optional per-school personalization tokens (#29). Substituted when present
# in a template; missing/blank school fields render as an empty string so a
# template can safely reference {city} even for schools without a city.
OPTIONAL_PLACEHOLDERS = (
    "city",
    "state",
    "board",
    "principal_name",
)
VALID_TEMPLATE_KEYS = ("first_outreach", "followup")

# Default attachments: WhatsApp-friendly parent brochure + anonymised sample
# skill report. The PDF brochure is the PARENT_BROCHURE_FORMAT=pdf alternative.
# GanitVeer_Allies_Institutions.pdf is kept in assets/ for manual reference
# only and is intentionally not auto-attached.
SAMPLE_SKILL_REPORT_ASSET = "GanitVeer_Sample_Skill_Report.pdf"
PARENT_BROCHURE_ASSETS = {
    "jpg": "GanitVeer_For_Parents.jpg",
    "pdf": "GanitVeer_For_Parents.pdf",
}

ATTACHMENT_CONTENT_TYPES = {
    ".pdf": ("application", "pdf"),
    ".jpg": ("image", "jpeg"),
    ".jpeg": ("image", "jpeg"),
    ".txt": ("text", "plain"),
}

# Season 1 copy/facts that must not leak back into the live Season 2 templates.
FORBIDDEN_SEASON1_PATTERNS = (
    ("old event date", re.compile(r"29\s+November\s+2026")),
    ("old start time", re.compile(r"5:00\s+PM\s+IST")),
    ("old duration wording", re.compile(r"Around\s+20[–-]30\s+minutes")),
    ("old ranking wording", re.compile(r"no\s+public\s+rank\s+list")),
    ("old prize wording", re.compile(r"fixed\s+prize\s+pool", re.IGNORECASE)),
    ("old prize wording", re.compile(r"GanitVeer\s+Champion")),
    ("old prize wording", re.compile(r"GanitVeer\s+Achievers")),
    ("old signature title", re.compile(r"Founder,\s*GanitVeer")),
    ("apex host", re.compile(r"https://ganitveer\.com")),
)

# Copy rules for every first-outreach variation.
FORBIDDEN_FIRST_OUTREACH_PATTERNS = (
    ("Mitra mention", re.compile(r"mitra", re.IGNORECASE)),
    ("Instant mention", re.compile(r"instant", re.IGNORECASE)),
    ("em dash", re.compile(r"\u2014|&mdash;|&#8212;|&#x2014;", re.IGNORECASE)),
    ("legacy GV-Code wording", re.compile(r"\bGV[- ]?Code\b", re.IGNORECASE)),
)

_UNRESOLVED_TOKEN_RE = re.compile(r"\{[^{}\r\n]*\}")
_SUBJECT_PREFIX_RE = re.compile(r"^\s*subject\s*:", re.IGNORECASE)

SAMPLE_SCHOOL_NAME = "St. Mary's & St. Joseph's School"
SAMPLE_ALLY_CODE = "GV/S2+DEMO"
SAMPLE_UNSUBSCRIBE_EMAIL = "principal+preview@example.org"

TEST_SEND_DEFAULT_SCHOOL_NAME = "GanitVeer Internal Test — do not contact"
TEST_SEND_DEFAULT_CITY = "Bengaluru"
TEST_SEND_PREFIX = "[github-mailer] TEST SEND —"


class TemplateError(Exception):
    """Problem loading, rendering, or validating a mailer template."""


class MissingAttachmentError(Exception):
    """A required attachment asset is missing from disk."""


class MailerPaused(Exception):
    """Raised when the backend master kill-switch (gv_mailer_enabled) is off
    mid-batch. Carries counters for logging; unsent claims are released first."""

    def __init__(self, sent=0, failed=0, released=0, remaining=0):
        super().__init__(
            f"mailer paused (sent={sent}, failed={failed}, "
            f"released={released}, remaining={remaining})"
        )
        self.sent = sent
        self.failed = failed
        self.released = released
        self.remaining = remaining


# ===========================================================================
# Config helpers
# ===========================================================================

def _require_env(name: str) -> str:
    value = (os.environ.get(name) or "").strip()
    if not value:
        print(f"[github-mailer] FATAL: required env var {name} is not set")
        sys.exit(1)
    return value


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _mask_email(email: str) -> str:
    """Mask email for public logs: principal@school.edu.in -> pr****@school.edu.in"""
    if "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    masked_local = local[:2] + "****" if len(local) > 2 else "****"
    return f"{masked_local}@{domain}"


# ===========================================================================
# Season 2 template loading and rendering
# ===========================================================================

def _read_template(filename: str) -> str:
    path = TEMPLATES_DIR / filename
    try:
        return path.read_text(encoding="utf-8")
    except OSError as e:
        raise TemplateError(f"could not read template {path}: {e}") from e


def _validate_render_values(values: dict) -> None:
    missing = [
        key for key in REQUIRED_PLACEHOLDERS
        if not str(values.get(key) or "").strip()
    ]
    if missing:
        raise TemplateError(
            "missing or empty template value(s): " + ", ".join(missing)
        )


def _substitute(template: str, values: dict, *, escape_html: bool,
                label: str, extra_values: Optional[dict] = None) -> str:
    _validate_render_values(values)
    rendered = template
    for key in REQUIRED_PLACEHOLDERS:
        value = str(values.get(key))
        if escape_html:
            value = html.escape(value, quote=True)
        rendered = rendered.replace("{" + key + "}", value)
    # Optional personalization tokens: substitute when present, blank when not.
    # Unknown tokens still fail below (unresolved check).
    extras = extra_values or {}
    for key in OPTIONAL_PLACEHOLDERS:
        raw = extras.get(key)
        if raw is None:
            raw = values.get(key, "")
        value = str(raw or "").strip()
        if escape_html:
            value = html.escape(value, quote=True)
        rendered = rendered.replace("{" + key + "}", value)
    unresolved = sorted(set(_UNRESOLVED_TOKEN_RE.findall(rendered)))
    if unresolved:
        raise TemplateError(
            f"unresolved placeholder token(s) in {label}: "
            + ", ".join(unresolved)
        )
    return rendered


def render_plain(template: str, values: dict, label: str = "template",
                 extra_values: Optional[dict] = None) -> str:
    """Substitute placeholders in plain text with no HTML escaping."""
    return _substitute(template, values, escape_html=False, label=label,
                       extra_values=extra_values)


def render_html(template: str, values: dict, label: str = "template",
                extra_values: Optional[dict] = None) -> str:
    """Substitute placeholders in HTML, escaping every value (including in
    href/attribute positions) with html.escape(..., quote=True)."""
    return _substitute(template, values, escape_html=True, label=label,
                       extra_values=extra_values)


def _school_extra_values(school: dict) -> dict:
    """Optional personalization values for a school row (blank when missing)."""
    school = school or {}
    return {key: school.get(key) or "" for key in OPTIONAL_PLACEHOLDERS}


def _fetch_active_template(base, headers, key: str = "first_outreach") -> Optional[dict]:
    """Fetch the active DB template override from the backend (#29).

    Fail-open: any network/HTTP/malformed response returns None so sends fall
    back to the repo template files rather than failing. A 404 means no DB
    override has been published for this key.
    """
    if key not in VALID_TEMPLATE_KEYS:
        return None
    try:
        resp = requests.get(
            f"{base}/cron/active-template", headers=headers,
            params={"key": key}, timeout=HTTP_TIMEOUT,
        )
        if getattr(resp, "status_code", None) == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            print(f"[github-mailer] WARNING: /cron/active-template ({key}) "
                  "returned a non-object; using repo template")
            return None
        subject = data.get("subject")
        text_body = data.get("text_body")
        html_body = data.get("html_body")
        if not isinstance(subject, str) or not subject.strip():
            print(f"[github-mailer] WARNING: active template ({key}) has no "
                  "subject; using repo template")
            return None
        if not isinstance(text_body, str) or not text_body.strip():
            print(f"[github-mailer] WARNING: active template ({key}) has no "
                  "text_body; using repo template")
            return None
        if key == "first_outreach" and (
            not isinstance(html_body, str) or not html_body.strip()
        ):
            print(f"[github-mailer] WARNING: active template ({key}) has no "
                  "html_body; using repo template")
            return None
        if key != "first_outreach":
            html_body = None
        template_id = data.get("template_id")
        if not isinstance(template_id, str) or not template_id.strip():
            version = data.get("version")
            template_id = (
                f"db:{data.get('template_key') or key}:v{version}"
                if version else f"db:{key}"
            )
        return {
            "subject": subject.strip(),
            "text_body": text_body,
            "html_body": html_body,
            "template_id": template_id,
        }
    except Exception as e:
        print(f"[github-mailer] WARNING: could not fetch active template "
              f"({key}): {type(e).__name__}: {e} - using repo template")
        return None


def load_first_outreach_variations() -> dict:
    """Load the 10 paired first-outreach variations from disk.

    Only the subject, opening paragraph and closing paragraph rotate; the
    shared text/HTML bodies in first_outreach.txt/.html carry {opening} and
    {closing} tokens and are identical for all 10 variants."""
    path = TEMPLATES_DIR / FIRST_OUTREACH_VARIATIONS_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as e:
        raise TemplateError(f"could not read variations {path}: {e}") from e
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise TemplateError(f"invalid JSON in {path}: {e}") from e
    if not isinstance(data, dict):
        raise TemplateError(f"{path} must contain a JSON object")
    variations = {}
    lengths = set()
    for key in ("subjects", "openings", "closings"):
        values = data.get(key)
        if (
            not isinstance(values, list)
            or not values
            or not all(isinstance(v, str) and v.strip() for v in values)
        ):
            raise TemplateError(
                f"{FIRST_OUTREACH_VARIATIONS_FILE} must contain a non-empty "
                f"list of strings under {key!r}"
            )
        variations[key] = [v.strip() for v in values]
        lengths.add(len(values))
    if lengths != {FIRST_OUTREACH_VARIATION_COUNT}:
        raise TemplateError(
            f"{FIRST_OUTREACH_VARIATIONS_FILE} must contain exactly "
            f"{FIRST_OUTREACH_VARIATION_COUNT} subjects, openings and closings"
        )
    return variations


def _compose_first_outreach_variation(variation_index: Optional[int] = None) -> dict:
    """Select one paired variant and inject its opening/closing into the
    shared text and HTML bodies. Random selection mirrors the old 10-template
    rotation; callers may pass an index for previews/tests."""
    variations = load_first_outreach_variations()
    count = len(variations["subjects"])
    if variation_index is None:
        variation_index = random.randrange(count)
    elif (
        isinstance(variation_index, bool)
        or not isinstance(variation_index, int)
        or not 0 <= variation_index < count
    ):
        raise TemplateError(
            f"variant_index must be an integer between 0 and {count - 1}"
        )
    subject_template = variations["subjects"][variation_index]
    opening = variations["openings"][variation_index]
    closing = variations["closings"][variation_index]
    text_template = _read_template("first_outreach.txt")
    html_template = _read_template("first_outreach.html")
    for label, body in (("first_outreach.txt", text_template),
                        ("first_outreach.html", html_template)):
        for token in ("{opening}", "{closing}"):
            if token not in body:
                raise TemplateError(f"{label} is missing placeholder {token}")
    text_template = text_template.replace("{opening}", opening).replace(
        "{closing}", closing
    )
    html_template = html_template.replace("{opening}", opening).replace(
        "{closing}", closing
    )
    return {
        "index": variation_index,
        "count": count,
        "subject_template": subject_template,
        "text_template": text_template,
        "html_template": html_template,
        "template_id": f"{SEASON2_FIRST_TEMPLATE_ID}:v{variation_index + 1}",
    }


def render_first_outreach(school_name: str, register_url: str,
                          ally_code: str, unsubscribe_url: str,
                          template: Optional[dict] = None,
                          extra_values: Optional[dict] = None,
                          variant_index: Optional[int] = None) -> dict:
    """Render the Season 2 first outreach subject, plain text, and HTML.

    `template` is an optional active-template override (subject/text_body/
    html_body/template_id, e.g. from _fetch_active_template). When an override
    is active it replaces ALL 10 rotating variants with that single version.
    Otherwise one of the 10 paired variations is chosen (randomly, or by
    `variant_index` for previews/tests) and injected into the shared body."""
    values = {
        "school_name": (school_name or "").strip() or "your school",
        "register_url": (register_url or "").strip(),
        "ally_code": (ally_code or "").strip(),
        "unsubscribe_url": (unsubscribe_url or "").strip(),
    }
    if template is not None:
        if not isinstance(template, dict):
            raise TemplateError("active template override must be an object")
        subject_template = template.get("subject")
        text_template = template.get("text_body")
        html_template = template.get("html_body")
        if not isinstance(subject_template, str) or not subject_template.strip():
            raise TemplateError("active template override has no subject")
        if not isinstance(text_template, str) or not text_template.strip():
            raise TemplateError("active template override has no text_body")
        if not isinstance(html_template, str) or not html_template.strip():
            raise TemplateError("active template override has no html_body")
        subject_template = subject_template.strip()
        template_id = template.get("template_id") or "db:first_outreach"
        subject_label = "active template subject"
        text_label = "active template text_body"
        html_label = "active template html_body"
    else:
        variation = _compose_first_outreach_variation(variant_index)
        variant_no = variation["index"] + 1
        subject_template = variation["subject_template"]
        text_template = variation["text_template"]
        html_template = variation["html_template"]
        template_id = variation["template_id"]
        subject_label = f"first_outreach variation {variant_no} subject"
        text_label = f"first_outreach variation {variant_no} text"
        html_label = f"first_outreach variation {variant_no} HTML"
    return {
        "subject": render_plain(subject_template, values, subject_label,
                                extra_values=extra_values),
        "text_body": render_plain(text_template, values, text_label,
                                  extra_values=extra_values),
        "html_body": render_html(html_template, values, html_label,
                                 extra_values=extra_values),
        "template_id": template_id,
    }


def _build_unsubscribe_url(
    recipient_email: str, base_url: str = UNSUBSCRIBE_BASE_URL
) -> str:
    return f"{base_url}?email={quote(recipient_email, safe='')}"


def build_list_unsubscribe_headers(
    recipient_email: str, unsubscribe_url: Optional[str] = None
) -> dict:
    """RFC 8058 List-Unsubscribe headers for every outgoing email.

    The HTTPS URL points at the backend endpoint that accepts the RFC 8058
    one-click POST body (`List-Unsubscribe=One-Click`) as well as rendering the
    GET confirmation landing page. Built via the same URL helper as templates
    (with the POST-capable base URL), so quoting cannot drift."""
    url = (unsubscribe_url or "").strip() or _build_unsubscribe_url(
        recipient_email, UNSUBSCRIBE_POST_BASE_URL
    )
    url = url.replace("\r", "").replace("\n", "")
    return {
        "List-Unsubscribe": f"<mailto:{UNSUBSCRIBE_MAILTO}>, <{url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


# ===========================================================================
# Attachment manifest
# ===========================================================================

def _parent_brochure_asset() -> str:
    fmt = (_env("PARENT_BROCHURE_FORMAT", "jpg") or "jpg").lower()
    if fmt not in PARENT_BROCHURE_ASSETS:
        raise TemplateError(
            "PARENT_BROCHURE_FORMAT must be 'jpg' or 'pdf', got "
            f"{fmt!r}"
        )
    return PARENT_BROCHURE_ASSETS[fmt]


def first_outreach_attachments() -> list:
    """Return the required attachment filenames for the first outreach email."""
    return [_parent_brochure_asset(), SAMPLE_SKILL_REPORT_ASSET]


def _resolve_attachment_paths(names) -> list:
    resolved = []
    missing = []
    for name in names:
        path = ASSETS_DIR / name
        if path.is_file():
            resolved.append(path)
        else:
            missing.append(str(path))
    if missing:
        raise MissingAttachmentError(
            "missing required attachment(s): " + ", ".join(missing)
        )
    return resolved


# ===========================================================================
# Ally referral codes (GanitVeer admin app)
# ===========================================================================

def _issue_ally_code(school_name: str, city: str) -> Optional[str]:
    """Get-or-create the GanitVeer Ally referral code for one institution.

    Calls the admin app's idempotent /api/admin/ally-referral-codes endpoint,
    so the same institution always resolves to the same code. Returns the code,
    or None on any failure (missing config, missing city, network error,
    non-2xx, malformed/empty response). Never raises: a missing code simply
    means this school is retried on the next run.
    """
    admin_url = _env("GV_ADMIN_URL").rstrip("/")
    cron_secret = _env("GV_CRON_SECRET")
    if not admin_url or not cron_secret:
        print("[github-mailer] WARNING: GV_ADMIN_URL or GV_CRON_SECRET is not set - "
              "cannot issue Ally code")
        return None
    if not city:
        print(f"[github-mailer] WARNING: no city for {school_name!r} - "
              "cannot issue Ally code")
        return None
    try:
        resp = requests.post(
            f"{admin_url}/api/admin/ally-referral-codes",
            headers={"X-Cron-Secret": cron_secret},
            json={
                "institutionName": school_name,
                "city": city,
                "sourceChannel": "cold_email",
            },
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        code = (resp.json() or {}).get("code")
    except Exception as e:
        print(f"[github-mailer] WARNING: Ally code request failed for "
              f"{school_name!r}: {e}")
        return None
    if not code:
        print(f"[github-mailer] WARNING: Ally code response had no code for "
              f"{school_name!r}")
        return None
    return code


def _build_register_url(code: str) -> str:
    return f"{ALLY_REGISTER_BASE_URL}?ally={quote(code, safe='')}"


# ===========================================================================
# SMTP send
# ===========================================================================

def send_smtp(smtp, from_email, from_name, to_email, subject, text_body,
              html_body=None, attachment_paths=None, in_reply_to=None,
              references=None, list_unsubscribe_url=None) -> str:
    """Build and send one email via SMTP SSL. Returns the generated Message-ID.

    Optional in_reply_to/references set threading headers for follow-ups (the
    original outbound Message-ID); the follow-up still gets its own new
    Message-ID via make_msgid(domain=sender_domain). Every outgoing email
    carries RFC 8058 List-Unsubscribe / List-Unsubscribe-Post headers pointing
    at the backend one-click POST endpoint."""
    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = f"{from_name} <{from_email}>"
    msg["To"] = to_email
    sender_domain = from_email.rsplit("@", 1)[1] if "@" in from_email else None
    message_id = make_msgid(domain=sender_domain)
    msg["Message-ID"] = message_id
    for header, value in (
        ("In-Reply-To", in_reply_to),
        ("References", references),
    ):
        cleaned = str(value or "").strip().replace("\r", "").replace("\n", "")
        if cleaned:
            msg[header] = cleaned
    for header, value in build_list_unsubscribe_headers(
        to_email, list_unsubscribe_url
    ).items():
        msg[header] = value

    if html_body:
        alternative = MIMEMultipart("alternative")
        alternative.attach(MIMEText(text_body, "plain", "utf-8"))
        alternative.attach(MIMEText(html_body, "html", "utf-8"))
        msg.attach(alternative)
    else:
        msg.attach(MIMEText(text_body, "plain", "utf-8"))

    for raw_path in attachment_paths or []:
        path = Path(raw_path)
        if not path.is_file():
            raise MissingAttachmentError(f"missing required attachment: {path}")
        suffix = path.suffix.lower()
        if suffix not in ATTACHMENT_CONTENT_TYPES:
            raise TemplateError(f"unsupported attachment type: {path.name}")
        maintype, subtype = ATTACHMENT_CONTENT_TYPES[suffix]
        part = MIMEBase(maintype, subtype)
        part.set_payload(path.read_bytes())
        encode_base64(part)
        part.add_header(
            "Content-Disposition",
            "attachment",
            filename=path.name,
        )
        msg.attach(part)
        print(f"[github-mailer] attached {path.name} "
              f"({path.stat().st_size // 1024}KB)")

    with smtplib.SMTP_SSL(smtp["host"], 465, timeout=SMTP_TIMEOUT) as server:
        server.login(smtp["username"], smtp["password"])
        server.sendmail(from_email, [to_email], msg.as_string())
    return message_id


# ===========================================================================
# Preview and validation (no network / SMTP)
# ===========================================================================

def _sample_values() -> dict:
    return {
        "school_name": SAMPLE_SCHOOL_NAME,
        "ally_code": SAMPLE_ALLY_CODE,
        "register_url": _build_register_url(SAMPLE_ALLY_CODE),
        "unsubscribe_url": _build_unsubscribe_url(SAMPLE_UNSUBSCRIBE_EMAIL),
    }


def preview_templates() -> int:
    """Render the Season 2 first outreach variants with sample data and print them."""
    values = _sample_values()
    try:
        variations = load_first_outreach_variations()
        rendered = render_first_outreach(
            school_name=values["school_name"],
            register_url=values["register_url"],
            ally_code=values["ally_code"],
            unsubscribe_url=values["unsubscribe_url"],
            variant_index=0,
        )
        attachments = first_outreach_attachments()
    except (TemplateError, MissingAttachmentError) as e:
        print(f"[github-mailer] preview failed: {e}", file=sys.stderr)
        return 1

    print("=== Season 2 first outreach: subjects (10 variants) ===")
    for idx, subject in enumerate(variations["subjects"], 1):
        print(f"{idx:2d}. {subject}")
    print()
    print("=== Season 2 first outreach: variant 1 subject ===")
    print(rendered["subject"])
    print()
    print("=== Season 2 first outreach: variant 1 plain text ===")
    sys.stdout.write(rendered["text_body"])
    if not rendered["text_body"].endswith("\n"):
        print()
    print()
    print("=== Season 2 first outreach: variant 1 HTML ===")
    sys.stdout.write(rendered["html_body"])
    if not rendered["html_body"].endswith("\n"):
        print()
    print()
    print("=== Required attachments ===")
    for name in attachments:
        print(f"- assets/{name}")
    return 0


def validate_templates() -> int:
    """Validate the 10 first-outreach variations, escaping, placeholders, and assets."""
    errors = []

    variations = None
    base_text_tpl = base_html_tpl = None
    try:
        variations = load_first_outreach_variations()
        base_text_tpl = _read_template("first_outreach.txt")
        base_html_tpl = _read_template("first_outreach.html")
    except TemplateError as e:
        errors.append(str(e))

    if (
        variations is not None
        and base_text_tpl is not None
        and base_html_tpl is not None
    ):
        for label, body in (
            ("first_outreach.txt", base_text_tpl),
            ("first_outreach.html", base_html_tpl),
        ):
            for token in ("{opening}", "{closing}"):
                if token not in body:
                    errors.append(f"{label} is missing placeholder {token}")
            if any(_SUBJECT_PREFIX_RE.match(line) for line in body.splitlines()):
                errors.append(f"{label} must not contain a Subject: line")

        for key in ("subjects", "openings", "closings"):
            if len(set(variations[key])) != len(variations[key]):
                errors.append(
                    f"{FIRST_OUTREACH_VARIATIONS_FILE} {key} must contain "
                    "10 distinct entries"
                )

        for idx, subject_tpl in enumerate(variations["subjects"], 1):
            if not subject_tpl:
                errors.append(f"subject variation {idx} is empty")
            if "\n" in subject_tpl or "\r" in subject_tpl:
                errors.append(f"subject variation {idx} must be a single line")
            if _SUBJECT_PREFIX_RE.match(subject_tpl):
                errors.append(
                    f"subject variation {idx} must not include a 'Subject:' prefix"
                )
            if subject_tpl.lower().startswith("re:"):
                errors.append(f"subject variation {idx} must not start with 'Re:'")

        values = _sample_values()
        for i in range(len(variations["subjects"])):
            variant_no = i + 1
            opening = variations["openings"][i]
            closing = variations["closings"][i]
            subject_tpl = variations["subjects"][i]
            text_tpl = base_text_tpl.replace("{opening}", opening).replace(
                "{closing}", closing
            )
            html_tpl = base_html_tpl.replace("{opening}", opening).replace(
                "{closing}", closing
            )
            sources = {
                f"variant {variant_no} subject": subject_tpl,
                f"variant {variant_no} plain text": text_tpl,
                f"variant {variant_no} HTML": html_tpl,
            }
            for label, source in sources.items():
                for description, pattern in FORBIDDEN_SEASON1_PATTERNS:
                    if pattern.search(source):
                        errors.append(
                            f"{label} contains forbidden Season 1 pattern "
                            f"({description}): {pattern.pattern!r}"
                        )
                for description, pattern in FORBIDDEN_FIRST_OUTREACH_PATTERNS:
                    if pattern.search(source):
                        errors.append(
                            f"{label} contains forbidden pattern "
                            f"({description}): {pattern.pattern!r}"
                        )

            for label, source in (
                (f"variant {variant_no} plain text", text_tpl),
                (f"variant {variant_no} HTML", html_tpl),
            ):
                for key in REQUIRED_PLACEHOLDERS:
                    if "{" + key + "}" not in source:
                        errors.append(
                            f"{label} is missing placeholder {{{key}}}"
                        )
                if COORDINATOR_SECTION_MARKER not in source:
                    errors.append(
                        f"{label} is missing the Coordinator payouts section"
                    )
                elif "₹50" not in source:
                    errors.append(
                        f"{label} Coordinator payouts section is missing ₹50"
                    )

            try:
                rendered = render_first_outreach(
                    school_name=values["school_name"],
                    register_url=values["register_url"],
                    ally_code=values["ally_code"],
                    unsubscribe_url=values["unsubscribe_url"],
                    variant_index=i,
                )
                expected_subject = render_plain(
                    subject_tpl, values, f"variant {variant_no} subject"
                )
                if rendered["subject"] != expected_subject:
                    errors.append(
                        f"variant {variant_no} rendered subject mismatch"
                    )
                if SAMPLE_SCHOOL_NAME not in rendered["text_body"]:
                    errors.append(
                        f"variant {variant_no} plain text did not preserve "
                        "the sample school name verbatim"
                    )
                if SAMPLE_SCHOOL_NAME in rendered["html_body"]:
                    errors.append(
                        f"variant {variant_no} HTML contains unescaped "
                        "sample school name"
                    )
                if (
                    "St. Mary&#x27;s &amp; St. Joseph&#x27;s School"
                    not in rendered["html_body"]
                ):
                    errors.append(
                        f"variant {variant_no} HTML did not escape '&' and "
                        "apostrophe in school name"
                    )
                for token in _UNRESOLVED_TOKEN_RE.findall(rendered["text_body"]):
                    errors.append(
                        f"unresolved token in variant {variant_no} plain "
                        f"text: {token}"
                    )
                for token in _UNRESOLVED_TOKEN_RE.findall(rendered["html_body"]):
                    errors.append(
                        f"unresolved token in variant {variant_no} HTML: {token}"
                    )
            except TemplateError as e:
                errors.append(f"variant {variant_no}: {e}")

            if i == 0:
                special_values = dict(values)
                special_values["school_name"] = 'A & B <C> "D" \'E\''
                special_html = render_html(
                    html_tpl, special_values, "variant 1 HTML escaping test"
                )
                expected_escaped = "A &amp; B &lt;C&gt; &quot;D&quot; &#x27;E&#x27;"
                if expected_escaped not in special_html:
                    errors.append(
                        "HTML escaping did not escape &, <, >, \", and '"
                    )
                for raw in ('A & B', "<C>", '"D"', "'E'"):
                    if raw in special_html:
                        errors.append(
                            f"HTML escaping left raw value in output: {raw!r}"
                        )

                attr_values = dict(values)
                attr_values["register_url"] = 'https://example.test/r?q="a&b'
                attr_values["unsubscribe_url"] = 'https://example.test/u?q="c&d'
                attr_values["ally_code"] = 'A&B"C'
                attr_html = render_html(
                    html_tpl, attr_values, "variant 1 HTML attribute escaping test"
                )
                for raw in ('q="a', 'q="c', 'A&B"C'):
                    if raw in attr_html:
                        errors.append(
                            f"HTML attribute escaping left raw value: {raw!r}"
                        )
                if 'q=&quot;a&amp;b' not in attr_html:
                    errors.append(
                        "HTML attribute escaping did not escape register_url"
                    )
                if 'q=&quot;c&amp;d' not in attr_html:
                    errors.append(
                        "HTML attribute escaping did not escape unsubscribe_url"
                    )

    try:
        names = first_outreach_attachments()
        if "GanitVeer_Allies_Institutions.pdf" in names:
            errors.append("Allies PDF must not be in the default attachment manifest")
        for path in _resolve_attachment_paths(names):
            if not path.is_file():
                errors.append(f"required attachment missing: {path}")
    except (TemplateError, MissingAttachmentError) as e:
        errors.append(str(e))

    for asset_name in (
        PARENT_BROCHURE_ASSETS["jpg"],
        PARENT_BROCHURE_ASSETS["pdf"],
        SAMPLE_SKILL_REPORT_ASSET,
        "GanitVeer_Allies_Institutions.pdf",
    ):
        path = ASSETS_DIR / asset_name
        if not path.is_file():
            errors.append(f"expected Season 2 asset missing: {path}")

    if errors:
        for error in errors:
            print(f"[github-mailer] VALIDATION ERROR: {error}", file=sys.stderr)
        print(f"[github-mailer] validation FAILED with {len(errors)} error(s)",
              file=sys.stderr)
        return 1
    print("[github-mailer] validation OK: 10 first-outreach variations, "
          "escaping, placeholders, and required attachments are valid")
    return 0

# ===========================================================================
# Manual end-to-end test send
# ===========================================================================

def _fetch_test_domain(base, headers):
    """Resolve a real enabled sender domain for a manual test send.

    Prefers ``/cron/active-domain`` (least-used enabled domain under its daily
    cap). If every domain is at its cap (null/empty), falls back to
    ``/cron/domains`` and picks the first enabled domain, ignoring caps. Both
    are read-only GETs and do not increment any send counters.
    """
    resp = requests.get(f"{base}/cron/active-domain", headers=headers,
                        timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    domain = resp.json()
    if domain:
        return domain

    resp = requests.get(f"{base}/cron/domains", headers=headers,
                        timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    payload = resp.json()
    domains = payload.get("domains") if isinstance(payload, dict) else payload
    for candidate in domains or []:
        if candidate.get("enabled"):
            return candidate
    return None


def run_test_send(to_email: str, school_name: str, city: str) -> int:
    """Send one real production-identical email to a single test recipient.

    Clones the production send path: resolves a real sender domain from the
    Railway backend, builds SMTP creds via ``_smtp_config(domain)``, issues the
    Ally code via ``_issue_ally_code``, renders ``render_first_outreach``, and
    sends via ``send_smtp``. Differs only in the recipient and in never touching
    the school queue or send/fail bookkeeping.
    """
    to_email = (to_email or "").strip()
    if not to_email or "@" not in to_email:
        print(f"{TEST_SEND_PREFIX} invalid or missing recipient email",
              file=sys.stderr)
        return 2
    school_name = (school_name or "").strip() or TEST_SEND_DEFAULT_SCHOOL_NAME
    city = (city or "").strip() or TEST_SEND_DEFAULT_CITY

    # TEST SEND ISOLATION: this path never calls /cron/pending-schools,
    # /cron/mark-sent, or /cron/mark-failed. It only reads a sender domain via
    # the read-only /cron/active-domain (or /cron/domains fallback), which does
    # not increment any send counters.
    api_url = _require_env("RAILWAY_API_URL").rstrip("/")
    cron_secret = _require_env("CRON_SECRET")
    headers = {"X-Cron-Secret": cron_secret}
    base = f"{api_url}/api/gv-mailer"

    try:
        domain = _fetch_test_domain(base, headers)
    except Exception as e:
        print(f"{TEST_SEND_PREFIX} failed: could not fetch sender domain: "
              f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if not domain:
        print(f"{TEST_SEND_PREFIX} failed: no enabled sender domain available",
              file=sys.stderr)
        return 1
    smtp, from_email, from_name = _smtp_config(domain)

    try:
        attachment_paths = _resolve_attachment_paths(first_outreach_attachments())
    except (TemplateError, MissingAttachmentError) as e:
        print(f"{TEST_SEND_PREFIX} failed: {e}", file=sys.stderr)
        return 1

    # Real Ally-code issuance (same admin endpoint, auth, and cold_email channel
    # as production). The unmistakable default school name marks this test.
    ally_code = _issue_ally_code(school_name, city)
    if not ally_code:
        print(f"{TEST_SEND_PREFIX} failed: no Ally code issued for "
              f"{school_name!r}", file=sys.stderr)
        return 1
    register_url = _build_register_url(ally_code)
    unsubscribe_url = _build_unsubscribe_url(to_email)
    list_unsubscribe_url = _build_unsubscribe_url(
        to_email, UNSUBSCRIBE_POST_BASE_URL
    )

    try:
        template = render_first_outreach(
            school_name=school_name,
            register_url=register_url,
            ally_code=ally_code,
            unsubscribe_url=unsubscribe_url,
            template=_fetch_active_template(base, headers, "first_outreach"),
            extra_values={
                "city": city, "state": "", "board": "", "principal_name": "",
            },
        )
    except TemplateError as e:
        print(f"{TEST_SEND_PREFIX} failed: template render failed: {e}",
              file=sys.stderr)
        return 1

    try:
        message_id = send_smtp(
            smtp,
            from_email,
            from_name,
            to_email,
            template["subject"],
            template["text_body"],
            html_body=template["html_body"],
            attachment_paths=attachment_paths,
            list_unsubscribe_url=list_unsubscribe_url,
        )
    except Exception as e:
        print(f"{TEST_SEND_PREFIX} failed to send to {to_email}: "
              f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1

    print(f"{TEST_SEND_PREFIX} recipient: {to_email}")
    print(f"{TEST_SEND_PREFIX} school name: {school_name}")
    print(f"{TEST_SEND_PREFIX} Ally code: {ally_code}")
    print(f"{TEST_SEND_PREFIX} register URL: {register_url}")
    print(f"{TEST_SEND_PREFIX} Message-ID: {message_id}")
    return 0


# ===========================================================================
# Main mailer
# ===========================================================================

def _smtp_config(domain: dict):
    """Resolve SMTP creds + From identity: prefer the domain record, fall back
    to env vars for any field the API did not provide."""
    smtp = {
        "host":     domain.get("smtp_host") or _require_env("SMTP_HOST"),
        "port":     int(domain.get("smtp_port") or _env("SMTP_PORT", "587") or 587),
        "username": domain.get("smtp_username") or _require_env("SMTP_USERNAME"),
        "password": domain.get("smtp_password") or _require_env("SMTP_PASSWORD"),
    }
    from_email = domain.get("from_email") or _require_env("FROM_EMAIL")
    from_name = domain.get("from_name") or _env("FROM_NAME", "GanitVeer Team") or "GanitVeer Team"
    return smtp, from_email, from_name


def _get_mailer_enabled(base, headers) -> bool:
    """Re-read the backend master kill-switch via GET /cron/status.

    Fail-closed: a network/HTTP/malformed response is treated as disabled so a
    broken status probe cannot keep sending after an admin paused the mailer."""
    try:
        resp = requests.get(f"{base}/cron/status", headers=headers,
                            timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        data = resp.json() or {}
        if "mailer_enabled" not in data:
            print("[github-mailer] WARNING: /cron/status omitted mailer_enabled "
                  "- treating as paused")
            return False
        return bool(data["mailer_enabled"])
    except Exception as e:
        print(f"[github-mailer] WARNING: kill-switch status check failed ({e}) "
              "- treating as paused")
        return False


def _release_claims(base, headers, school_ids,
                    endpoint="/cron/release-claims") -> int:
    """Release un-sent claims after a pause abort. Best-effort: on failure the
    rows remain claimed until the claim TTL expires, so the run still stops."""
    ids = []
    for sid in school_ids or []:
        if sid is not None:
            try:
                ids.append(int(sid))
            except (TypeError, ValueError):
                continue
    if not ids:
        return 0
    try:
        resp = requests.post(
            f"{base}{endpoint}", headers=headers, timeout=HTTP_TIMEOUT,
            json={"school_ids": ids},
        )
        resp.raise_for_status()
        data = resp.json() or {}
        return int(data.get("released") or 0)
    except Exception as e:
        print(f"[github-mailer] WARNING: could not release {len(ids)} claim(s) "
              f"via {endpoint}: {e}")
        return 0


def _remaining_ids(batch, start_index):
    return [
        s.get("id") for s in batch[start_index:]
        if s.get("id") is not None
    ]


def _abort_paused(base, headers, remaining_ids, sent, failed, did_smtp,
                  endpoint="/cron/release-claims"):
    released = _release_claims(base, headers, remaining_ids, endpoint=endpoint)
    print(f"[github-mailer] PAUSED: gv_mailer_enabled is off — aborting batch "
          f"(sent={sent}, failed={failed}, released={released}, "
          f"unsent={len(remaining_ids)})")
    raise MailerPaused(
        sent=sent, failed=failed, released=released,
        remaining=len(remaining_ids),
    )


def _fetch_pending(base, headers, limit=None, shard=None, shard_count=None,
                   overflow=False):
    params = {}
    if limit:
        params["limit"] = limit
    if shard is not None and shard_count is not None:
        params["shard"] = shard
        params["shard_count"] = shard_count
        if overflow:
            params["overflow"] = "true"
    resp = requests.get(f"{base}/cron/pending-schools", headers=headers,
                        params=params or None, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.json() or []


def _inter_send_delay() -> float:
    """Non-uniform 45-180s delay between consecutive sends (reduces server load)."""
    return random.choice([
        random.uniform(45, 75),    # short pause - 50% of sends
        random.uniform(45, 75),
        random.uniform(45, 75),
        random.uniform(45, 75),
        random.uniform(45, 75),
        random.uniform(75, 120),   # medium pause - 30% of sends
        random.uniform(75, 120),
        random.uniform(75, 120),
        random.uniform(120, 180),  # long pause - 20% of sends
        random.uniform(120, 180),
    ])


def extract_smtp_code(exc) -> Optional[int]:
    """Extract an SMTP reply code (4xx/5xx) from a send exception, if any.

    Handles smtplib.SMTPRecipientsRefused (recipients -> {addr: (code, msg)}),
    SMTPResponseException subclasses (smtp_code attr), and a conservative text
    fallback for wrapped exceptions like 'RuntimeError: (550, b"..." )'."""
    if exc is None:
        return None
    recipients = getattr(exc, "recipients", None)
    if isinstance(recipients, dict):
        for value in recipients.values():
            if isinstance(value, (tuple, list)) and value:
                try:
                    code = int(value[0])
                except (TypeError, ValueError):
                    continue
                if 400 <= code <= 599:
                    return code
    for attr in ("smtp_code", "code"):
        raw = getattr(exc, attr, None)
        if isinstance(raw, bool) or raw is None:
            continue
        try:
            code = int(raw)
        except (TypeError, ValueError):
            continue
        if 400 <= code <= 599:
            return code
    match = re.search(r"\b([45]\d{2})\b", str(exc))
    if match:
        return int(match.group(1))
    return None


def _send_batch(base, headers, batch, domain, did_smtp, active_template=None):
    """Send to every school in `batch` using `domain`. A non-uniform 45-180s
    delay is applied before each send after the first; `did_smtp` is threaded
    through so a multi-domain run keeps one global cadence. Returns
    (sent, failed, did_smtp)."""
    smtp, from_email, from_name = _smtp_config(domain)
    domain_id = domain["id"]
    sent = 0
    failed = 0

    # Resolve required attachments up front. If any required asset is missing,
    # skip the batch without sending (and without marking schools failed, so
    # they are retried once the asset is restored).
    try:
        attachment_paths = _resolve_attachment_paths(first_outreach_attachments())
    except (TemplateError, MissingAttachmentError) as e:
        print(f"[github-mailer] ERROR: {e} - skipping {len(batch)} school(s); "
              "no emails sent")
        return sent, failed, did_smtp

    for idx, school in enumerate(batch):
        # Re-check the master kill-switch before preparing each send. One small
        # GET per send (~45-180s apart) gives immediate pause after a settled
        # send instead of waiting for the rest of the claimed batch.
        if not _get_mailer_enabled(base, headers):
            _abort_paused(base, headers, _remaining_ids(batch, idx),
                          sent, failed, did_smtp)

        school_id = school.get("id")
        to_email = (school.get("email") or "").strip().split(",")[0].strip()
        school_name = school.get("school_name") or "your school"

        if not to_email or "@" not in to_email:
            print(f"[github-mailer] school {school_id}: invalid email, marking failed")
            _mark_failed(base, headers, school_id, "invalid or missing email",
                         domain_id=domain_id)
            failed += 1
            continue

        # Issue the school's Ally code before sending. A missing code is not a
        # send failure: skip this school for now and retry on the next run.
        ally_code = _issue_ally_code(school_name, school.get("city") or "")
        if not ally_code:
            print(f"[github-mailer] school {school_id}: no Ally code issued - "
                  "skipping this run")
            continue
        register_url = _build_register_url(ally_code)
        unsubscribe_url = _build_unsubscribe_url(to_email)
        list_unsubscribe_url = _build_unsubscribe_url(
            to_email, UNSUBSCRIBE_POST_BASE_URL
        )

        try:
            template = render_first_outreach(
                school_name=school_name,
                register_url=register_url,
                ally_code=ally_code,
                unsubscribe_url=unsubscribe_url,
                template=active_template,
                extra_values=_school_extra_values(school),
            )
        except TemplateError as e:
            print(f"[github-mailer] school {school_id}: template render failed - "
                  f"skipping: {e}")
            continue

        if did_smtp:
            # Non-uniform delay between sends - reduces server load
            delay = _inter_send_delay()
            print(f"[github-mailer] sleeping {delay:.1f}s before next send")
            time.sleep(delay)
            # The pause may have been flipped during the sleep: check again
            # right before opening SMTP so no email goes out after the toggle.
            if not _get_mailer_enabled(base, headers):
                _abort_paused(base, headers, _remaining_ids(batch, idx),
                              sent, failed, did_smtp)

        try:
            message_id = send_smtp(smtp, from_email, from_name, to_email,
                                   template["subject"], template["text_body"],
                                   html_body=template["html_body"],
                                   attachment_paths=attachment_paths,
                                   list_unsubscribe_url=list_unsubscribe_url)
        except MissingAttachmentError as e:
            print(f"[github-mailer] school {school_id}: skipping - {e}")
            did_smtp = True
            continue
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            print(f"[github-mailer] school {school_id} ({_mask_email(to_email)}): send FAILED: {err}")
            smtp_code = extract_smtp_code(e)
            if smtp_code is not None:
                _mark_failed(base, headers, school_id, err,
                             domain_id=domain_id, smtp_code=smtp_code)
            else:
                _mark_failed(base, headers, school_id, err,
                             domain_id=domain_id)
            failed += 1
        else:
            print(f"[github-mailer] school {school_id} ({_mask_email(to_email)}): "
                  f"sent (template={template['template_id']})")
            _mark_sent(
                base, headers, school_id, domain_id, template["subject"],
                message_id=message_id,
                template_id=template["template_id"],
            )
            sent += 1
        did_smtp = True

    return sent, failed, did_smtp


def _run_single_domain(base, headers, domain_name) -> int:
    """One matrix job: send only for `domain_name`, up to its remaining cap."""
    try:
        resp = requests.get(f"{base}/cron/domain-by-name", headers=headers,
                            params={"domain": domain_name}, timeout=HTTP_TIMEOUT)
        if resp.status_code == 404:
            print(f"[github-mailer] domain {domain_name} not found or disabled - nothing to do")
            return 0
        resp.raise_for_status()
        domain = resp.json()
    except Exception as e:
        print(f"[github-mailer] FATAL: could not fetch domain {domain_name}: {e}")
        return 1
    if not domain:
        print(f"[github-mailer] domain {domain_name} not found - nothing to do")
        return 0

    daily_cap = int(domain.get("daily_cap") or 0)
    today_sends = int(domain.get("today_sends") or 0)
    remaining = max(0, daily_cap - today_sends)
    # Cap each batch run so a 200/day domain finishes well inside the
    # workflow timeout; overridable from the workflow via MAX_PER_RUN.
    max_per_run = int(_env("MAX_PER_RUN", "100") or "100")
    limit = min(remaining, max_per_run)
    if remaining <= 0:
        print(f"[github-mailer] domain {domain_name} at daily cap ({today_sends}/{daily_cap}) - nothing to do")
        return 0

    # Advisory partition: this job prefers schools where
    # (id % shard_count) == shard, but falls back to other shards if its own
    # shard is empty or short of the per-run limit. The backend claims the
    # returned rows atomically, so parallel domain jobs still never overlap and
    # a disabled/capped domain cannot permanently strand its shard.
    shard_raw = _env("MAILER_SHARD")
    shard_count_raw = _env("MAILER_SHARD_COUNT")
    shard = int(shard_raw) if shard_raw else None
    shard_count = int(shard_count_raw) if shard_count_raw else None

    try:
        pending = _fetch_pending(base, headers, limit=limit,
                                 shard=shard, shard_count=shard_count,
                                 overflow=True)
    except Exception as e:
        print(f"[github-mailer] FATAL: could not fetch pending schools: {e}")
        return 1
    if not pending:
        print("[github-mailer] No pending schools. Nothing to do.")
        return 0

    shard_note = f", shard {shard}/{shard_count} (overflow allowed)" if shard is not None and shard_count else ""
    print(f"[github-mailer] domain {domain_name}: sending {len(pending)} "
          f"(remaining cap {remaining}, per-run cap {max_per_run}{shard_note}).")
    active_template = _fetch_active_template(base, headers, "first_outreach")
    try:
        sent, failed, _ = _send_batch(
            base, headers, pending, domain, did_smtp=False,
            active_template=active_template,
        )
    except MailerPaused:
        print(f"[github-mailer] Stopped early ({domain_name}) — mailer paused.")
        return 0
    print(f"[github-mailer] Done ({domain_name}). sent={sent} failed={failed}")
    return 0


def _run_all_domains(base, headers) -> int:
    """Backwards-compatible path (no MAILER_DOMAIN): fetch all pending once, then
    loop the least-used domain until schools run out or every domain is capped."""
    try:
        pending = _fetch_pending(base, headers)
    except Exception as e:
        print(f"[github-mailer] FATAL: could not fetch pending schools: {e}")
        return 1
    if not pending:
        print("[github-mailer] No pending schools. Nothing to do.")
        return 0

    print(f"[github-mailer] {len(pending)} pending schools to process.")
    active_template = _fetch_active_template(base, headers, "first_outreach")
    sent = 0
    failed = 0
    did_smtp = False
    while pending:
        try:
            resp = requests.get(f"{base}/cron/active-domain", headers=headers, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            domain = resp.json()
        except Exception as e:
            print(f"[github-mailer] FATAL: could not fetch active domain: {e}")
            return 1
        if not domain:
            print("[github-mailer] all domains at daily cap")
            break
        daily_cap = int(domain.get("daily_cap") or 0)
        today_sends = int(domain.get("today_sends") or 0)
        remaining = max(0, daily_cap - today_sends)
        if remaining <= 0:
            print("[github-mailer] all domains at daily cap")
            break
        batch = pending[:remaining]
        leftover = pending[len(batch):]
        print(f"[github-mailer] domain {domain.get('domain')} remaining cap {remaining}; "
              f"sending {len(batch)} of {len(pending)} remaining.")
        try:
            s, f, did_smtp = _send_batch(
                base, headers, batch, domain, did_smtp,
                active_template=active_template,
            )
        except MailerPaused:
            # _send_batch released this batch's unsent rows; release any rows
            # beyond this batch that were claimed by the initial fetch too.
            if leftover:
                extra_ids = [x.get("id") for x in leftover if x.get("id") is not None]
                extra_released = _release_claims(base, headers, extra_ids)
                print(f"[github-mailer] Released {extra_released} additional "
                      "unsent claim(s) from the multi-domain batch.")
            print("[github-mailer] Stopped early — mailer paused.")
            return 0
        sent += s
        failed += f
        pending = leftover
        if not pending:
            break

    print(f"[github-mailer] Done. total sent={sent} failed={failed}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="GanitVeer Season 2 school mailer (or offline preview/validation)"
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Render the Season 2 first outreach (text + HTML) with sample data; no network/SMTP",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate templates, escaping, placeholders and required attachments; no network/SMTP",
    )
    parser.add_argument(
        "--send-test",
        action="store_true",
        help="Send one real test email via real Ally-code issuance and SMTP (isolated from the school queue)",
    )
    parser.add_argument(
        "--to",
        metavar="EMAIL",
        help="Recipient email for --send-test",
    )
    parser.add_argument(
        "--school-name",
        default=TEST_SEND_DEFAULT_SCHOOL_NAME,
        help=f"School name used for --send-test (default: {TEST_SEND_DEFAULT_SCHOOL_NAME!r})",
    )
    parser.add_argument(
        "--city",
        default=TEST_SEND_DEFAULT_CITY,
        help=f"City used for --send-test Ally-code issuance (default: {TEST_SEND_DEFAULT_CITY!r})",
    )
    args = parser.parse_args()

    if args.validate:
        rc = validate_templates()
        if rc != 0:
            return rc
    if args.preview:
        return preview_templates()
    if args.validate:
        return 0
    if args.send_test:
        if not args.to:
            print("[github-mailer] FATAL: --send-test requires --to <email>",
                  file=sys.stderr)
            return 2
        return run_test_send(args.to, args.school_name, args.city)

    api_url = _require_env("RAILWAY_API_URL").rstrip("/")
    cron_secret = _require_env("CRON_SECRET")
    headers = {"X-Cron-Secret": cron_secret}
    base = f"{api_url}/api/gv-mailer"

    mailer_domain = _env("MAILER_DOMAIN")
    if mailer_domain:
        print(f"[github-mailer] MAILER_DOMAIN={mailer_domain} - single-domain mode")
        return _run_single_domain(base, headers, mailer_domain)
    print("[github-mailer] no MAILER_DOMAIN - multi-domain (active-domain) mode")
    return _run_all_domains(base, headers)


def _mark_sent(
    base, headers, school_id, domain_id, subject, message_id=None,
    template_id=None,
) -> None:
    payload = {
        "school_id": school_id,
        "domain_id": domain_id,
        "subject": subject,
    }
    if message_id:
        payload["message_id"] = message_id
    if template_id:
        payload["template_id"] = template_id
    try:
        r = requests.post(
            f"{base}/cron/mark-sent", headers=headers, timeout=HTTP_TIMEOUT,
            json=payload,
        )
        r.raise_for_status()
    except Exception as e:
        # The email already went out; log loudly but do not fail the run.
        print(f"[github-mailer] WARNING: mark-sent failed for school {school_id}: {e}")


def _mark_failed(base, headers, school_id, error, domain_id=None,
                 smtp_code=None) -> None:
    payload = {"school_id": school_id, "error": error[:500]}
    if domain_id is not None:
        payload["domain_id"] = domain_id
    if smtp_code is not None:
        payload["smtp_code"] = smtp_code
    try:
        r = requests.post(
            f"{base}/cron/mark-failed", headers=headers, timeout=HTTP_TIMEOUT,
            json=payload,
        )
        r.raise_for_status()
    except Exception as e:
        print(f"[github-mailer] WARNING: mark-failed failed for school {school_id}: {e}")


if __name__ == "__main__":
    sys.exit(main())
