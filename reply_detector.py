#!/usr/bin/env python3
"""
GanitVeer Zoho Mail Reply Detector

Sweeps the nine GanitVeer Zoho Mail mailboxes for genuine replies to school
cold-outreach emails and reports them to the Railway mailer DB via
POST /api/gv-mailer/cron/mark-replied so the school's outreach status becomes
'replied' and the founder can see which schools engaged.

Flow per account:
  1. Read the mailbox's persisted `kind='reply'` high-water mark from
     GET {RAILWAY_API_URL}/api/gv-mailer/cron/mailbox-sweeps?kind=reply and
     compute since = max(last_swept_at - 1 day overlap, now - REPLY_LOOKBACK_DAYS).
  2. Refresh the Zoho OAuth token and resolve the accountId using the shared
     zoho_mail.py helpers.
  3. Search the mailbox window for candidate messages (date-scoped both
     server-side and client-side, exactly like bounce_parser.py).
  4. Skip messages from OUR_DOMAINS and anything that looks like a bounce
     (bounce_parser's subject SEARCH_KEYS / body patterns) so bounces stay the
     bounce sweep's job.
  5. Fetch each remaining candidate's content/headers, extract the
     In-Reply-To/References Message-ID(s) and the message's own From address,
     then POST /cron/mark-replied with message_id (preferred) and/or email.
  6. After a mailbox scan completes without error, advance its `kind='reply'`
     cursor with POST /api/gv-mailer/cron/mailbox-sweeps.

The DB side is the same Railway app github_mailer.py talks to, reached the same
way, with the same base path and header:

    {RAILWAY_API_URL}/api/gv-mailer/cron/mark-replied    (X-Cron-Secret header)

That route returns 404 with {"error": "school not found"} when neither the
Message-ID nor the From address resolves to a known school; that is reported as
"not_in_db", not as a missing endpoint. A 404 whose body does not say "not
found" is treated as "not deployed", logged, and the run continues. Nothing in
here raises: one bad account, one bad message or one bad address must never
abort the sweep.

This repo is public, so Actions logs are public. Addresses are masked
(pr****@school.edu.in) in everything printed, exactly as bounce_parser.py and
github_mailer.py do.

Env vars:
  ZOHO_CLIENT_ID_OUTREACH  / ZOHO_CLIENT_SECRET_OUTREACH  / ZOHO_REFRESH_TOKEN_OUTREACH
      -> ganitveer@ganitveeroutreach.in
  ... (same nine per-mailbox credential sets as bounce_parser.py)
  REPLY_LOOKBACK_DAYS (default 14) - safety-net lookback floor
  RAILWAY_API_URL, CRON_SECRET

Exits 1 only when every account fails to authenticate.
"""

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email import message_from_string
from email.utils import parseaddr

import requests

import bounce_parser
import zoho_mail
from bounce_parser import (
    ACCOUNTS,
    CURSOR_OVERLAP,
    INCLUDE_SPAM_TRASH,
    OUR_DOMAINS,
)
from zoho_mail import HTTP_TIMEOUT, MAX_SEARCH_PAGES, SEARCH_LIMIT

DEFAULT_LOOKBACK_DAYS = 14
CURSOR_KIND = "reply"

# Search key(s) for the reply sweep. Zoho's search API requires its
# "parameter:value" syntax; `in:inbox` scopes to received mail, and the shared
# _search_messages wrapper widens it with inclspamtrash:true just like the
# bounce sweep, so a school reply filed to Spam is still detected.
SEARCH_KEYS = ["in:inbox"]

# Bounce subjects/senders from bounce_parser's existing search keys, used to
# make sure a bounce notification is never double-classified as a reply.
BOUNCE_SUBJECT_KEYWORDS = tuple(
    key.split(":", 1)[1].strip().lower()
    for key in bounce_parser.SEARCH_KEYS
    if key.lower().startswith("subject:") and ":" in key
)
BOUNCE_SENDER_KEYWORDS = tuple(
    key.split(":", 1)[1].strip().lower()
    for key in bounce_parser.SEARCH_KEYS
    if key.lower().startswith("sender:") and ":" in key
)

_MESSAGE_ID_RE = re.compile(r"<[^<>\s]+>")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_BOUNCE_REPLY_SUBJECT_RE = re.compile(r"^\s*(?:re|fw|fwd)\s*:\s*", re.IGNORECASE)
_SUMMARY_FROM_FIELDS = (
    "fromAddress",
    "from_address",
    "from",
    "sender",
    "senderAddress",
    "sender_address",
)
_SUMMARY_SUBJECT_FIELDS = ("subject",)
_SUMMARY_IN_REPLY_TO_FIELDS = ("inReplyTo", "in_reply_to")
_SUMMARY_REFERENCES_FIELDS = ("references",)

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
    return bounce_parser._mask_email(email)


def _load_db_config() -> None:
    """
    Same Railway mailer API and cron secret github_mailer.py uses:
    RAILWAY_API_URL + CRON_SECRET, header X-Cron-Secret, base /api/gv-mailer.
    GV_CRON_SECRET is accepted only as a fallback, matching bounce_parser.py.
    """
    global _BASE_URL, _CRON_SECRET
    api_url = _env("RAILWAY_API_URL").rstrip("/")
    if api_url:
        _BASE_URL = f"{api_url}/api/gv-mailer"
    _CRON_SECRET = _env("CRON_SECRET") or _env("GV_CRON_SECRET")

    if not _BASE_URL:
        print("WARNING: RAILWAY_API_URL is not set - replies will be found but NOT marked in the DB")
    elif not _CRON_SECRET:
        print("WARNING: neither CRON_SECRET nor GV_CRON_SECRET is set - replies will NOT be marked in the DB")


def _load_lookback_days() -> int:
    raw = _env("REPLY_LOOKBACK_DAYS")
    if not raw:
        return DEFAULT_LOOKBACK_DAYS
    try:
        days = int(raw)
    except ValueError:
        print(f"WARNING: invalid REPLY_LOOKBACK_DAYS={raw!r} - using {DEFAULT_LOOKBACK_DAYS}")
        return DEFAULT_LOOKBACK_DAYS
    if days <= 0:
        print(
            f"WARNING: REPLY_LOOKBACK_DAYS must be positive (got {days}) - "
            f"using {DEFAULT_LOOKBACK_DAYS}"
        )
        return DEFAULT_LOOKBACK_DAYS
    return days


def _format_cursor_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_sweep_since(last_swept_at, now=None, lookback_days=None):
    """Earliest received time this sweep should search for one mailbox.

    Same window rule as bounce_parser.compute_sweep_since:
    since = max(last_swept_at - 1 day overlap, now - lookback_days).
    The overlap guards against clock skew / late-arriving replies; the lookback
    floor (REPLY_LOOKBACK_DAYS, default 14) is the safety net. A mailbox with no
    cursor (or an unparseable one) falls back to the plain lookback window.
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
# Header / sender / reply-id extraction
# ===========================================================================

def parse_message_headers(content: str, message=None) -> dict:
    """Extract From / Subject / In-Reply-To / References from one message.

    Tries the stdlib MIME parser first (Zoho's originalmessage response is raw
    MIME), then a folded-header regex fallback for JSON/body-like content, then
    the Zoho list-message summary fields. Returns a dict keyed by lowercase
    header name; values are whitespace-normalized strings.
    """
    headers = {}
    text = content or ""
    if isinstance(text, (bytes, bytearray)):
        try:
            text = text.decode("utf-8", errors="replace")
        except Exception:
            text = str(text)
    if isinstance(text, str) and text:
        try:
            parsed = message_from_string(text)
            for name in ("From", "Subject", "In-Reply-To", "References"):
                value = parsed.get(name)
                if value is not None and str(value).strip():
                    headers[name.lower()] = " ".join(str(value).split())
        except Exception:
            pass
        for name in ("From", "Subject", "In-Reply-To", "References"):
            key = name.lower()
            if key in headers:
                continue
            match = re.search(
                rf"(?im)^{re.escape(name)}\s*:\s*(.*(?:\r?\n[ \t].*)*)",
                text,
            )
            if match and match.group(1).strip():
                headers[key] = " ".join(match.group(1).split())

    if isinstance(message, dict):
        if "from" not in headers:
            for field in _SUMMARY_FROM_FIELDS:
                value = message.get(field)
                if value:
                    headers["from"] = str(value).strip()
                    break
        if "subject" not in headers:
            for field in _SUMMARY_SUBJECT_FIELDS:
                value = message.get(field)
                if value:
                    headers["subject"] = str(value).strip()
                    break
        if "in-reply-to" not in headers:
            for field in _SUMMARY_IN_REPLY_TO_FIELDS:
                value = message.get(field)
                if value:
                    headers["in-reply-to"] = str(value).strip()
                    break
        if "references" not in headers:
            for field in _SUMMARY_REFERENCES_FIELDS:
                value = message.get(field)
                if value:
                    headers["references"] = str(value).strip()
                    break
    return headers


def extract_from_address(headers_or_content, message=None) -> str:
    """Lowercased From address for one message, or '' if it cannot be parsed."""
    if isinstance(headers_or_content, dict):
        raw_from = headers_or_content.get("from", "")
    else:
        headers = parse_message_headers(headers_or_content, message)
        raw_from = headers.get("from", "")
    raw_from = str(raw_from or "").strip()
    if not raw_from:
        return ""
    _, address = parseaddr(raw_from)
    if not address or "@" not in address:
        match = _EMAIL_RE.search(raw_from)
        address = match.group(0) if match else ""
    address = address.strip().strip("<>").lower()
    return address if "@" in address else ""


def extract_message_ids(value) -> list[str]:
    """Every RFC 5322 Message-ID token in a header value, in order."""
    if not value:
        return []
    text = str(value)
    ids = _MESSAGE_ID_RE.findall(text)
    if ids:
        return [item.strip() for item in ids if item.strip()]
    # Tolerate a bare id without angle brackets (some clients omit them).
    for token in text.replace(",", " ").split():
        token = token.strip().strip("<>")
        if "@" in token and not any(ch in token for ch in "()[]"):
            ids.append(f"<{token}>")
    return ids


def extract_reply_message_id(headers) -> str:
    """The outbound Message-ID a reply refers to, if present.

    Prefers In-Reply-To (the direct parent); falls back to the newest id in
    References (RFC 5322 orders References oldest -> newest, so the last id is
    the immediate parent). Returns None when neither header carries an id.
    """
    if not isinstance(headers, dict):
        return None
    in_reply_to = extract_message_ids(headers.get("in-reply-to", ""))
    if in_reply_to:
        return in_reply_to[0]
    references = extract_message_ids(headers.get("references", ""))
    if references:
        return references[-1]
    return None


def _is_own_domain(address: str) -> bool:
    if not address or "@" not in address:
        return False
    domain = address.rsplit("@", 1)[1].strip().lower()
    return domain in {d.strip().lower() for d in OUR_DOMAINS}


def _is_bounce_subject(subject: str) -> bool:
    text = (subject or "").strip().lower()
    if not text:
        return False
    # Strip a leading Re:/Fwd: so "Re: Undelivered..." still matches.
    candidate = _BOUNCE_REPLY_SUBJECT_RE.sub("", text)
    return any(
        keyword in text or keyword in candidate
        for keyword in BOUNCE_SUBJECT_KEYWORDS
    )


def _is_bounce_sender(sender: str) -> bool:
    text = (sender or "").strip().lower()
    if not text:
        return False
    local = text.split("@", 1)[0].strip()
    if local in bounce_parser.NON_RECIPIENT_LOCALS:
        return True
    return any(keyword in text for keyword in BOUNCE_SENDER_KEYWORDS)


def is_bounce_message(subject: str, sender: str, content: str) -> bool:
    """True when this message is a bounce notification, not a human reply."""
    if _is_bounce_subject(subject) or _is_bounce_sender(sender):
        return True
    if content:
        try:
            if bounce_parser.extract_failed_addresses(content):
                return True
        except Exception:
            pass
    return False


# ===========================================================================
# DB: mark one reply + per-mailbox reply sweep cursors
# ===========================================================================

def _mark_replied(message_id=None, email=None) -> str:
    """'marked', 'not_in_db', 'skipped' (not deployed / no config) or 'failed'.
    Never raises."""
    if not _BASE_URL or not _CRON_SECRET:
        return "skipped"
    payload = {}
    if message_id:
        payload["message_id"] = str(message_id)
    if email:
        payload["email"] = str(email)
    if not payload:
        return "skipped"

    label = (
        f"message_id {message_id}" if message_id
        else _mask_email(email or "")
    )
    try:
        resp = requests.post(
            f"{_BASE_URL}/cron/mark-replied",
            headers={"X-Cron-Secret": _CRON_SECRET, "Content-Type": "application/json"},
            json=payload,
            timeout=HTTP_TIMEOUT,
        )
    except Exception as e:
        print(f"    WARNING: mark-replied request failed for {label}: {e}")
        return "failed"

    if resp.status_code == 404:
        try:
            body = resp.json()
            if "school not found" in str(body).lower() or "not found" in str(body).lower():
                return "not_in_db"
        except Exception:
            pass
        print("    mark-replied endpoint not deployed, skipping")
        return "skipped"
    if resp.status_code >= 400:
        print(f"    WARNING: mark-replied HTTP {resp.status_code} for {label}: {resp.text[:160]}")
        return "failed"
    return "marked"


def _load_sweep_cursors() -> dict:
    """GET all per-mailbox reply cursors: {lowercased mailbox: last_swept_at}.

    Best effort: an old backend without the kind field/endpoint (404), a
    transport error, or a malformed response all degrade to an empty map
    (first-run lookback). Rows whose `kind` is not 'reply' (including legacy
    bounce rows that predate the kind column) are ignored."""
    if not _BASE_URL or not _CRON_SECRET:
        return {}
    try:
        resp = requests.get(
            f"{_BASE_URL}/cron/mailbox-sweeps",
            headers={"X-Cron-Secret": _CRON_SECRET},
            params={"kind": CURSOR_KIND},
            timeout=HTTP_TIMEOUT,
        )
    except Exception as e:
        print(f"WARNING: could not load mailbox sweep cursors: {e}")
        return {}
    if resp.status_code == 404:
        print("WARNING: mailbox-sweeps endpoint not deployed - using REPLY_LOOKBACK_DAYS window")
        return {}
    if resp.status_code >= 400:
        print(f"WARNING: mailbox-sweeps HTTP {resp.status_code} - using REPLY_LOOKBACK_DAYS window")
        return {}
    try:
        body = resp.json()
    except Exception:
        print("WARNING: mailbox-sweeps returned non-JSON - using REPLY_LOOKBACK_DAYS window")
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
        row_kind = str(row.get("kind") or "bounce").strip().lower()
        if row_kind != CURSOR_KIND:
            continue
        mailbox = str(row.get("mailbox") or "").strip().lower()
        last_swept_at = row.get("last_swept_at")
        if mailbox and last_swept_at:
            cursors[mailbox] = str(last_swept_at)
    return cursors


def _save_sweep_cursor(mailbox: str, last_swept_at: str,
                       last_message_id=None, kind: str = CURSOR_KIND) -> bool:
    """POST one mailbox's advanced cursor. Best effort; False on any failure."""
    if not _BASE_URL or not _CRON_SECRET:
        return False
    payload = {
        "mailbox": mailbox,
        "kind": kind or CURSOR_KIND,
        "last_swept_at": last_swept_at,
    }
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

    print(f"GanitVeer reply detector - sweeping {len(ACCOUNTS)} Zoho mailboxes")
    print(f"DB target: {_BASE_URL or '(unset)'}/cron/mark-replied")
    print(f"Lookback safety net: {lookback_days} day(s); known reply cursors: {len(cursors)}")

    per_account = []
    errors = []
    reports = []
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
            "excluded_own": 0,
            "excluded_bounce": 0,
            "reply_candidates": 0,
            "unmatchable": 0,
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
                    summary_headers = parse_message_headers("", message)
                    summary_sender = extract_from_address(summary_headers)
                    summary_subject = summary_headers.get("subject", "")
                    if summary_sender and _is_own_domain(summary_sender):
                        stats["excluded_own"] += 1
                        continue
                    if _is_bounce_subject(summary_subject) or _is_bounce_sender(summary_sender):
                        stats["excluded_bounce"] += 1
                        continue

                    content = _get_message_content(
                        token, account_id, message_id, message.get("folderId"), base
                    )
                    headers = parse_message_headers(content, message)
                    sender = extract_from_address(headers)
                    subject = headers.get("subject", "")
                    if sender and _is_own_domain(sender):
                        stats["excluded_own"] += 1
                        continue
                    if is_bounce_message(subject, sender, content):
                        stats["excluded_bounce"] += 1
                        continue

                    reply_message_id = extract_reply_message_id(headers)
                    if not reply_message_id and not sender:
                        stats["unmatchable"] += 1
                        continue
                    stats["reply_candidates"] += 1
                    reports.append({
                        "mailbox": mailbox,
                        "message_id": reply_message_id,
                        "email": sender or None,
                    })
                except Exception as e:
                    mailbox_ok = False
                    errors.append(f"{label}: message {message_id}: {e}")
                    print(f"  WARNING: message {message_id} failed: {e}")

            print(f"  {stats['messages']} candidate message(s) searched, "
                  f"{stats['skipped_old']} old skipped, "
                  f"{stats['excluded_own']} own-domain excluded, "
                  f"{stats['excluded_bounce']} bounce excluded, "
                  f"{stats['reply_candidates']} reply candidate(s)")
        except Exception as e:
            mailbox_ok = False
            stats["note"] = "scan failed"
            errors.append(f"{label}: scan failed: {e}")
            print(f"  ERROR: scan failed: {e}")

        per_account.append(stats)

        # Only advance the cursor for a mailbox whose scan completed cleanly; a
        # mailbox that errored is retried from the same cursor next run.
        if mailbox_ok:
            pending_cursor_updates.append(
                (mailbox, sweep_started_at, _latest_message_id(candidates))
            )
        else:
            print("  cursor NOT advanced - this mailbox will be retried from the same window")

    # -- report every reply candidate to the DB ------------------------------
    marked = not_in_db = skipped = failed_marks = 0
    if reports:
        print(f"\nMarking {len(reports)} reply candidate(s) as replied...")
        for report in reports:
            result = _mark_replied(report["message_id"], report["email"])
            if result == "marked":
                marked += 1
            elif result == "not_in_db":
                not_in_db += 1
            elif result == "skipped":
                skipped += 1
            else:
                failed_marks += 1

    # -- advance reply cursors for successfully scanned mailboxes -------------
    cursors_advanced = 0
    for mailbox, swept_at, last_message_id in pending_cursor_updates:
        if _save_sweep_cursor(
            mailbox, _format_cursor_time(swept_at), last_message_id, kind=CURSOR_KIND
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
              f"messages={stats['messages']:<4} replies={stats['reply_candidates']:<4} "
              f"own={stats['excluded_own']:<3} bounce={stats['excluded_bounce']:<3}{note}")

    print(f"\nTotal reply candidates: {len(reports)}")
    print(f"Marked replied in DB: {marked} | not in DB: {not_in_db} | "
          f"skipped (endpoint not deployed): {skipped} | failed to mark: {failed_marks}")
    print(f"Mailbox reply cursors advanced: {cursors_advanced}/{len(pending_cursor_updates)} "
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
