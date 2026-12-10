#!/usr/bin/env python3
"""
GanitVeer Season 1 Results Notification — Registrant Outreach

Fetches the confirmed registrants of RESULTS_SEASON (default 1) from the admin
API and sends each one a WhatsApp message and an email notifying them that
results are live.

Sends are made directly from the runner (Pattern B) — no monorepo endpoint
involved. WhatsApp uses the approved Meta template results_published_v3 (en).
Email is sent via ZeptoMail REST API.

SEND_CHANNELS selects the channels: "both" (default) sends WhatsApp + email;
"whatsapp" sends WhatsApp only and never touches the email leg. The
WhatsApp-only mode exists for the Season 1 catch-up send, where every parent
had already received three duplicate emails while WhatsApp was blocked.

Run via GitHub Actions workflow_dispatch only. Never schedule this — it is a
one-shot blast fired manually after the results lock is opened via SQL.
"""

import os
import sys
import time
import random
import requests

# -- Environment variables (all from GitHub Actions secrets) -----------------
ADMIN_URL       = os.environ.get("GV_ADMIN_URL", "").rstrip("/")
CRON_SECRET     = os.environ.get("GV_CRON_SECRET", "")
WA_TOKEN        = os.environ.get("WHATSAPP_ACCESS_TOKEN", "")
WA_PHONE_ID     = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
ZEPTO_TOKEN     = os.environ.get("ZEPTO_API_TOKEN", "")   # full "Zoho-enczapikey ..." value
ZEPTO_FROM      = os.environ.get("ZEPTO_FROM_ADDRESS", "")
ZEPTO_NAME      = os.environ.get("ZEPTO_FROM_NAME", "")
# Pin the cohort. The recipients endpoint falls back to the ACTIVE season when
# no ?season= is given, so without this a re-run after Season 2 opened would
# send "Season 1 results are live" to Season 2 registrants.
RESULTS_SEASON  = os.environ.get("RESULTS_SEASON", "1").strip()
# Which channels to send on: "both" (default, unchanged) or "whatsapp".
# "whatsapp" exists because the Season 1 blast already emailed every parent
# three times while WhatsApp was blocked by an unpaid WABA balance; re-running
# the full workflow would send a 4th duplicate email just to reach them on
# WhatsApp. In "whatsapp" mode the email leg is never called, never counted and
# never logged — everything else (pacing, season pin, logging) is identical.
SEND_CHANNELS   = os.environ.get("SEND_CHANNELS", "both").strip().lower()

RECIPIENTS_PATH = "/api/admin/practice/notify-recipients"

WA_API_URL   = f"https://graph.facebook.com/v25.0/{WA_PHONE_ID}/messages"
ZEPTO_API_URL = "https://api.zeptomail.in/v1.1/email"

REQUEST_TIMEOUT = 15


# -- Helpers -----------------------------------------------------------------

def random_delay() -> float:
    """Non-uniform delay: 50% short, 30% medium, 20% long (8-70 s total)."""
    r = random.random()
    if r < 0.5:
        return random.uniform(8, 15)
    elif r < 0.8:
        return random.uniform(20, 35)
    else:
        return random.uniform(45, 70)


def fail(message: str):
    """Print a clear fatal message and exit non-zero."""
    print(f"FATAL: {message}")
    raise SystemExit(1)


def mask_phone(phone: str) -> str:
    digits = "".join(c for c in phone if c.isdigit())
    return f"{'*' * (len(digits) - 4)}{digits[-4:]}" if len(digits) >= 4 else "****"


def mask_email(email: str) -> str:
    if "@" not in email:
        return "****"
    local, domain = email.split("@", 1)
    return f"{local[:2]}****@{domain}" if len(local) > 2 else f"****@{domain}"


def normalise_phone(phone: str) -> str:
    """Return phone as 91XXXXXXXXXX (Indian mobile, 12 digits).

    Mirrors the shared monorepo helper (packages/whatsapp/src/index.ts
    toRecipient): accept 12-digit 91..., 11-digit 0..., and bare 10-digit
    numbers, and fall back to the last 10 digits. The previous version left an
    11-digit 0-prefixed number unchanged, which Meta rejects or accepts then
    fails asynchronously.
    """
    digits = "".join(c for c in phone if c.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        return digits
    if len(digits) == 11 and digits.startswith("0"):
        return "91" + digits[1:]
    if len(digits) == 10:
        return "91" + digits
    if len(digits) > 10:
        return "91" + digits[-10:]
    return digits


def redact_phone(text: str, number: str) -> str:
    """Keep Meta's error body, but never echo the full destination number."""
    if not number:
        return text
    text = text.replace(number, mask_phone(number))
    if len(number) > 10:
        text = text.replace(number[-10:], "********" + number[-4:])
    return text


def redact_email(text: str, email: str) -> str:
    """Keep the provider's error body, but not the full recipient address."""
    return text.replace(email, mask_email(email)) if email else text


def meta_response_detail(resp) -> tuple[str | None, str | None, str | None]:
    """Return (message_id, error_code, error_message) from a Cloud API body."""
    try:
        body = resp.json()
    except Exception:
        return None, None, None
    messages = body.get("messages") or []
    if messages:
        return messages[0].get("id"), None, None
    error = body.get("error") or {}
    return None, str(error.get("code") or ""), error.get("message")


# -- Senders -----------------------------------------------------------------

def send_whatsapp(
    phone: str,
    parent_name: str,
    child_name: str,
    roll_number: str,
    *,
    raw_response: bool = False,
) -> bool:
    """
    Send results notification via WhatsApp template results_published_v3 (en).

    Template body (3 body values here):
      {{1}} parent_name   — full name as registered
      {{2}} child_name    — full name as registered
      {{3}} roll_number   — e.g. GV01-0001

    NOTE: the monorepo's shared sender (packages/whatsapp/src/index.ts) sends
    only parent_name + child_name for this template. The live API accepted this
    3-value payload for every send in the Dec 5-6 runs, so the count is not the
    cause of the non-delivery — but see the recon report; confirm the approved
    template's variable count before changing either side.

    `raw_response=True` prints the full (phone-redacted) Meta response. It is
    used only by whatsapp_test_send.py, never by the production blast.
    """
    number = normalise_phone(phone)
    payload = {
        "messaging_product": "whatsapp",
        "to": number,
        "type": "template",
        "template": {
            "name": "results_published_v3",
            "language": {"code": "en"},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": parent_name},
                        {"type": "text", "text": child_name},
                        {"type": "text", "text": roll_number if roll_number else "N/A"},
                    ],
                }
            ],
        },
    }
    try:
        resp = requests.post(
            WA_API_URL,
            headers={
                "Authorization": f"Bearer {WA_TOKEN}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
        message_id, error_code, error_message = meta_response_detail(resp)
        if resp.status_code in (200, 201) and message_id:
            # A wamid is not PII; logging it lets a future status webhook be
            # correlated with this exact send. 200 alone only means "accepted".
            print(f"  WhatsApp OK  -> {mask_phone(number)} (id {message_id})")
            if raw_response:
                print(f"    Meta HTTP {resp.status_code}: {redact_phone(resp.text, number)}")
            return True

        if resp.status_code in (200, 201) and not message_id:
            # 200 without a message id is not a successful send.
            print(
                f"  WhatsApp FAIL -> {mask_phone(number)}: HTTP {resp.status_code} "
                f"with no message id"
            )
        else:
            print(
                f"  WhatsApp FAIL -> {mask_phone(number)}: HTTP {resp.status_code} "
                f"code={error_code or '?'} {error_message or ''}".rstrip()
            )
        print(f"    Meta body: {redact_phone(resp.text[:500], number)}")
        return False
    except Exception as e:
        print(f"  WhatsApp ERROR -> {mask_phone(number)}: {e}")
        return False


def send_email(email: str, parent_first: str, child_first: str, roll_number: str) -> bool:
    """Send results notification email via ZeptoMail REST API."""
    html_body = f"""
<div style="font-family: Inter, Arial, sans-serif; max-width: 600px; margin: 0 auto; color: #111827;">
  <h1 style="color: #1B4FD8; font-size: 24px; margin-bottom: 24px;">GanitVeer</h1>
  <p style="font-size: 16px; line-height: 1.6;">Dear {parent_first},</p>
  <p style="font-size: 16px; line-height: 1.6;">
    GanitVeer Season 1 results are now live. Visit
    <a href="https://ganitveer.com/results" style="color: #1B4FD8;">ganitveer.com/results</a>
    and enter your roll number and {child_first}'s date of birth to view the result,
    download the analysis report and participation certificate.
  </p>
  <p style="font-size: 16px; line-height: 1.6;">
    Roll number: <strong>{roll_number}</strong>
  </p>
  <p style="font-size: 14px; line-height: 1.6; color: #6B7280;">
    For your child's privacy, the result is shown only after verifying the roll number
    and date of birth, so we do not include any scores in this message.
  </p>
</div>
"""
    payload = {
        "from": {"address": ZEPTO_FROM, "name": ZEPTO_NAME},
        "to": [{"email_address": {"address": email, "name": parent_first}}],
        "subject": "GanitVeer Season 1 results are live",
        "htmlbody": html_body,
    }
    try:
        resp = requests.post(
            ZEPTO_API_URL,
            headers={
                "Authorization": ZEPTO_TOKEN,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code in (200, 201):
            print(f"  Email OK     -> {mask_email(email)}")
            return True
        else:
            print(
                f"  Email FAIL   -> {mask_email(email)}: "
                f"{resp.status_code} {redact_email(resp.text[:300], email)}"
            )
            return False
    except Exception as e:
        print(f"  Email ERROR  -> {mask_email(email)}: {e}")
        return False


# -- Main --------------------------------------------------------------------

def main():
    # Validate all required config before touching any recipient data.
    if not ADMIN_URL:
        fail("GV_ADMIN_URL is not set.")
    if not CRON_SECRET:
        fail("GV_CRON_SECRET is not set.")
    if not WA_TOKEN:
        fail("WHATSAPP_ACCESS_TOKEN is not set.")
    if not WA_PHONE_ID:
        fail("WHATSAPP_PHONE_NUMBER_ID is not set.")
    if SEND_CHANNELS not in ("both", "whatsapp"):
        fail(f"SEND_CHANNELS must be 'both' or 'whatsapp'; got {SEND_CHANNELS!r}.")
    send_email_enabled = SEND_CHANNELS == "both"
    if send_email_enabled:
        if not ZEPTO_TOKEN:
            fail("ZEPTO_API_TOKEN is not set.")
        if not ZEPTO_FROM:
            fail("ZEPTO_FROM_ADDRESS is not set.")
        if not ZEPTO_NAME:
            fail("ZEPTO_FROM_NAME is not set.")
    if not RESULTS_SEASON.isdigit() or int(RESULTS_SEASON) < 1:
        fail(f"RESULTS_SEASON must be a positive integer; got {RESULTS_SEASON!r}.")

    channel_label = "WhatsApp only" if not send_email_enabled else "WhatsApp + email"
    print(
        f"GanitVeer Season {RESULTS_SEASON} Results Notification "
        f"({channel_label}) — fetching recipients..."
    )

    try:
        resp = requests.get(
            f"{ADMIN_URL}{RECIPIENTS_PATH}?season={RESULTS_SEASON}",
            headers={"x-cron-secret": CRON_SECRET},
            timeout=30,
        )
    except Exception as e:
        fail(f"Failed to fetch recipients: {e}")

    if resp.status_code != 200:
        print(f"Failed to fetch recipients: {resp.status_code} {resp.text[:200]}")
        raise SystemExit(1)

    data = resp.json()
    registrations = data.get("registrations", [])
    total = data.get("total", len(registrations))

    print(f"Total recipients: {total}")
    print("-" * 50)

    sent_count = 0
    failed     = 0
    skipped    = 0
    wa_sent = wa_failed = wa_skipped = 0
    em_sent = em_failed = em_skipped = 0

    for i, reg in enumerate(registrations, 1):
        parent_name = reg.get("parentName", "")
        child_name  = reg.get("childName", "")
        phone       = reg.get("phone", "")
        email       = reg.get("email", "")
        roll_number = reg.get("rollNumber") or ""

        # First names for logs only — this repo is public so full names must
        # not appear in Actions logs.
        parent_first = parent_name.split()[0] if parent_name else ""
        child_first  = child_name.split()[0] if child_name else ""
        label = f"{roll_number or 'no-roll'} — {child_first or 'unknown'} ({parent_first or 'unknown'})"

        if not phone and (not email or not send_email_enabled):
            # In whatsapp-only mode an email address is not a usable channel, so
            # a record without a phone is unreachable and must fail the run.
            reason = "no contact info" if not phone and not email else "no phone number"
            skipped += 1
            failed  += 1
            print(f"\n[{i}/{total}] SKIPPED: {reason} ({label})")
            continue

        print(f"\n[{i}/{total}] {label} ...")

        if phone:
            wa_ok = send_whatsapp(phone, parent_name, child_name, roll_number)
            wa_sent += 1 if wa_ok else 0
            wa_failed += 0 if wa_ok else 1
        else:
            wa_ok = False
            wa_skipped += 1
            print("  WhatsApp SKIP -> no phone number")

        if send_email_enabled:
            if email:
                em_ok = send_email(email, parent_first, child_first, roll_number)
                em_sent += 1 if em_ok else 0
                em_failed += 0 if em_ok else 1
            else:
                em_ok = False
                em_skipped += 1
                print("  Email SKIP    -> no email address")
        else:
            # WhatsApp-only run: the email leg is not attempted, counted or logged.
            em_ok = False

        if wa_ok or em_ok:
            sent_count += 1
        else:
            failed += 1
            print(
                f"  FAIL both channels [{label}]"
                if send_email_enabled
                else f"  FAIL WhatsApp [{label}]"
            )

        if i < total:
            delay = random_delay()
            print(f"  Waiting {delay:.1f}s...")
            time.sleep(delay)

    print("\n" + "=" * 50)
    reached_label = (
        "Recipients reached on at least one channel"
        if send_email_enabled
        else "Recipients reached on WhatsApp"
    )
    print(f"Done. {reached_label}: {sent_count}/{total}")
    print(
        f"  WhatsApp: sent {wa_sent} | failed {wa_failed} | "
        f"skipped (no phone) {wa_skipped}"
    )
    if send_email_enabled:
        print(
            f"  Email:    sent {em_sent} | failed {em_failed} | "
            f"skipped (no email) {em_skipped}"
        )
    else:
        print("  Email:    not attempted (SEND_CHANNELS=whatsapp)")
    print(f"  Both channels failed: {failed} | No contact info: {skipped}")

    # Fail the Action if EITHER channel had a real failure. Previously only a
    # both-channels failure exited non-zero, so every WhatsApp 4xx/5xx was
    # hidden by a successful email and the run stayed green. A record with no
    # contact info at all is also fatal, as before.
    if wa_failed or em_failed or skipped:
        sys.exit(1)


if __name__ == "__main__":
    main()
