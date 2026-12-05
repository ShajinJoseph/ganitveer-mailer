#!/usr/bin/env python3
"""
GanitVeer Season 1 Results Notification — Registrant Outreach

Fetches confirmed Season 1 registrants from the admin API and sends each one
a WhatsApp message and an email notifying them that results are live.

Sends are made directly from the runner (Pattern B) — no monorepo endpoint
involved. WhatsApp uses the approved Meta template results_published_v3 (en).
Email is sent via ZeptoMail REST API.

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
    """Return phone as 91XXXXXXXXXX (Indian mobile, 12 digits)."""
    digits = "".join(c for c in phone if c.isdigit())
    if len(digits) == 10:
        return "91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return digits
    return digits


# -- Senders -----------------------------------------------------------------

def send_whatsapp(phone: str, parent_name: str, child_name: str, roll_number: str) -> bool:
    """
    Send results notification via WhatsApp template results_published_v3 (en).

    Template body (3 parameters):
      {{1}} parent_name   — full name as registered
      {{2}} child_name    — full name as registered
      {{3}} roll_number   — e.g. GV01-0001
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
        if resp.status_code in (200, 201):
            print(f"  WhatsApp OK  -> {mask_phone(number)}")
            return True
        else:
            print(f"  WhatsApp FAIL -> {mask_phone(number)}: {resp.status_code} {resp.text[:200]}")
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
            print(f"  Email FAIL   -> {mask_email(email)}: {resp.status_code} {resp.text[:200]}")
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
    if not ZEPTO_TOKEN:
        fail("ZEPTO_API_TOKEN is not set.")
    if not ZEPTO_FROM:
        fail("ZEPTO_FROM_ADDRESS is not set.")
    if not ZEPTO_NAME:
        fail("ZEPTO_FROM_NAME is not set.")

    print("GanitVeer Season 1 Results Notification — fetching recipients...")

    try:
        resp = requests.get(
            f"{ADMIN_URL}{RECIPIENTS_PATH}",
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

        if not phone and not email:
            skipped += 1
            failed  += 1
            print(f"\n[{i}/{total}] SKIPPED: no contact info ({label})")
            continue

        print(f"\n[{i}/{total}] {label} ...")

        wa_ok = send_whatsapp(phone, parent_name, child_name, roll_number) if phone else False
        em_ok = send_email(email, parent_first, child_first, roll_number) if email else False

        if wa_ok or em_ok:
            sent_count += 1
        else:
            failed += 1
            print(f"  FAIL both channels [{label}]")

        if i < total:
            delay = random_delay()
            print(f"  Waiting {delay:.1f}s...")
            time.sleep(delay)

    print("\n" + "=" * 50)
    print(
        f"Done. Sent: {sent_count} | Errors: {failed} | "
        f"Skipped: {skipped} | Total: {total}"
    )

    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
