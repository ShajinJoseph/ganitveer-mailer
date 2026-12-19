"""
GanitVeer Domain Health Check
Sends 1 test email from each enabled sender domain to TEST_EMAIL, checks
SPF/DKIM/DMARC DNS records for each domain, and posts the results to the
Railway backend (POST /api/gv-mailer/cron/domain-health-results) so the admin
dashboard can show deliverability diagnostics per sender domain.
Called by GitHub Actions domain-health-check.yml.

DNS checks are domain-level (not campaign-specific): the same DNS records
apply to every campaign that sends from the domain. They are diagnostic: a
missing/warn DNS record is reported in the results and workflow summary but
does not by itself fail the workflow. The workflow exits non-zero when the
SMTP test fails or when recording the results in the backend fails.

Env:
  RAILWAY_API_URL, CRON_SECRET, TEST_EMAIL (required)
  DKIM_SELECTORS (optional comma-separated selector list; default
                  zoho,zmail,zoho2,default)
"""

import os
import re
import sys
import time
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timezone

import requests

DEFAULT_DKIM_SELECTORS = ("zoho", "zmail", "zoho2", "default")
DNS_TIMEOUT_SECONDS = 5

_SPF_RE = re.compile(r"^v=spf1(\s|$)", re.IGNORECASE)
_DMARC_RE = re.compile(r"^v=DMARC1(\s|;|$)", re.IGNORECASE)
_DMARC_NONE_RE = re.compile(r"\bp\s*=\s*none\b", re.IGNORECASE)
_DMARC_POLICY_RE = re.compile(r"\bp\s*=\s*(none|quarantine|reject)\b", re.IGNORECASE)
_DKIM_RE = re.compile(r"(\bv=DKIM1\b|\bp\s*=)", re.IGNORECASE)


def get_env(key):
    val = os.environ.get(key, "").strip()
    if not val:
        print(f"ERROR: {key} is not set")
        sys.exit(1)
    return val


def _env(key, default=""):
    return (os.environ.get(key) or default).strip()


def _dkim_selectors(selectors=None):
    if selectors is not None:
        return tuple(s.strip() for s in selectors if str(s).strip())
    raw = _env("DKIM_SELECTORS")
    if raw:
        parsed = tuple(
            s.strip().lower() for s in raw.split(",") if s.strip()
        )
        if parsed:
            return parsed
    return DEFAULT_DKIM_SELECTORS


def _default_resolver():
    """Create a dnspython resolver (imported lazily so tests can inject one
    and the script still imports if dnspython is not installed)."""
    import dns.resolver  # noqa: WPS433 (optional dependency)

    resolver = dns.resolver.Resolver()
    try:
        resolver.lifetime = DNS_TIMEOUT_SECONDS * 2
        resolver.timeout = DNS_TIMEOUT_SECONDS
    except Exception:
        pass
    return resolver


def _rdata_text(rdata):
    """Extract text from a dnspython rdata (or a fake string/bytes in tests)."""
    if isinstance(rdata, str):
        return rdata
    if isinstance(rdata, bytes):
        return rdata.decode("utf-8", errors="replace")
    strings = getattr(rdata, "strings", None)
    if strings is not None:
        parts = []
        for item in strings:
            if isinstance(item, bytes):
                parts.append(item.decode("utf-8", errors="replace"))
            else:
                parts.append(str(item))
        return "".join(parts)
    to_text = getattr(rdata, "to_text", None)
    if callable(to_text):
        try:
            return str(to_text())
        except Exception:
            pass
    return str(rdata)


def _is_no_record_error(exc):
    name = type(exc).__name__.lower()
    return "nxdomain" in name or "noanswer" in name or "notfound" in name


def _lookup(resolver, name, rdtype):
    """Resolve one record set.

    Returns (records, error):
      records is a list of decoded strings ([] when the record does not exist),
      error is None or a short error string when the lookup itself failed
      (timeout, SERVFAIL, missing dnspython, ...)."""
    try:
        answers = resolver.resolve(name, rdtype)
    except Exception as exc:
        if _is_no_record_error(exc):
            return [], None
        return None, f"{type(exc).__name__}: {exc}"
    try:
        records = [_rdata_text(a) for a in answers]
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return records, None


def check_spf(domain, resolver):
    records, error = _lookup(resolver, domain, "TXT")
    if error:
        return {
            "status": "error",
            "record": None,
            "detail": f"SPF lookup failed: {error}",
        }
    spf = [r for r in records if _SPF_RE.match(r.strip())]
    if not spf:
        return {
            "status": "missing",
            "record": None,
            "detail": "No SPF TXT record found at the domain apex",
        }
    if len(spf) > 1:
        return {
            "status": "warn",
            "record": " | ".join(spf),
            "detail": (
                f"{len(spf)} SPF records found; publish exactly one v=spf1 record"
            ),
        }
    return {"status": "pass", "record": spf[0].strip(), "detail": None}


def check_dkim(domain, resolver, selectors=None):
    tried = _dkim_selectors(selectors)
    first_error = None
    for selector in tried:
        name = f"{selector}._domainkey.{domain}"
        records, error = _lookup(resolver, name, "TXT")
        if error:
            if first_error is None:
                first_error = f"{selector}: {error}"
        elif records:
            match = next((r.strip() for r in records if _DKIM_RE.search(r)), None)
            if match:
                return {
                    "status": "pass",
                    "selector": selector,
                    "record": match,
                    "detail": None,
                }
        # A CNAME at selector._domainkey is a common provider pattern (DKIM
        # keys hosted by the ESP); resolve it explicitly if TXT returned none.
        if not records and not error:
            cnames, cname_error = _lookup(resolver, name, "CNAME")
            if cname_error and first_error is None:
                first_error = f"{selector}: {cname_error}"
            elif cnames:
                return {
                    "status": "pass",
                    "selector": selector,
                    "record": cnames[0].strip(),
                    "detail": "DKIM selector is a CNAME to the provider",
                }
    detail = "No DKIM TXT/CNAME record found for selectors: " + ", ".join(tried)
    if first_error:
        return {
            "status": "error",
            "selector": None,
            "record": None,
            "detail": f"DKIM lookup failed ({first_error})",
        }
    return {"status": "missing", "selector": None, "record": None, "detail": detail}


def check_dmarc(domain, resolver):
    name = f"_dmarc.{domain}"
    records, error = _lookup(resolver, name, "TXT")
    if error:
        return {
            "status": "error",
            "record": None,
            "detail": f"DMARC lookup failed: {error}",
        }
    dmarc = [r for r in records if _DMARC_RE.match(r.strip())]
    if not dmarc:
        return {
            "status": "missing",
            "record": None,
            "detail": f"No DMARC TXT record found at {name}",
        }
    if len(dmarc) > 1:
        return {
            "status": "warn",
            "record": " | ".join(dmarc),
            "detail": f"{len(dmarc)} DMARC records found; publish exactly one",
        }
    record = dmarc[0].strip()
    policy_match = _DMARC_POLICY_RE.search(record)
    if not policy_match:
        return {
            "status": "warn",
            "record": record,
            "detail": "DMARC record has no p=none|quarantine|reject policy",
        }
    if _DMARC_NONE_RE.search(record):
        return {
            "status": "warn",
            "record": record,
            "detail": "DMARC policy is p=none (monitor only, not enforcing)",
        }
    return {"status": "pass", "record": record, "detail": None}


def check_domain_dns(domain, resolver=None, selectors=None):
    """Run SPF/DKIM/DMARC checks for one sender domain.

    `resolver` is injectable for tests (needs a .resolve(name, rdtype) method
    returning answer rdatas or raising an NXDOMAIN/NoAnswer-like exception).
    Returns flat fields matching the backend gv_domain_health_checks columns.
    """
    if resolver is None:
        try:
            resolver = _default_resolver()
        except Exception as exc:
            msg = f"DNS resolver unavailable: {exc}"
            return {
                "spf_status": "error", "spf_record": None, "spf_detail": msg,
                "dkim_status": "error", "dkim_selector": None,
                "dkim_record": None, "dkim_detail": msg,
                "dmarc_status": "error", "dmarc_record": None,
                "dmarc_detail": msg,
            }
    spf = check_spf(domain, resolver)
    dkim = check_dkim(domain, resolver, selectors=selectors)
    dmarc = check_dmarc(domain, resolver)
    return {
        "spf_status": spf["status"],
        "spf_record": spf["record"],
        "spf_detail": spf["detail"],
        "dkim_status": dkim["status"],
        "dkim_selector": dkim["selector"],
        "dkim_record": dkim["record"],
        "dkim_detail": dkim["detail"],
        "dmarc_status": dmarc["status"],
        "dmarc_record": dmarc["record"],
        "dmarc_detail": dmarc["detail"],
    }


def send_test_email(domain, recipient_email, run_time):
    """Send one test email from this domain. Returns (success, error, latency_ms)."""
    host = domain.get("smtp_host", "smtp.zoho.in")
    port = int(domain.get("smtp_port", 465))
    if port == 587:
        port = 465  # Railway/Zoho: use SSL on 465
    username = domain["smtp_username"]
    password = domain["smtp_password"]
    from_email = domain["from_email"]
    from_name = domain.get("from_name", "GanitVeer Team")
    domain_name = domain["domain"]

    subject = f"[TEST] GanitVeer domain health check — {domain_name}"
    body = f"""This is an automated SMTP health check from the GanitVeer school mailer.

Sender domain : {domain_name}
From          : {from_name} <{from_email}>
Time (UTC)    : {run_time}

No action is required. This message confirms that this sender domain can
authenticate with Zoho SMTP and deliver mail successfully.

---
GanitVeer: India's Mathematics Championship for Young Minds
ganitveer.com
"""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"{from_name} <{from_email}>"
    msg["To"] = recipient_email
    msg.attach(MIMEText(body, "plain"))

    t0 = time.monotonic()
    try:
        with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
            smtp.login(username, password)
            refused = smtp.sendmail(from_email, [recipient_email], msg.as_string())
            latency_ms = int((time.monotonic() - t0) * 1000)
            if refused:
                return False, f"Recipient refused: {refused}", latency_ms
            return True, None, latency_ms
    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        return False, str(e), latency_ms


def build_domain_result(domain, test_email, run_time, resolver=None,
                        selectors=None):
    """Run SMTP + DNS checks for one domain and build the result object."""
    domain_name = domain["domain"]
    from_email = domain.get("from_email")
    success, error, latency_ms = send_test_email(domain, test_email, run_time)
    dns = check_domain_dns(domain_name, resolver=resolver, selectors=selectors)
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    result = {
        "domain": domain_name,
        "from_email": from_email,
        "checked_at": checked_at,
        "smtp_status": "passed" if success else "failed",
        "smtp_latency_ms": latency_ms,
        "smtp_error": error,
    }
    result.update(dns)
    # Convenience fields for the console/summary below (the backend ignores
    # unknown fields on POST).
    result["status"] = "PASSED" if success else "FAILED"
    result["latency_ms"] = latency_ms
    result["error"] = error
    return result


def post_results(railway_api_url, headers, results):
    """POST check results to the backend for DB storage.

    Returns (ok, recorded_count, error_message)."""
    if not results:
        return True, 0, None
    try:
        resp = requests.post(
            f"{railway_api_url}/api/gv-mailer/cron/domain-health-results",
            headers=headers,
            json={"results": results},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json() or {}
        return True, int(data.get("recorded") or 0), None
    except Exception as exc:
        return False, 0, f"{type(exc).__name__}: {exc}"


def _dns_icon(status):
    return {
        "pass": "✅",
        "warn": "⚠️",
        "missing": "❌",
        "error": "⚠️",
    }.get(status or "", "—")


def main():
    railway_api_url = get_env("RAILWAY_API_URL").rstrip("/")
    cron_secret = get_env("CRON_SECRET")
    test_email = get_env("TEST_EMAIL")

    run_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    headers = {"X-Cron-Secret": cron_secret}

    print(f"GanitVeer Domain Health Check — {run_time}")
    print(f"Test recipient: {test_email}")
    print()

    # Fetch all enabled domains
    resp = requests.get(f"{railway_api_url}/api/gv-mailer/cron/domains", headers=headers, timeout=15)
    if resp.status_code != 200:
        print(f"ERROR: Could not fetch domains — HTTP {resp.status_code}: {resp.text}")
        sys.exit(1)

    data = resp.json()
    domains = data.get("domains", [])
    if not domains:
        print("ERROR: No enabled sender domains found")
        sys.exit(1)

    print(f"Found {len(domains)} enabled domain(s)\n")

    results = []
    failed_count = 0

    for domain in domains:
        domain_name = domain["domain"]
        from_email = domain["from_email"]
        print(f"Testing {domain_name} ({from_email}) ...", end=" ", flush=True)

        result = build_domain_result(domain, test_email, run_time)
        results.append(result)

        if result["status"] == "PASSED":
            print(f"PASSED ({result['latency_ms']}ms)")
        else:
            print(f"FAILED ({result['latency_ms']}ms) — {result['error']}")
            failed_count += 1

        print(
            "  DNS: "
            f"SPF {_dns_icon(result['spf_status'])} {result['spf_status']} | "
            f"DKIM {_dns_icon(result['dkim_status'])} {result['dkim_status']}"
            + (f" ({result['dkim_selector']})" if result.get("dkim_selector") else "")
            + f" | DMARC {_dns_icon(result['dmarc_status'])} {result['dmarc_status']}"
        )
        for field in ("spf", "dkim", "dmarc"):
            detail = result.get(f"{field}_detail")
            if detail:
                print(f"    {field.upper()}: {detail}")

        time.sleep(2)  # small gap between domains

    # Summary
    passed_count = len(results) - failed_count
    print()
    print("=" * 60)
    print(f"SUMMARY: {passed_count}/{len(results)} domains passed SMTP test")
    dns_pass = {
        field: sum(
            1 for r in results if r.get(f"{field}_status") == "pass"
        )
        for field in ("spf", "dkim", "dmarc")
    }
    print(
        "DNS pass counts: "
        + ", ".join(f"{k.upper()} {v}/{len(results)}" for k, v in dns_pass.items())
    )
    print("=" * 60)

    # Record results in the backend DB (append-only history; latest row per
    # domain is shown on the admin dashboard's Domain Health panel).
    recorded_ok, recorded_count, record_error = post_results(
        railway_api_url, headers, results
    )
    if recorded_ok:
        print(f"Recorded {recorded_count} result(s) in backend diagnostics history.")
    else:
        print(f"WARNING: could not record results in backend: {record_error}")

    # Write GitHub step summary if in Actions
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a") as f:
            f.write(f"## GanitVeer Domain Health Check — {run_time}\n\n")
            f.write(f"**Test email:** {test_email}  \n")
            f.write(f"**Result: {passed_count}/{len(results)} domains passed SMTP**  \n")
            if recorded_ok:
                f.write(f"**Diagnostics recorded:** {recorded_count} row(s)\n\n")
            else:
                f.write(f"**Diagnostics NOT recorded:** {record_error}\n\n")
            f.write(
                "| Domain | SMTP | Latency | SPF | DKIM | DMARC | Detail |\n"
                "|--------|------|---------|-----|------|-------|--------|\n"
            )
            for r in results:
                smtp_icon = "✅" if r["status"] == "PASSED" else "❌"
                smtp_text = r["error"] or "—"
                dkim_cell = (
                    f"{_dns_icon(r['dkim_status'])} {r['dkim_status']}"
                    + (f" ({r['dkim_selector']})" if r.get("dkim_selector") else "")
                )
                details = []
                if r["error"]:
                    details.append(f"SMTP: {r['error']}")
                for field in ("spf", "dkim", "dmarc"):
                    detail = r.get(f"{field}_detail")
                    if detail:
                        details.append(f"{field.upper()}: {detail}")
                detail_text = "; ".join(details) or "—"
                detail_text = detail_text.replace("|", "\\|")
                f.write(
                    f"| {r['domain']} | {smtp_icon} {r['status']} | "
                    f"{r['latency_ms']}ms | "
                    f"{_dns_icon(r['spf_status'])} {r['spf_status']} | "
                    f"{dkim_cell} | "
                    f"{_dns_icon(r['dmarc_status'])} {r['dmarc_status']} | "
                    f"{detail_text} |\n"
                )

    if failed_count > 0:
        print(f"\n{failed_count} domain(s) failed SMTP check. Check the results above.")
        sys.exit(1)
    if not recorded_ok:
        print("\nSMTP checks passed but recording results in the backend failed.")
        sys.exit(1)
    print("\nAll domains healthy (SMTP + diagnostics recorded).")
    sys.exit(0)


if __name__ == "__main__":
    main()
