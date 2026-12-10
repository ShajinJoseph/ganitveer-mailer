#!/usr/bin/env python3
"""
Manual WhatsApp test send — DIAGNOSTIC ONLY, sends a real message.

Reads TEST_PHONE_NUMBERS (comma-separated), sends the approved
`results_published_v3` (en) template to each one through the SAME function the
production Season 1 results blast uses (`results_outreach.send_whatsapp`), and
prints the raw Meta Cloud API response for every number: HTTP status, message
id on success, or error code + message on failure.

Why: the Dec 5-6 results runs logged `WhatsApp OK` for all 275 sends but nobody
confirmed receiving one. A 200 only means Meta ACCEPTED the message; delivery
is reported asynchronously. This script proves what Meta actually returns for a
number we control, with nothing swallowed or reimplemented.

Run only from the "WhatsApp Test Send (manual)" workflow. Never schedule it.
"""

import os
import sys

from results_outreach import mask_phone, normalise_phone, send_whatsapp


def fail(message: str):
    print(f"FATAL: {message}")
    raise SystemExit(1)


def parse_numbers(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def main():
    if not os.environ.get("WHATSAPP_ACCESS_TOKEN"):
        fail("WHATSAPP_ACCESS_TOKEN is not set.")
    if not os.environ.get("WHATSAPP_PHONE_NUMBER_ID"):
        fail("WHATSAPP_PHONE_NUMBER_ID is not set.")

    raw_numbers = os.environ.get("TEST_PHONE_NUMBERS", "")
    numbers = parse_numbers(raw_numbers)
    if not numbers:
        fail(
            "TEST_PHONE_NUMBERS is empty. Pass one or more comma-separated "
            "numbers, e.g. 919876543210,9876543210."
        )

    print("=" * 64)
    print("WHATSAPP TEST SEND — DIAGNOSTIC ONLY — THIS SENDS A REAL MESSAGE")
    print("Template: results_published_v3 (language en)")
    print(f"Phone number ID: {os.environ['WHATSAPP_PHONE_NUMBER_ID']}")
    print(f"Destinations: {len(numbers)}")
    print("=" * 64)

    failures = 0
    for raw_number in numbers:
        number = normalise_phone(raw_number)
        print(f"\n--- TEST SEND -> {mask_phone(number)} ---")

        if not (len(number) == 12 and number.startswith("91")):
            print(
                f"  INVALID: {raw_number!r} normalised to {len(number)} digits, "
                "not 91XXXXXXXXXX. Skipping (not counted as a Meta attempt)."
            )
            failures += 1
            continue

        print("  Sending real template with test values (parent/child/roll)...")
        ok = send_whatsapp(
            raw_number,
            "GanitVeer Test",
            "Test Child",
            "GV-TEST-0001",
            raw_response=True,
        )
        if ok:
            print("  RESULT: ACCEPTED by Meta (message id above)")
        else:
            print("  RESULT: FAILED (see HTTP status / error code above)")
            failures += 1

    print("\n" + "=" * 64)
    print(f"Test send complete. Accepted: {len(numbers) - failures} | Failed: {failures}")
    print(
        "A 200/wamid means ACCEPTED, not delivered. Check the destination phone's "
        "WhatsApp (including the Unknown/message-requests folder) and Meta's "
        "message status webhook for sent/delivered/read."
    )
    print("=" * 64)

    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
