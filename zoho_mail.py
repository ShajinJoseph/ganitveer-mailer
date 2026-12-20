#!/usr/bin/env python3
"""
Shared Zoho Mail REST helpers for GanitVeer inbox sweepers.

Bounce detection (bounce_parser.py) and reply detection both need the same
Zoho plumbing: OAuth refresh-token exchange, accountId / API-base resolution,
date-windowed message search, and raw message-content fetching. This module owns
that generic plumbing; mailbox-specific search keys and body parsing stay in
the callers.

Everything here is best-effort and logs instead of raising on API/transport
errors, matching bounce_parser.py's "one bad mailbox/message must not abort the
sweep" contract. The one exception is search's per-call return: a failed search
key logs a warning and returns whatever was collected so far.
"""

import os
import re
from datetime import datetime, timezone
from typing import Optional

import requests

HTTP_TIMEOUT = 30

# -- Zoho endpoints ----------------------------------------------------------

ZOHO_TOKEN_URL = "https://accounts.zoho.in/oauth/v2/token"

# GitHub Actions runners are US-based (AWS) and Zoho routes by source IP, so a
# fixed India-DC base can 404 there while a .in host answers 200 from India.
# Try each in order until one answers 200.
ZOHO_API_BASES = [
    "https://mail.zoho.in",
    "https://mail.zoho.com",
    "https://www.mail.zoho.in",
    "https://www.mail.zoho.com",
]

SEARCH_LIMIT = 200      # Zoho caps limit at 200
MAX_SEARCH_PAGES = 5    # bounded pagination; stops early on a short/duplicate page

# Message JSON fields that can carry a received timestamp, in preference order.
_MESSAGE_TIME_FIELDS = (
    "receivedTime",
    "receivedtime",
    "received_time",
    "receivedDate",
    "receiveddate",
    "date",
    "sentTime",
    "senttime",
)

# Zoho's receivedTime is epoch milliseconds. Also accept seconds/microseconds
# and common date strings so callers don't depend on one exact API shape.
_EPOCH_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _auth_headers(token: str) -> dict:
    return {"Authorization": f"Zoho-oauthtoken {token}", "Accept": "application/json"}


def _from_epoch(value: float) -> Optional[datetime]:
    try:
        seconds = float(value)
        if abs(seconds) >= 1e14:
            seconds /= 1_000_000.0   # microseconds
        elif abs(seconds) >= 1e11:
            seconds /= 1_000.0       # milliseconds
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError, TypeError):
        return None


def parse_timestamp(raw) -> Optional[datetime]:
    """Parse a Zoho timestamp (epoch ms/sec or date string) to aware UTC.

    Returns None if the value cannot be interpreted as a time."""
    if raw is None or isinstance(raw, bool):
        return None
    dt: Optional[datetime] = None
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, (int, float)):
        dt = _from_epoch(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if _EPOCH_RE.match(text):
            dt = _from_epoch(float(text))
        else:
            iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
            try:
                dt = datetime.fromisoformat(iso)
            except ValueError:
                for fmt in (
                    "%Y-%m-%d %H:%M:%S",
                    "%d-%b-%Y %H:%M:%S",
                    "%d/%m/%Y %H:%M:%S",
                    "%a, %d %b %Y %H:%M:%S %z",
                    "%a, %d %b %Y %H:%M:%S",
                ):
                    try:
                        dt = datetime.strptime(text, fmt)
                        break
                    except ValueError:
                        continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def message_received_at(message) -> Optional[datetime]:
    """Best-effort received timestamp for one Zoho message dict."""
    if not isinstance(message, dict):
        return None
    for field in _MESSAGE_TIME_FIELDS:
        if field in message:
            parsed = parse_timestamp(message.get(field))
            if parsed is not None:
                return parsed
    return None


def message_within_window(message, since) -> bool:
    """True when `message` is at/after `since` (or has no parseable timestamp).

    The server-side receivedTime parameter is the primary filter; this is the
    belt-and-braces client-side check so an API that ignores or misinterprets
    the parameter can never make us re-scan old mail. A message with no
    timestamp at all is kept rather than silently dropped, so a Zoho response
    shape change cannot hide real bounces/replies.
    """
    if since is None:
        return True
    since_dt = parse_timestamp(since)
    if since_dt is None:
        return True
    received = message_received_at(message)
    if received is None:
        return True
    return received >= since_dt


def _received_time_param(since) -> Optional[int]:
    """epoch-milliseconds value for Zoho's receivedTime search parameter."""
    since_dt = parse_timestamp(since)
    if since_dt is None:
        return None
    return int(since_dt.timestamp() * 1000)


# ===========================================================================
# Zoho Mail: auth, listing, content
# ===========================================================================

# Last failure details from the auth helpers, for diagnostic callers such as
# zoho_auth_check.py. Production sweeps ignore these and keep using the return
# values/log lines, so behavior there is unchanged.
LAST_TOKEN_ERROR = None
LAST_ACCOUNT_ERRORS = []


def refresh_access_token(account: dict):
    """Exchange the stored refresh token for an access token. None on any failure."""
    global LAST_TOKEN_ERROR
    LAST_TOKEN_ERROR = None
    names = (account["client_id"], account["client_secret"], account["refresh_token"])
    values = [_env(n) for n in names]
    missing = [n for n, v in zip(names, values) if not v]
    if missing:
        print(f"  ERROR: missing env var(s): {', '.join(missing)}")
        LAST_TOKEN_ERROR = {
            "stage": "missing_env",
            "message": f"missing env var(s): {', '.join(missing)}",
        }
        return None

    try:
        resp = requests.post(
            ZOHO_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": values[0],
                "client_secret": values[1],
                "refresh_token": values[2],
            },
            timeout=HTTP_TIMEOUT,
        )
    except Exception as e:
        print(f"  ERROR: token request failed: {e}")
        LAST_TOKEN_ERROR = {"stage": "request_error", "message": str(e)}
        return None

    if resp.status_code != 200:
        print(f"  ERROR: token endpoint HTTP {resp.status_code}: {resp.text[:500]}")
        LAST_TOKEN_ERROR = {
            "stage": "http_error",
            "http_status": resp.status_code,
            "raw_body": resp.text,
        }
        return None

    try:
        body = resp.json()
    except Exception:
        print("  ERROR: token response was not JSON")
        LAST_TOKEN_ERROR = {"stage": "non_json", "raw_body": resp.text}
        return None

    token = body.get("access_token")
    if not token:
        print(f"  ERROR: no access_token in response (error={body.get('error', 'unknown')})")
        LAST_TOKEN_ERROR = {
            "stage": "no_access_token",
            "http_status": resp.status_code,
            "raw_body": resp.text,
            "error": body.get("error"),
        }
        return None
    print(f"  Token refreshed OK (scope: {body.get('scope', 'unknown')})")
    return token


def get_account_id(token: str):
    """Try each Zoho Mail API base until one works. Returns (account_id, working_base) or (None, None)."""
    LAST_ACCOUNT_ERRORS.clear()
    for base in ZOHO_API_BASES:
        try:
            resp = requests.get(
                f"{base}/api/accounts",
                headers=_auth_headers(token),
                timeout=HTTP_TIMEOUT,
            )
            if resp.status_code == 200:
                try:
                    accounts = resp.json().get("data") or []
                except Exception:
                    LAST_ACCOUNT_ERRORS.append({
                        "url": f"{base}/api/accounts",
                        "http_status": resp.status_code,
                        "raw_body": resp.text,
                        "error": "response was not valid JSON",
                    })
                    continue
                if not accounts:
                    LAST_ACCOUNT_ERRORS.append({
                        "url": f"{base}/api/accounts",
                        "http_status": resp.status_code,
                        "raw_body": resp.text,
                        "error": "response contained no accounts",
                    })
                    continue
                account_id = accounts[0].get("accountId") or accounts[0].get("account_id")
                if account_id:
                    print(f"  Account resolved via {base} (accountId: {account_id})")
                    return account_id, base
            else:
                print(f"  {base}/api/accounts → HTTP {resp.status_code}")
                LAST_ACCOUNT_ERRORS.append({
                    "url": f"{base}/api/accounts",
                    "http_status": resp.status_code,
                    "raw_body": resp.text,
                })
        except Exception as e:
            print(f"  {base}/api/accounts → error: {e}")
            LAST_ACCOUNT_ERRORS.append({
                "url": f"{base}/api/accounts",
                "error": str(e),
            })
    print("  ERROR: all Zoho Mail API bases failed")
    return None, None


def search_messages(
    token: str,
    account_id: str,
    base: str,
    search_key: str,
    *,
    received_since=None,
    limit: int = SEARCH_LIMIT,
    max_pages: int = MAX_SEARCH_PAGES,
    raise_on_error: bool = False,
):
    """
    Messages matching one searchKey, de-duplicated, best effort.

    When `received_since` is given, every request sends Zoho's receivedTime
    parameter (epoch milliseconds) and results are also filtered client-side on
    each message's own timestamp. That makes search genuinely date-windowed
    even if the server ignores the parameter.

    By default a failing search key is logged and returns whatever was collected
    so far: the other keys still run, and a mailbox with no hits is not an error
    worth aborting on. Set `raise_on_error=True` when the caller needs to know
    the scan was incomplete (e.g. so it does not advance a sweep cursor).
    """
    results = []
    seen = set()
    start = 0
    since_dt = parse_timestamp(received_since) if received_since is not None else None
    received_time = _received_time_param(since_dt)

    def _fail(message: str):
        if raise_on_error:
            raise RuntimeError(message)
        print(f"    WARNING: {message}")

    for _ in range(max_pages):
        params = {
            "searchKey": search_key,
            "limit": limit,
            "start": start,
        }
        if received_time is not None:
            params["receivedTime"] = received_time
        try:
            resp = requests.get(
                f"{base}/api/accounts/{account_id}/messages/search",
                headers=_auth_headers(token),
                params=params,
                timeout=HTTP_TIMEOUT,
            )
        except Exception as e:
            _fail(f"search '{search_key}' failed: {e}")
            break

        if resp.status_code != 200:
            _fail(f"search '{search_key}' HTTP {resp.status_code}: {resp.text[:160]}")
            break

        try:
            data = resp.json().get("data") or []
        except Exception:
            _fail(f"search '{search_key}' returned non-JSON")
            break

        if not isinstance(data, list):
            _fail(f"search '{search_key}' data was not a list")
            break

        fresh = 0
        for message in data:
            if not isinstance(message, dict):
                continue
            message_id = str(message.get("messageId") or message.get("message_id") or "")
            if not message_id or message_id in seen:
                continue
            if not message_within_window(message, since_dt):
                continue
            seen.add(message_id)
            results.append(message)
            fresh += 1

        # Stop on a short page, or when the server ignored `start` and repeated
        # the same page - either way there is nothing new to fetch.
        if len(data) < limit or fresh == 0:
            break
        start += len(data)

    return results


def _dig_content(node, depth: int = 0) -> str:
    """Pull the first non-empty body string out of a Zoho JSON envelope."""
    if depth > 6:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        for key in ("content", "originalMessage", "originalmessage", "body", "message"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                return value
        for key in ("data", "messages", "message"):
            if key in node:
                text = _dig_content(node[key], depth + 1)
                if text:
                    return text
    if isinstance(node, list):
        for item in node:
            text = _dig_content(item, depth + 1)
            if text:
                return text
    return ""


def _response_text(resp) -> str:
    """Raw message body from a content response, whether JSON-wrapped or plain."""
    if "json" in (resp.headers.get("Content-Type") or "").lower():
        try:
            return _dig_content(resp.json()) or ""
        except Exception:
            return resp.text or ""
    return resp.text or ""


def get_message_content(token: str, account_id: str, message_id: str, folder_id, base: str) -> str:
    """
    Body for one message, trying the plausible Zoho shapes in turn:
    folder-scoped content, the documented content path, then raw MIME. The
    first non-empty body wins; an unavailable shape is not an error.
    """
    urls = []
    if folder_id:
        urls.append(f"{base}/api/accounts/{account_id}/folders/{folder_id}/messages/{message_id}/content")
    urls.append(f"{base}/api/accounts/{account_id}/messages/{message_id}/content")
    urls.append(f"{base}/api/accounts/{account_id}/messages/{message_id}/originalmessage")

    for url in urls:
        try:
            resp = requests.get(url, headers=_auth_headers(token), timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"    WARNING: content fetch failed for {message_id}: {e}")
            continue
        if resp.status_code != 200:
            continue
        text = _response_text(resp)
        if text and text.strip():
            return text
    return ""
