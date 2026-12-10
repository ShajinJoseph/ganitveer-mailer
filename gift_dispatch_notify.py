#!/usr/bin/env python3
"""
GanitVeer Season 1 Gift Dispatch Notification - Registrant Outreach

Fetches the confirmed registrants of RESULTS_SEASON (default 1) from the admin
API and sends each one a one-time WhatsApp message and an email letting them
know their child's Season 1 participation gift is being packed.

Sends are made directly from the runner (Pattern B) - no monorepo endpoint
involved. WhatsApp uses the approved Meta template season1_gift_packing_update
(en), which takes exactly two body variables: parent_name then child_name.
Email is sent via ZeptoMail REST API.

SEND_CHANNELS selects the channels: "both" (default) sends WhatsApp + email;
"whatsapp" sends WhatsApp only and never touches the email leg.

Run via GitHub Actions workflow_dispatch only. Never schedule this - it is a
one-shot update fired manually while Season 1 gifts are being packed.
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
# no ?season= is given, so without this a run after Season 2 opened would send
# the Season 1 gift update to Season 2 registrants.
RESULTS_SEASON  = os.environ.get("RESULTS_SEASON", "1").strip()
# Which channels to send on: "both" (default) or "whatsapp". "whatsapp" exists
# for parity with results_outreach.py and for a possible WhatsApp-only resend;
# in that mode the email leg is never called, counted or logged.
SEND_CHANNELS   = os.environ.get("SEND_CHANNELS", "both").strip().lower()

RECIPIENTS_PATH = "/api/admin/practice/notify-recipients"

WA_API_URL    = f"https://graph.facebook.com/v25.0/{WA_PHONE_ID}/messages"
ZEPTO_API_URL = "https://api.zeptomail.in/v1.1/email"

REQUEST_TIMEOUT = 15

# Approved Meta template. Only the name, language and the two ordered body
# values are passed to the API; Meta already holds the approved wording.
WA_TEMPLATE_NAME = "season1_gift_packing_update"
WA_TEMPLATE_LANG = "en"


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
    numbers, and fall back to the last 10 digits.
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

def send_whatsapp(phone: str, parent_name: str, child_name: str) -> bool:
    """
    Send gift packing update via WhatsApp template season1_gift_packing_update.

    Template body (exactly 2 body values, in this order):
      {{1}} parent_name   - full name as registered
      {{2}} child_name    - full name as registered
    """
    number = normalise_phone(phone)
    payload = {
        "messaging_product": "whatsapp",
        "to": number,
        "type": "template",
        "template": {
            "name": WA_TEMPLATE_NAME,
            "language": {"code": WA_TEMPLATE_LANG},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": parent_name},
                        {"type": "text", "text": child_name},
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


def send_email(email: str, parent_first: str, child_name: str) -> bool:
    """Send gift packing update email via ZeptoMail REST API."""
    html_body = f"""
<div style="font-family: Inter, Arial, sans-serif; max-width: 600px; margin: 0 auto; color: #111827;">
  <h1 style="color: #1B4FD8; font-size: 24px; margin-bottom: 24px;">GanitVeer</h1>
  <p style="font-size: 16px; line-height: 1.6;">Hello {parent_first},</p>
  <p style="font-size: 16px; line-height: 1.6;">
    This is an update on {child_name}'s GanitVeer Season 1 participation gift.
    It is currently being packed and will be shipped in small batches. Once it
    ships, the shipping details will be sent to you on WhatsApp and by email.
  </p>
  <p style="font-size: 16px; line-height: 1.6;">
    GanitVeer: India's Mathematics Championship for Young Minds
  </p>
</div>
"""
    payload = {
        "from": {"address": ZEPTO_FROM, "name": ZEPTO_NAME},
        "to": [{"email_address": {"address": email, "name": parent_first}}],
        "subject": f"Update on {child_name}'s GanitVeer Season 1 gift",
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
        f"GanitVeer Season {RESULTS_SEASON} Gift Dispatch Notification "
        f"({channel_label}) - fetching recipients..."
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

        # First names for logs only - this repo is public so full names must
        # not appear in Actions logs.
        parent_first = parent_name.split()[0] if parent_name else ""
        child_first  = child_name.split()[0] if child_name else ""
        label = f"{roll_number or 'no-roll'} - {child_first or 'unknown'} ({parent_first or 'unknown'})"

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
            wa_ok = send_whatsapp(phone, parent_name, child_name)
            wa_sent += 1 if wa_ok else 0
            wa_failed += 0 if wa_ok else 1
        else:
            wa_ok = False
            wa_skipped += 1
            print("  WhatsApp SKIP -> no phone number")

        if send_email_enabled:
            if email:
                em_ok = send_email(email, parent_first, child_name)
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

    # Fail the Action if EITHER channel had a real failure. A record with no
    # contact info at all (or no phone in whatsapp-only mode) is also fatal.
    if wa_failed or em_failed or skipped:
        sys.exit(1)


if __name__ == "__main__":
    main()
