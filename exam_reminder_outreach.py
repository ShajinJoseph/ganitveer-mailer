#!/usr/bin/env python3
"""
GanitVeer Exam Reminder Blast — Registrant Outreach

Fetches confirmed Season 1 registrants from the admin API, then asks the admin
endpoint to send each one the phase-appropriate exam reminder (WhatsApp + email).

The phase comes from the GitHub Actions `workflow_dispatch` input:

    t1  -> "tomorrow, 29th November"   (28 Nov evening)
    day -> "today"                     (29 Nov morning)
    pre -> "today — starting at 5 PM"  (29 Nov ~4 PM)

The copy, templates and both sends live server-side in
POST /api/exam-reminder-notify, which handles ONE registrant per call. That keeps
each serverless invocation short; the loop and the 8-70s pacing live here, on the
runner, where a long blast is allowed to take as long as it takes.

Run via GitHub Actions workflow_dispatch only.
"""

import os
import sys
import time
import random
import requests

# -- Environment variables (all from GitHub Actions secrets) -----------------
ADMIN_URL = os.environ.get("GV_ADMIN_URL", "").rstrip("/")
CRON_SECRET = os.environ.get("GV_CRON_SECRET", "")
PHASE = os.environ.get("PHASE", "")

RECIPIENTS_PATH = "/api/admin/exam-reminder-recipients"
NOTIFY_PATH = "/api/exam-reminder-notify"

VALID_PHASES = ("t1", "day", "pre")

# The endpoint does both sends for one registrant, so this covers two provider
# calls. It is still far inside the route's own 300s ceiling.
REQUEST_TIMEOUT = 120


# -- Helpers -----------------------------------------------------------------

def random_delay() -> float:
    """Non-uniform delay: 50% short, 30% medium, 20% long (8-70s total)."""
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


def notify_one(registration_id: str) -> bool:
    """
    Ask the admin endpoint to send the current phase to a single registrant.

    Returns True only when the endpoint reports a clean send. Any transport
    failure, non-200, unparseable body, or a response carrying errors is a
    failure and never raises, so one bad registrant cannot abort the blast.
    """
    try:
        resp = requests.post(
            f"{ADMIN_URL}{NOTIFY_PATH}",
            headers={
                "x-cron-secret": CRON_SECRET,
                "Content-Type": "application/json",
            },
            json={"registrationId": registration_id, "phase": PHASE},
            timeout=REQUEST_TIMEOUT,
        )
    except Exception as e:
        print(f"    ERROR: request failed: {e}")
        return False

    if resp.status_code != 200:
        print(f"    ERROR: HTTP {resp.status_code} {resp.text[:200]}")
        return False

    try:
        body = resp.json()
    except Exception:
        print("    ERROR: response was not JSON")
        return False

    sent = body.get("sent", 0)
    errors = body.get("errors", 0)
    if sent == 1 and not errors:
        return True

    print(f"    ERROR: endpoint reported sent={sent} errors={errors}")
    return False


# -- Main --------------------------------------------------------------------

def main():
    # Validate configuration up front so a misconfigured run fails before it
    # reads — let alone sends to — anyone.
    if not ADMIN_URL:
        fail("GV_ADMIN_URL is not set.")
    if not CRON_SECRET:
        fail("GV_CRON_SECRET is not set.")
    if PHASE not in VALID_PHASES:
        fail(
            f"PHASE must be one of {', '.join(VALID_PHASES)}; got {PHASE!r}."
        )

    print(f"GanitVeer Exam Reminder Blast — phase '{PHASE}' — fetching recipients...")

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
    registrations = data["registrations"]
    total = data["total"]

    print(f"Total recipients: {total}")
    print("-" * 50)

    sent_count = 0
    failed = 0
    skipped = 0

    for i, reg in enumerate(registrations, 1):
        parent_name = reg.get("parent_name", "")
        child_name = reg.get("child_name", "")
        roll_number = reg.get("roll_number") or ""
        registration_id = reg.get("id", "")

        # First names only, matching the other outreach scripts: this repo is
        # public, so Actions logs are public, and full names do not belong in
        # them. The id is logged only on failure, where it is needed to retry.
        parent_first = parent_name.split()[0] if parent_name else ""
        child_first = child_name.split()[0] if child_name else ""
        label = f"{roll_number or 'no-roll'} — {child_first or 'unknown'} ({parent_first or 'unknown'})"

        if not registration_id:
            skipped += 1
            failed += 1
            print(f"\n[{i}/{total}] SKIPPED: record has no id ({label})")
            continue

        print(f"\n[{i}/{total}] {label} ...")

        if notify_one(registration_id):
            sent_count += 1
            print(f"  OK   {label}")
        else:
            failed += 1
            print(f"  FAIL {label} [id {registration_id}]")

        if i < total:
            delay = random_delay()
            print(f"  Waiting {delay:.1f}s...")
            time.sleep(delay)

    print("\n" + "=" * 50)
    print(
        f"Done (phase {PHASE}). Sent: {sent_count} | Errors: {failed} | "
        f"Skipped: {skipped} | Total: {total}"
    )

    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
