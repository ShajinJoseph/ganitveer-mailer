"""Automatic single follow-up mailer for GanitVeer school cold-outreach.

Runs on GitHub Actions (Railway blocks outbound SMTP) once per day, separate
from github_mailer.py's first-touch flow. Pulls an atomically-claimed batch of
follow-up-eligible schools from the Railway backend, renders
templates/season2/followup.txt + followup_subject.txt, and sends each follow-up
threaded under the original email (In-Reply-To/References = stored Message-ID).

Reuses github_mailer.py's SMTP send, attachment resolution, Ally-code issuance,
URL/template rendering helpers, pacing, and domain-balanced daily-cap selection
(via /cron/active-domain). Follow-ups share the same per-domain daily cap budget
as first-touch sends; mark-followup-sent forwards domain_id so the backend bumps
the shared counter.

Flow per run:
  1. GET  /cron/active-domain     -> least-used domain under its daily cap
  2. GET  /cron/pending-followups?limit=N -> atomically claimed batch
  3. for each school:
       - issue/get Ally code, render follow-up subject + plain text
       - send plain-text email with existing attachments, threaded headers,
         and a fresh Message-ID
       - POST /cron/mark-followup-sent  or  /cron/mark-followup-failed
  4. repeat until the per-run limit is reached or every domain is at its cap.

Env vars: RAILWAY_API_URL, CRON_SECRET, GV_ADMIN_URL, GV_CRON_SECRET,
MAX_PER_RUN (default 100), PARENT_BROCHURE_FORMAT (optional, same as first
touch), plus SMTP_* / FROM_* fallbacks used by github_mailer._smtp_config().
"""

import os
import sys
import time
from typing import Optional

import requests

import github_mailer as gm

HTTP_TIMEOUT = gm.HTTP_TIMEOUT
FOLLOWUP_TEMPLATE_ID = "s2_followup_text"
DEFAULT_MAX_PER_RUN = 100


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


# ===========================================================================
# Template rendering
# ===========================================================================

def render_followup(school_name: str, register_url: str, ally_code: str,
                    unsubscribe_url: str, template: Optional[dict] = None,
                    extra_values: Optional[dict] = None) -> dict:
    """Render the Season 2 follow-up subject and plain-text body.

    Uses the same placeholder set and validation/escape-free plain rendering as
    github_mailer.render_first_outreach, reusing its template loader. `template`
    is an optional active-template override from GET /cron/active-template;
    when omitted the repo's templates/season2 files are used."""
    values = {
        "school_name": (school_name or "").strip() or "your school",
        "register_url": (register_url or "").strip(),
        "ally_code": (ally_code or "").strip(),
        "unsubscribe_url": (unsubscribe_url or "").strip(),
    }
    if template is not None:
        if not isinstance(template, dict):
            raise gm.TemplateError("active template override must be an object")
        subject_template = template.get("subject")
        text_template = template.get("text_body")
        if not isinstance(subject_template, str) or not subject_template.strip():
            raise gm.TemplateError("active template override has no subject")
        if not isinstance(text_template, str) or not text_template.strip():
            raise gm.TemplateError("active template override has no text_body")
        subject_template = subject_template.strip()
        template_id = template.get("template_id") or "db:followup"
        subject_label = "active template subject"
        text_label = "active template text_body"
    else:
        subject_template = gm._read_template("followup_subject.txt").strip()
        text_template = gm._read_template("followup.txt")
        template_id = FOLLOWUP_TEMPLATE_ID
        subject_label = "followup_subject.txt"
        text_label = "followup.txt"
    return {
        "subject": gm.render_plain(
            subject_template, values, subject_label,
            extra_values=extra_values,
        ),
        "text_body": gm.render_plain(
            text_template, values, text_label, extra_values=extra_values
        ),
        "html_body": None,
        "template_id": template_id,
    }


# ===========================================================================
# Backend HTTP helpers
# ===========================================================================

def _fetch_pending_followups(base, headers, limit):
    resp = requests.get(
        f"{base}/cron/pending-followups",
        headers=headers,
        params={"limit": limit},
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json() or []


def _mark_followup_sent(base, headers, school_id, message_id, domain_id=None):
    payload = {"school_id": school_id, "message_id": message_id}
    if domain_id is not None:
        payload["domain_id"] = domain_id
    try:
        r = requests.post(
            f"{base}/cron/mark-followup-sent", headers=headers,
            timeout=HTTP_TIMEOUT, json=payload,
        )
        r.raise_for_status()
    except Exception as e:
        # The follow-up already went out; log loudly but do not fail the run.
        print(f"[followup-mailer] WARNING: mark-followup-sent failed for "
              f"school {school_id}: {e}")


def _mark_followup_failed(base, headers, school_id):
    try:
        r = requests.post(
            f"{base}/cron/mark-followup-failed", headers=headers,
            timeout=HTTP_TIMEOUT, json={"school_id": school_id},
        )
        r.raise_for_status()
    except Exception as e:
        print(f"[followup-mailer] WARNING: mark-followup-failed failed for "
              f"school {school_id}: {e}")


# ===========================================================================
# Sending
# ===========================================================================

def _release_followup_claims(base, headers, school_ids) -> int:
    return gm._release_claims(
        base, headers, school_ids, endpoint="/cron/release-followup-claims"
    )


def _abort_followup_paused(base, headers, remaining_ids, sent, failed,
                           did_smtp):
    released = _release_followup_claims(base, headers, remaining_ids)
    print(f"[followup-mailer] PAUSED: gv_mailer_enabled is off — aborting batch "
          f"(sent={sent}, failed={failed}, released={released}, "
          f"unsent={len(remaining_ids)})")
    raise gm.MailerPaused(
        sent=sent, failed=failed, released=released,
        remaining=len(remaining_ids),
    )


def _send_followup_batch(base, headers, batch, domain, did_smtp,
                         active_template=None):
    """Send a follow-up to every school in `batch` using `domain`.

    A non-uniform 45-180s delay is applied before each send after the first
    (`did_smtp` threaded through to keep one global cadence). Returns
    (sent, failed, did_smtp). One school's failure never aborts the run."""
    smtp, from_email, from_name = gm._smtp_config(domain)
    domain_id = domain.get("id")
    sent = 0
    failed = 0

    # Same required attachments as first-touch (which include the sample
    # analytical report referenced by followup.txt). If an asset is missing,
    # skip the batch without sending or marking schools failed.
    try:
        attachment_paths = gm._resolve_attachment_paths(
            gm.first_outreach_attachments()
        )
    except (gm.TemplateError, gm.MissingAttachmentError) as e:
        print(f"[followup-mailer] ERROR: {e} - skipping {len(batch)} school(s); "
              "no emails sent")
        return sent, failed, did_smtp

    for idx, school in enumerate(batch):
        if not gm._get_mailer_enabled(base, headers):
            _abort_followup_paused(
                base, headers, gm._remaining_ids(batch, idx),
                sent, failed, did_smtp,
            )

        school_id = school.get("id")
        to_email = (school.get("email") or "").strip().split(",")[0].strip()
        school_name = school.get("school_name") or "your school"
        original_message_id = (school.get("message_id") or "").strip()

        if not to_email or "@" not in to_email:
            print(f"[followup-mailer] school {school_id}: invalid email, "
                  "releasing claim to retry")
            _mark_followup_failed(base, headers, school_id)
            failed += 1
            continue

        ally_code = gm._issue_ally_code(school_name, school.get("city") or "")
        if not ally_code:
            print(f"[followup-mailer] school {school_id}: no Ally code issued - "
                  "releasing claim to retry")
            _mark_followup_failed(base, headers, school_id)
            failed += 1
            continue
        register_url = gm._build_register_url(ally_code)
        unsubscribe_url = gm._build_unsubscribe_url(to_email)
        list_unsubscribe_url = gm._build_unsubscribe_url(
            to_email, gm.UNSUBSCRIBE_POST_BASE_URL
        )

        try:
            template = render_followup(
                school_name=school_name,
                register_url=register_url,
                ally_code=ally_code,
                unsubscribe_url=unsubscribe_url,
                template=active_template,
                extra_values=gm._school_extra_values(school),
            )
        except gm.TemplateError as e:
            print(f"[followup-mailer] school {school_id}: template render failed - "
                  f"releasing claim to retry: {e}")
            _mark_followup_failed(base, headers, school_id)
            failed += 1
            continue

        if not original_message_id:
            print(f"[followup-mailer] school {school_id}: no stored Message-ID - "
                  "sending without In-Reply-To/References")

        if did_smtp:
            delay = gm._inter_send_delay()
            print(f"[followup-mailer] sleeping {delay:.1f}s before next send")
            time.sleep(delay)
            if not gm._get_mailer_enabled(base, headers):
                _abort_followup_paused(
                    base, headers, gm._remaining_ids(batch, idx),
                    sent, failed, did_smtp,
                )

        try:
            message_id = gm.send_smtp(
                smtp, from_email, from_name, to_email,
                template["subject"], template["text_body"],
                html_body=None,
                attachment_paths=attachment_paths,
                in_reply_to=original_message_id or None,
                references=original_message_id or None,
                list_unsubscribe_url=list_unsubscribe_url,
            )
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            print(f"[followup-mailer] school {school_id} "
                  f"({gm._mask_email(to_email)}): send FAILED: {err}")
            _mark_followup_failed(base, headers, school_id)
            failed += 1
        else:
            print(f"[followup-mailer] school {school_id} "
                  f"({gm._mask_email(to_email)}): sent "
                  f"(template={template['template_id']})")
            _mark_followup_sent(
                base, headers, school_id, message_id, domain_id=domain_id
            )
            sent += 1
        did_smtp = True

    return sent, failed, did_smtp


def run_followups(base, headers, max_per_run: Optional[int] = None) -> int:
    """Domain-balanced follow-up run: claim a batch from each least-used domain
    under its remaining daily cap until max_per_run or all domains are capped."""
    if max_per_run is None:
        raw = _env("MAX_PER_RUN", str(DEFAULT_MAX_PER_RUN)) or str(DEFAULT_MAX_PER_RUN)
        try:
            max_per_run = int(raw)
        except ValueError:
            max_per_run = DEFAULT_MAX_PER_RUN
    if max_per_run <= 0:
        print("[followup-mailer] MAX_PER_RUN <= 0 - nothing to do")
        return 0

    processed = 0
    sent = 0
    failed = 0
    did_smtp = False
    active_template = None
    active_template_loaded = False
    while processed < max_per_run:
        try:
            resp = requests.get(
                f"{base}/cron/active-domain", headers=headers,
                timeout=HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            domain = resp.json()
        except Exception as e:
            print(f"[followup-mailer] FATAL: could not fetch active domain: {e}")
            return 1
        if not domain:
            print("[followup-mailer] all domains at daily cap")
            break
        daily_cap = int(domain.get("daily_cap") or 0)
        today_sends = int(domain.get("today_sends") or 0)
        remaining = max(0, daily_cap - today_sends)
        if remaining <= 0:
            print("[followup-mailer] all domains at daily cap")
            break

        limit = min(remaining, max_per_run - processed)
        try:
            batch = _fetch_pending_followups(base, headers, limit)
        except Exception as e:
            print(f"[followup-mailer] FATAL: could not fetch pending follow-ups: {e}")
            return 1
        if not batch:
            print("[followup-mailer] No pending follow-ups. Nothing to do.")
            break

        if not active_template_loaded:
            active_template = gm._fetch_active_template(base, headers, "followup")
            active_template_loaded = True

        print(f"[followup-mailer] domain {domain.get('domain')} remaining cap "
              f"{remaining}; sending {len(batch)} follow-up(s) "
              f"(per-run budget {max_per_run}, processed {processed}).")
        try:
            s, f, did_smtp = _send_followup_batch(
                base, headers, batch, domain, did_smtp,
                active_template=active_template,
            )
        except gm.MailerPaused:
            print("[followup-mailer] Stopped early — mailer paused.")
            return 0
        sent += s
        failed += f
        processed += len(batch)

    print(f"[followup-mailer] Done. total sent={sent} failed={failed}")
    return 0


def main() -> int:
    api_url = gm._require_env("RAILWAY_API_URL").rstrip("/")
    cron_secret = gm._require_env("CRON_SECRET")
    headers = {"X-Cron-Secret": cron_secret}
    base = f"{api_url}/api/gv-mailer"
    return run_followups(base, headers)


if __name__ == "__main__":
    sys.exit(main())
