#!/usr/bin/env python3
"""Check Zoho OAuth credentials for ONE mailbox label, read-only.

This is a manual diagnostic: it refreshes an access token for the requested
label from bounce_parser.ACCOUNTS and verifies it by resolving the Zoho Mail
account id. It never searches messages, classifies bounces/replies, writes to
the production database, or sends email. Exits 0 only when both token refresh
and account-id lookup succeed.
"""

import os
import sys

import zoho_mail
from bounce_parser import ACCOUNTS

DEFAULT_LABEL = "zone"


def find_account(label: str):
    """Return the ACCOUNTS entry matching `label` (case-insensitive), or None."""
    wanted = (label or "").strip().lower()
    for account in ACCOUNTS:
        if account["label"].strip().lower() == wanted:
            return account
    return None


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0].strip():
        raw_label = args[0]
    else:
        raw_label = os.environ.get("MAILBOX_LABEL") or DEFAULT_LABEL
    label = raw_label.strip()

    account = find_account(label)
    if account is None:
        available = ", ".join(a["label"] for a in ACCOUNTS)
        print(f"RESULT: FAIL")
        print(f"  label={label!r} is not in ACCOUNTS (available: {available})")
        return 1

    account_label = account["label"]
    mailbox = account["mailbox"]
    print(f"Zoho auth check for mailbox label '{account_label}' ({mailbox})")
    print(f"  credential env vars: {account['client_id']}, "
          f"{account['client_secret']}, {account['refresh_token']}")

    # Reset diagnostic state in case this process ever ran a prior check.
    zoho_mail.LAST_TOKEN_ERROR = None
    try:
        token = zoho_mail.refresh_access_token(account)
        token_error = getattr(zoho_mail, "LAST_TOKEN_ERROR", None)
    except Exception as e:
        token = None
        token_error = {"stage": "exception", "message": str(e)}
    token_ok = bool(token)

    account_id = None
    base = None
    account_ok = False
    account_error_text = None
    if token_ok:
        try:
            resolved = zoho_mail.get_account_id(token)
        except Exception as e:
            resolved = None
            account_error_text = str(e)
        if isinstance(resolved, tuple):
            account_id = resolved[0] if len(resolved) > 0 else None
            base = resolved[1] if len(resolved) > 1 else None
        else:
            account_id = resolved
        account_ok = bool(account_id)

    print(f"\nMailbox: {mailbox}")
    if token_ok:
        print("Token refresh: PASS")
    else:
        print("Token refresh: FAIL")
        if token_error:
            stage = token_error.get("stage")
            status = token_error.get("http_status")
            if stage:
                detail = f"{stage}" + (f" (HTTP {status})" if status is not None else "")
                print(f"  error detail: {detail}")
            raw_body = token_error.get("raw_body")
            if raw_body is not None:
                print(f"  raw Zoho error body: {raw_body}")
            elif token_error.get("message"):
                print(f"  error: {token_error['message']}")
        else:
            print("  raw Zoho error body: (none returned by token request)")

    if not token_ok:
        print("Account ID lookup: SKIPPED (no access token)")
    elif account_ok:
        suffix = f" via {base}" if base else ""
        print(f"Account ID lookup: PASS (accountId={account_id}{suffix})")
    else:
        print("Account ID lookup: FAIL")
        if account_error_text:
            print(f"  error: {account_error_text}")
        for err in getattr(zoho_mail, "LAST_ACCOUNT_ERRORS", []) or []:
            url = err.get("url", "Zoho accounts API")
            raw_body = err.get("raw_body")
            if raw_body is not None:
                status = err.get("http_status")
                status_text = f" HTTP {status}" if status is not None else ""
                print(f"  raw Zoho error body ({url}{status_text}): {raw_body}")
            elif err.get("error"):
                print(f"  {url}: {err['error']}")

    passed = token_ok and account_ok
    print(f"\nRESULT: {'PASS' if passed else 'FAIL'}")
    print(f"  account_label={account_label}")
    print(f"  mailbox={mailbox}")
    print(f"  token_refresh={'PASS' if token_ok else 'FAIL'}")
    print(f"  account_id_lookup={'PASS' if account_ok else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
