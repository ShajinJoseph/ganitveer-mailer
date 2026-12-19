#!/usr/bin/env python3
"""
GanitVeer Zoho Mail Bounce Parser

Sweeps the nine GanitVeer Zoho Mail mailboxes for bounce / delivery-failure
notifications, extracts the address that actually failed, classifies the bounce
as hard (5xx / unparseable) or soft (4xx temporary) from the SMTP status code in
the bounce body, and reports it to the Railway mailer DB via
POST /api/gv-mailer/cron/mark-bounced. Hard bounces are terminal; soft bounces
are retried by the mailer after a configurable number of days.

Flow per account:
  1. Read the mailbox's persisted high-water mark from
     GET {RAILWAY_API_URL}/api/gv-mailer/cron/mailbox-sweeps and compute
     since = max(last_swept_at - 1 day overlap, now - BOUNCE_LOOKBACK_DAYS).
  2. POST https://accounts.zoho.in/oauth/v2/token   -> access_token (refresh grant)
  3. GET  https://mail.zoho.in/api/accounts         -> accountId (first result)
  4. GET  .../messages/search?searchKey=<key>&receivedTime=<epoch ms>
     -> candidate messages newer than `since` (five Zoho-syntax keys, each
        widened with inclspamtrash:true so a bounce filed to Spam/Trash is
        still picked up; results are also filtered client-side on each
        message's own received timestamp)
  5. GET  .../messages/{id}/content                 -> raw MIME / bounce body
     (only for candidates newer than `since`)
  6. regex the body for the failed recipient address
  7. After a mailbox scan completes without error, advance its cursor with
     POST {RAILWAY_API_URL}/api/gv-mailer/cron/mailbox-sweeps.

The DB side is the same Railway app github_mailer.py talks to, reached the same
way, with the same base path and header:

    {RAILWAY_API_URL}/api/gv-mailer/cron/mark-bounced    (X-Cron-Secret header)

That route returns 404 with {"error": "school not found"} for addresses that are
not in gv_schools; that is reported as "not_in_db", not as a missing endpoint.
A 404 whose body does not say "not found" is treated as "not deployed", logged
once per address, and the run continues. Nothing in here raises: one bad
account, one bad message or one bad address must never abort the sweep.

Zoho OAuth/search/content plumbing lives in zoho_mail.py so the reply-detection
sweeper can share it; this file keeps the bounce-specific search keys and
address extraction.

This repo is public, so Actions logs are public. Addresses are masked
(pr****@school.edu.in) in everything printed, exactly as github_mailer.py does.

Env vars:
  ZOHO_CLIENT_ID_OUTREACH  / ZOHO_CLIENT_SECRET_OUTREACH  / ZOHO_REFRESH_TOKEN_OUTREACH
      -> ganitveer@ganitveeroutreach.in
  ZOHO_CLIENT_ID_REACH     / ZOHO_CLIENT_SECRET_REACH     / ZOHO_REFRESH_TOKEN_REACH
      -> ganitveer@ganitveerreach.in
  ZOHO_CLIENT_ID_KITS      / ZOHO_CLIENT_SECRET_KITS      / ZOHO_REFRESH_TOKEN_KITS
      -> ganitveer@getsomekits.com
  BOUNCE_LOOKBACK_DAYS (default 7) - safety-net lookback floor
  RAILWAY_API_URL, CRON_SECRET

Exits 1 only when every account fails to authenticate.
"""

import os
import re
import sys
from datetime import datetime, timedelta, timezone

import requests

import zoho_mail
from zoho_mail import (
    HTTP_TIMEOUT,
    MAX_SEARCH_PAGES,
    SEARCH_LIMIT,
    ZOHO_API_BASES,
    ZOHO_TOKEN_URL,
)

DEFAULT_LOOKBACK_DAYS = 7
CURSOR_OVERLAP = timedelta(days=1)

# The mailer boxes, in the order the credentials appear in the brief.
ACCOUNTS = [
    {
        "label": "outreach",
        "mailbox": "ganitveer@ganitveeroutreach.in",
        "client_id": "ZOHO_CLIENT_ID_OUTREACH",
        "client_secret": "ZOHO_CLIENT_SECRET_OUTREACH",
        "refresh_token": "ZOHO_REFRESH_TOKEN_OUTREACH",
    },
    {
        "label": "reach",
        "mailbox": "ganitveer@ganitveerreach.in",
        "client_id": "ZOHO_CLIENT_ID_REACH",
        "client_secret": "ZOHO_CLIENT_SECRET_REACH",
        "refresh_token": "ZOHO_REFRESH_TOKEN_REACH",
    },
    {
        "label": "kits",
        "mailbox": "ganitveer@getsomekits.com",
        "client_id": "ZOHO_CLIENT_ID_KITS",
        "client_secret": "ZOHO_CLIENT_SECRET_KITS",
        "refresh_token": "ZOHO_REFRESH_TOKEN_KITS",
    },
    {
        "label": "champs",
        "mailbox": "ganitveer@ganitveerchamps.in",
        "client_id": "ZOHO_CLIENT_ID_CHAMPS",
        "client_secret": "ZOHO_CLIENT_SECRET_CHAMPS",
        "refresh_token": "ZOHO_REFRESH_TOKEN_CHAMPS",
    },
    {
        "label": "connect",
        "mailbox": "ganitveer@ganitveerconnect.in",
        "client_id": "ZOHO_CLIENT_ID_CONNECT",
        "client_secret": "ZOHO_CLIENT_SECRET_CONNECT",
        "refresh_token": "ZOHO_REFRESH_TOKEN_CONNECT",
    },
    {
        "label": "info",
        "mailbox": "ganitveer@ganitveerinfo.in",
        "client_id": "ZOHO_CLIENT_ID_INFO",
        "client_secret": "ZOHO_CLIENT_SECRET_INFO",
        "refresh_token": "ZOHO_REFRESH_TOKEN_INFO",
    },
    {
        "label": "learn",
        "mailbox": "ganitveer@ganitveerlearn.in",
        "client_id": "ZOHO_CLIENT_ID_LEARN",
        "client_secret": "ZOHO_CLIENT_SECRET_LEARN",
        "refresh_token": "ZOHO_REFRESH_TOKEN_LEARN",
    },
    {
        "label": "notify",
        "mailbox": "ganitveer@ganitveernotify.in",
        "client_id": "ZOHO_CLIENT_ID_NOTIFY",
        "client_secret": "ZOHO_CLIENT_SECRET_NOTIFY",
        "refresh_token": "ZOHO_REFRESH_TOKEN_NOTIFY",
    },
    {
        "label": "zone",
        "mailbox": "ganitveer@ganitveerzone.in",
        "client_id": "ZOHO_CLIENT_ID_ZONE",
        "client_secret": "ZOHO_CLIENT_SECRET_ZONE",
        "refresh_token": "ZOHO_REFRESH_TOKEN_ZONE",
    },
]

# searchKey is not free text: Zoho requires its "parameter:value" search syntax,
# and a bare word comes back as HTTP 400 "Invalid search query". "sender:" matches
# the From address (bounces come from mailer-daemon@...) and "subject:" matches the
# bounce subject lines ("Mail delivery failed", "Undelivered Mail Returned",
# "Delivery Status Notification (Failure)", ...).
SEARCH_KEYS = [
    "subject:mailer-daemon",
    "subject:delivery",
    "subject:undelivered",
    "sender:mailer-daemon",
    "subject:failure",
]

# Bounces are frequently filed to Spam, and a search skips Spam/Trash by default.
# There is no includeTrash query parameter on this endpoint - it accepts only
# searchKey, receivedTime, start, limit and includeto. The switch is the search
# syntax parameter inclspamtrash:true, which is chained onto the key with "::"
# (AND) and lives inside the searchKey value.
INCLUDE_SPAM_TRASH = "::inclspamtrash:true"

# Our own sender / return-path domains. Anything on these is never a real
# failure, so it is dropped before anything is reported to the DB.
OUR_DOMAINS = {
    "ganitveeroutreach.in",
    "ganitveerreach.in",
    "getsomekits.com",
    "ganitveer.com",
    "ganitveerchamps.in",
    "ganitveerconnect.in",
    "ganitveerinfo.in",
    "ganitveerlearn.in",
    "ganitveernotify.in",
    "ganitveerzone.in",
}

# Local parts that are the bounce machinery itself, never a failed recipient.
NON_RECIPIENT_LOCALS = {
    "mailer-daemon",
    "mailerdaemon",
    "postmaster",
    "no-reply",
    "noreply",
    "donotreply",
}

# -- Bounce-body patterns ----------------------------------------------------

BOUNCE_PATTERNS = [
    (r"Final-Recipient:.*?([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})",
     re.IGNORECASE | re.DOTALL),
    (r"failed:?\s*<?([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})>?",
     re.IGNORECASE),
    (r"<([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})>:\s*\n.*?550",
     re.IGNORECASE | re.DOTALL),
    (r"X-Failed-Recipients:\s*([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})",
     re.IGNORECASE),
]

# Two more very common real-world shapes where the address sits on its own line
# with no "Final-Recipient:"/"failed:" prefix in front of it, so none of the five
# patterns above reach it:
#   Gmail: "Delivery to the following recipient failed permanently:\n\n  <addr>"
#   Zoho:  "Your message to <addr> wasn't delivered."
EXTRA_PATTERNS = [
    (r"failed\s+permanently\s*:\s*([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})",
     re.IGNORECASE | re.DOTALL),
    (r"to\s+([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})\s+"
     r"(?:wasn'?t|was\s+not|is\s+not|has\s+not\s+been)\s+(?:delivered|accepted)",
     re.IGNORECASE | re.DOTALL),
    (r"(?:wasn'?t|was\s+not)\s+delivered\s+to\s+([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})",
     re.IGNORECASE | re.DOTALL),
]

# Fallback sweep: the generic address regex, but only on lines that actually
# carry an SMTP failure code, so ordinary addresses quoted elsewhere in the
# bounce body are not mistaken for failed recipients.
GENERAL_EMAIL_RE = re.compile(r"([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})")
SMTP_FAILURE_CODES = ("550", "551", "552", "553", "421")

# -- Bounce classification (hard vs soft) ------------------------------------
#
# RFC 3463 enhanced status codes ("5.1.1", "4.4.2") and classic 3-digit SMTP
# reply codes ("550", "421") both share the same first digit rule: 4xx = a
# temporary failure (soft bounce -> retry later), 5xx = a permanent failure
# (hard bounce -> terminal). We prefer the enhanced code when present, then the
# first 3-digit code in a diagnostic-looking line, then any line. Anything we
# cannot parse defaults to 'hard' so a permanent failure is never retried.
MAX_BOUNCE_REASON_LENGTH = 500

ENHANCED_STATUS_RE = re.compile(r"(?<![\d.])([45])\.(\d{1,3})\.(\d{1,3})(?![\d.])")
SMTP_STATUS_CODE_RE = re.compile(r"(?<![\d.])([45]\d{2})(?![\d.])")
_BOUNCE_HINT_WORDS = (
    "smtp", "status", "diagnostic", "error", "fail", "reject", "unavailable",
    "temporary", "permanent", "delivery", "deliver", "deferred", "host",
    "remote", "mailbox", "recipient", "does not exist", "unknown", "blocked",
    "timed out", "timeout", "quota", "spam", "policy",
)


def extract_smtp_status_code(content: str):
    """Best-effort SMTP status code from a bounce body (e.g. '5.1.1', '550').

    Prefers an RFC 3463 enhanced code, then a 3-digit code on a line that looks
    like SMTP/delivery diagnostics, then any 3-digit 4xx/5xx code. Returns None
    when nothing parseable is present."""
    if not content:
        return None
    enhanced = ENHANCED_STATUS_RE.search(content)
    if enhanced:
        return enhanced.group(0)
    lines = content.splitlines()
    for line in lines:
        lowered = line.lower()
        if any(word in lowered for word in _BOUNCE_HINT_WORDS):
            match = SMTP_STATUS_CODE_RE.search(line)
            if match:
                return match.group(1)
    for line in lines:
        lowered = line.lower()
        # Skip obvious header/date lines so years/IDs are not read as codes.
        if lowered.startswith(("date:", "message-id:", "received:", "boundary=")):
            continue
        match = SMTP_STATUS_CODE_RE.search(line)
        if match:
            return match.group(1)
    return None


def _reason_for_code(content: str, code: str) -> str:
    for line in content.splitlines():
        if code in line:
            line = re.sub(r"\s+", " ", line).strip()
            if line:
                return line[:MAX_BOUNCE_REASON_LENGTH]
    return ""


def classify_bounce(content: str) -> dict:
    """Classify one bounce body as {'bounce_type': 'soft'|'hard', 'bounce_reason': str}.

    A 4xx enhanced/SMTP status is a soft (temporary) bounce; 5xx is hard. An
    unparseable body defaults to hard. The reason is the diagnostic line that
    carried the code (or the first non-empty line when no code was parsed),
    whitespace-collapsed and capped at MAX_BOUNCE_REASON_LENGTH."""
    if not (content or "").strip():
        return {"bounce_type": "hard", "bounce_reason": ""}
    code = extract_smtp_status_code(content)
    if code:
        bounce_type = "soft" if code.startswith("4") else "hard"
        reason = _reason_for_code(content, code)
        if not reason:
            # Enhanced code may be normalised across lines; fall back to the
            # first line that carries the 3-digit prefix, then first non-empty.
            three = code.split(".")[0]
            reason = _reason_for_code(content, three)
    else:
        bounce_type = "hard"
        reason = ""
    if not reason:
        for line in content.splitlines():
            cleaned = re.sub(r"\s+", " ", line).strip()
            if cleaned:
                reason = cleaned
                break
    return {
        "bounce_type": bounce_type,
        "bounce_reason": reason[:MAX_BOUNCE_REASON_LENGTH],
    }

# -- DB target, filled in by _load_db_config() -------------------------------

_BASE_URL = ""      # {RAILWAY_API_URL}/api/gv-mailer
_CRON_SECRET = ""


# ===========================================================================
# Small helpers
# ===========================================================================

def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _mask_email(email: str) -> str:
    """Mask an address for public logs: principal@school.edu.in -> pr****@school.edu.in"""
    if "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    masked_local = local[:2] + "****" if len(local) > 2 else "****"
    return f"{masked_local}@{domain}"


def _load_db_config() -> None:
    """
    Same Railway mailer API and cron secret github_mailer.py uses:
    RAILWAY_API_URL + CRON_SECRET, header X-Cron-Secret, base /api/gv-mailer.
    GV_CRON_SECRET (the *other*, admin-app secret) is accepted only as a
    fallback so a misconfigured workflow still has one path to work.
    """
    global _BASE_URL, _CRON_SECRET
    api_url = _env("RAILWAY_API_URL").rstrip("/")
    if api_url:
        _BASE_URL = f"{api_url}/api/gv-mailer"
    _CRON_SECRET = _env("CRON_SECRET") or _env("GV_CRON_SECRET")

    if not _BASE_URL:
        print("WARNING: RAILWAY_API_URL is not set - addresses will be found but NOT marked in the DB")
    elif not _CRON_SECRET:
        print("WARNING: neither CRON_SECRET nor GV_CRON_SECRET is set - addresses will NOT be marked in the DB")


def _load_lookback_days() -> int:
    raw = _env("BOUNCE_LOOKBACK_DAYS")
    if not raw:
        return DEFAULT_LOOKBACK_DAYS
    try:
        days = int(raw)
    except ValueError:
        print(f"WARNING: invalid BOUNCE_LOOKBACK_DAYS={raw!r} - using {DEFAULT_LOOKBACK_DAYS}")
        return DEFAULT_LOOKBACK_DAYS
    if days <= 0:
        print(f"WARNING: BOUNCE_LOOKBACK_DAYS must be positive (got {days}) - using {DEFAULT_LOOKBACK_DAYS}")
        return DEFAULT_LOOKBACK_DAYS
    return days


def _format_cursor_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_sweep_since(last_swept_at, now=None, lookback_days=None):
    """Earliest received time this sweep should search for one mailbox.

    since = max(last_swept_at - 1 day overlap, now - lookback_days).
    The overlap guards against clock skew / late-arriving bounces; the lookback
    floor is a safety net. A mailbox with no cursor (or an unparseable one)
    falls back to the plain lookback window.
    """
    now_dt = zoho_mail.parse_timestamp(now) if now is not None else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    if lookback_days is None:
        lookback_days = _load_lookback_days()
    floor = now_dt - timedelta(days=lookback_days)
    cursor_dt = zoho_mail.parse_timestamp(last_swept_at) if last_swept_at else None
    if cursor_dt is None:
        return floor
    return max(cursor_dt - CURSOR_OVERLAP, floor)


# ===========================================================================
# Zoho Mail plumbing (delegating to shared zoho_mail.py)
# ===========================================================================

def _refresh_access_token(account: dict):
    return zoho_mail.refresh_access_token(account)


def _get_account_id(token: str):
    return zoho_mail.get_account_id(token)


def _search_messages(token: str, account_id: str, base: str, search_key: str,
                     received_since=None):
    full_key = (
        search_key if INCLUDE_SPAM_TRASH in search_key
        else search_key + INCLUDE_SPAM_TRASH
    )
    return zoho_mail.search_messages(
        token,
        account_id,
        base,
        full_key,
        received_since=received_since,
        limit=SEARCH_LIMIT,
        max_pages=MAX_SEARCH_PAGES,
        raise_on_error=True,
    )


def _get_message_content(token: str, account_id: str, message_id: str,
                         folder_id, base: str) -> str:
    return zoho_mail.get_message_content(
        token, account_id, message_id, folder_id, base
    )


# ===========================================================================
# Address extraction
# ===========================================================================

def extract_failed_addresses(content: str):
    """Failed recipient addresses in one bounce body. Returns a set."""
    found = set()
    if not content:
        return found

    for pattern, flags in BOUNCE_PATTERNS + EXTRA_PATTERNS:
        try:
            for match in re.finditer(pattern, content, flags):
                found.add(match.group(1))
        except Exception as e:
            print(f"    WARNING: pattern failed: {e}")

    for line in content.splitlines():
        # X-Failed-Recipients may list several addresses comma-separated, and the
        # pattern above only takes the first, so sweep the whole line too.
        if any(code in line for code in SMTP_FAILURE_CODES) or \
                line.lower().lstrip().startswith("x-failed-recipients:"):
            for match in GENERAL_EMAIL_RE.finditer(line):
                found.add(match.group(1))

    cleaned = set()
    for address in found:
        address = address.strip().strip(".,;:<>()[]\"'").lower()
        if "@" not in address:
            continue
        local, domain = address.split("@", 1)
        if not local or not domain or domain in OUR_DOMAINS:
            continue
        if local in NON_RECIPIENT_LOCALS:
            continue
        cleaned.add(address)
    return cleaned


# ===========================================================================
# DB: mark one address bounced + per-mailbox sweep cursors
# ===========================================================================

def _mark_bounced(email: str, bounce_type: str = "hard",
                  bounce_reason: str = "") -> str:
    """'marked', 'not_in_db' (school absent), 'skipped' (not deployed / no config) or 'failed'. Never raises."""
    if not _BASE_URL or not _CRON_SECRET:
        return "skipped"
    try:
        resp = requests.post(
            f"{_BASE_URL}/cron/mark-bounced",
            headers={"X-Cron-Secret": _CRON_SECRET, "Content-Type": "application/json"},
            json={
                "email": email,
                "bounce_type": "soft" if bounce_type == "soft" else "hard",
                "bounce_reason": bounce_reason or "",
            },
            timeout=HTTP_TIMEOUT,
        )
    except Exception as e:
        print(f"    WARNING: mark-bounced request failed for {_mask_email(email)}: {e}")
        return "failed"

    if resp.status_code == 404:
        try:
            body = resp.json()
            if "school not found" in str(body).lower() or "not found" in str(body).lower():
                return "not_in_db"
        except Exception:
            pass
        print("    mark-bounced endpoint not deployed, skipping")
        return "skipped"
    if resp.status_code >= 400:
        print(f"    WARNING: mark-bounced HTTP {resp.status_code} for {_mask_email(email)}: {resp.text[:160]}")
        return "failed"
    return "marked"


def _load_sweep_cursors() -> dict:
    """GET all per-mailbox cursors: {lowercased mailbox: last_swept_at}.

    Best effort: an old backend without the endpoint (404), a transport error,
    or a malformed response all degrade to an empty map (first-run lookback)."""
    if not _BASE_URL or not _CRON_SECRET:
        return {}
    try:
        resp = requests.get(
            f"{_BASE_URL}/cron/mailbox-sweeps",
            headers={"X-Cron-Secret": _CRON_SECRET},
            timeout=HTTP_TIMEOUT,
        )
    except Exception as e:
        print(f"WARNING: could not load mailbox sweep cursors: {e}")
        return {}
    if resp.status_code == 404:
        print("WARNING: mailbox-sweeps endpoint not deployed - using BOUNCE_LOOKBACK_DAYS window")
        return {}
    if resp.status_code >= 400:
        print(f"WARNING: mailbox-sweeps HTTP {resp.status_code} - using BOUNCE_LOOKBACK_DAYS window")
        return {}
    try:
        body = resp.json()
    except Exception:
        print("WARNING: mailbox-sweeps returned non-JSON - using BOUNCE_LOOKBACK_DAYS window")
        return {}

    if isinstance(body, list):
        rows = body
    elif isinstance(body, dict):
        rows = body.get("sweeps") or body.get("mailboxes") or []
    else:
        rows = []
    if not isinstance(rows, list):
        return {}
    cursors = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        mailbox = str(row.get("mailbox") or "").strip().lower()
        last_swept_at = row.get("last_swept_at")
        if mailbox and last_swept_at:
            cursors[mailbox] = str(last_swept_at)
    return cursors


def _save_sweep_cursor(mailbox: str, last_swept_at: str,
                       last_message_id=None) -> bool:
    """POST one mailbox's advanced cursor. Best effort; False on any failure."""
    if not _BASE_URL or not _CRON_SECRET:
        return False
    payload = {"mailbox": mailbox, "last_swept_at": last_swept_at}
    if last_message_id:
        payload["last_message_id"] = str(last_message_id)
    try:
        resp = requests.post(
            f"{_BASE_URL}/cron/mailbox-sweeps",
            headers={"X-Cron-Secret": _CRON_SECRET, "Content-Type": "application/json"},
            json=payload,
            timeout=HTTP_TIMEOUT,
        )
    except Exception as e:
        print(f"    WARNING: could not save sweep cursor for {mailbox}: {e}")
        return False
    if resp.status_code == 404:
        print("    mailbox-sweeps endpoint not deployed, cursor not saved")
        return False
    if resp.status_code >= 400:
        print(f"    WARNING: mailbox-sweeps HTTP {resp.status_code} for {mailbox}: {resp.text[:160]}")
        return False
    return True


def _latest_message_id(candidates: dict):
    """Message id with the newest parseable received timestamp, if any."""
    best_id = None
    best_dt = None
    for message_id, message in candidates.items():
        dt = zoho_mail.message_received_at(message)
        if best_id is None or (dt is not None and (best_dt is None or dt > best_dt)):
            best_id = message_id
            if dt is not None:
                best_dt = dt
    return best_id


# ===========================================================================
# Main
# ===========================================================================

def main() -> int:
    _load_db_config()
    lookback_days = _load_lookback_days()
    cursors = _load_sweep_cursors()

    print(f"GanitVeer bounce parser - sweeping {len(ACCOUNTS)} Zoho mailboxes")
    print(f"DB target: {_BASE_URL or '(unset)'}/cron/mark-bounced")
    print(f"Lookback safety net: {lookback_days} day(s); known cursors: {len(cursors)}")

    per_account = []
    errors = []
    all_addresses = set()
    # address -> {'bounce_type', 'bounce_reason'}; if one address appears in
    # several bounces, a hard classification wins over a soft one.
    address_bounce_info = {}
    auth_failures = 0
    pending_cursor_updates = []

    for account in ACCOUNTS:
        label = account["label"]
        mailbox = account["mailbox"]
        sweep_started_at = datetime.now(timezone.utc)
        previous_cursor = cursors.get(mailbox.strip().lower())
        since = compute_sweep_since(previous_cursor, sweep_started_at, lookback_days)
        stats = {
            "label": label,
            "mailbox": mailbox,
            "since": _format_cursor_time(since),
            "messages": 0,
            "skipped_old": 0,
            "bounce_messages": 0,
            "addresses": set(),
            "note": "",
        }
        print(f"\n=== {label} ({mailbox}) ===")
        print(f"  window since {stats['since']} "
              f"({'cursor ' + str(previous_cursor) if previous_cursor else 'first run / lookback'})")

        token = _refresh_access_token(account)
        if not token:
            auth_failures += 1
            stats["note"] = "authentication failed"
            errors.append(f"{label}: authentication failed")
            per_account.append(stats)
            continue

        account_id, base = _get_account_id(token)
        if not account_id:
            auth_failures += 1
            stats["note"] = "account lookup failed"
            errors.append(f"{label}: account lookup failed")
            per_account.append(stats)
            continue

        mailbox_ok = True
        try:
            candidates = {}
            for key in SEARCH_KEYS:
                try:
                    found = _search_messages(
                        token, account_id, base, key,
                        received_since=since,
                    )
                except Exception as e:
                    # One failing search key must not lose the others, but the
                    # scan is incomplete so the cursor must not advance.
                    mailbox_ok = False
                    errors.append(f"{label}: search '{key}': {e}")
                    print(f"  WARNING: search '{key}' failed: {e}")
                    continue
                for message in found:
                    # Belt-and-braces: never trust the server-side date filter alone.
                    if not zoho_mail.message_within_window(message, since):
                        stats["skipped_old"] += 1
                        continue
                    message_id = str(message.get("messageId") or message.get("message_id") or "")
                    if message_id and message_id not in candidates:
                        candidates[message_id] = message
            stats["messages"] = len(candidates)

            for message_id, message in candidates.items():
                if not zoho_mail.message_within_window(message, since):
                    stats["skipped_old"] += 1
                    continue
                try:
                    content = _get_message_content(
                        token, account_id, message_id, message.get("folderId"), base
                    )
                    addresses = extract_failed_addresses(content)
                    if addresses:
                        stats["bounce_messages"] += 1
                        stats["addresses"] |= addresses
                        info = classify_bounce(content)
                        for address in addresses:
                            existing = address_bounce_info.get(address)
                            if (
                                existing is None
                                or (
                                    existing["bounce_type"] != "hard"
                                    and info["bounce_type"] == "hard"
                                )
                            ):
                                address_bounce_info[address] = info
                except Exception as e:
                    mailbox_ok = False
                    errors.append(f"{label}: message {message_id}: {e}")
            print(f"  {stats['messages']} candidate message(s) searched, "
                  f"{stats['skipped_old']} old skipped, "
                  f"{stats['bounce_messages']} bounce(s), "
                  f"{len(stats['addresses'])} failed address(es)")
        except Exception as e:
            mailbox_ok = False
            stats["note"] = "scan failed"
            errors.append(f"{label}: scan failed: {e}")
            print(f"  ERROR: scan failed: {e}")

        all_addresses |= stats["addresses"]
        per_account.append(stats)

        # Only advance the cursor for a mailbox whose scan completed cleanly; a
        # mailbox that errored is retried from the same cursor next run.
        if mailbox_ok:
            pending_cursor_updates.append(
                (mailbox, sweep_started_at, _latest_message_id(candidates))
            )
        else:
            print("  cursor NOT advanced - this mailbox will be retried from the same window")

    # -- report every unique failed address to the DB ------------------------
    marked = not_in_db = skipped = failed_marks = 0
    if all_addresses:
        soft_count = sum(
            1 for addr in all_addresses
            if address_bounce_info.get(addr, {}).get("bounce_type") == "soft"
        )
        print(f"\nMarking {len(all_addresses)} unique address(es) as bounced "
              f"({soft_count} soft, {len(all_addresses) - soft_count} hard)...")
        for address in sorted(all_addresses):
            info = address_bounce_info.get(address) or {
                "bounce_type": "hard", "bounce_reason": ""
            }
            result = _mark_bounced(
                address,
                bounce_type=info["bounce_type"],
                bounce_reason=info["bounce_reason"],
            )
            if result == "marked":
                marked += 1
            elif result == "not_in_db":
                not_in_db += 1
            elif result == "skipped":
                skipped += 1
            else:
                failed_marks += 1

    # -- advance high-water marks for successfully scanned mailboxes ---------
    cursors_advanced = 0
    for mailbox, swept_at, last_message_id in pending_cursor_updates:
        if _save_sweep_cursor(
            mailbox, _format_cursor_time(swept_at), last_message_id
        ):
            cursors_advanced += 1

    # -- summary -------------------------------------------------------------
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    for stats in per_account:
        note = f"  [{stats['note']}]" if stats["note"] else ""
        print(f"{stats['label']:<9} {stats['mailbox']:<32} "
              f"since={stats['since']} "
              f"messages={stats['messages']:<4} bounces={stats['bounce_messages']:<4} "
              f"addresses={len(stats['addresses'])}{note}")

    print(f"\nTotal unique failed addresses: {len(all_addresses)}")
    print(f"Marked bounced in DB: {marked} | not in DB: {not_in_db} | "
          f"skipped (endpoint not deployed): {skipped} | failed to mark: {failed_marks}")
    print(f"Mailbox cursors advanced: {cursors_advanced}/{len(pending_cursor_updates)} "
          f"(of {len(ACCOUNTS)} mailbox(es))")

    if errors:
        print("\nErrors encountered:")
        for error in errors:
            print(f"  - {error}")
    else:
        print("\nNo errors encountered.")

    if auth_failures == len(ACCOUNTS):
        print(f"\nFATAL: all {len(ACCOUNTS)} Zoho accounts failed to authenticate")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:  # never die on an unexpected error mid-sweep
        print(f"FATAL: unhandled error: {e}")
        sys.exit(1)
