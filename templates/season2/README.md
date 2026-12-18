# Season 2 school outreach templates

Copy source of truth: `GanitVeer_School_Email_Pack.zip` (Bhavya's Season 2 pack,
17 December 2026). The plain-text bodies and subjects are copied verbatim from
the pack; the HTML keeps the same copy and placeholders with light inline-CSS
layout polish for email clients.

## Placeholders

Templates use single-brace tokens, substituted with `str.replace` by
`github_mailer.py` (first outreach) and `followup_mailer.py` (follow-up):

- `{school_name}` — recipient school name
- `{register_url}` — `https://www.ganitveer.com/register?ally=<url-encoded code>`
- `{ally_code}` — the school's GanitVeer Ally referral code
- `{unsubscribe_url}` — per-recipient unsubscribe URL

HTML renderings escape every substituted value with `html.escape(..., quote=True)`,
including values inside `href="..."` attributes.

## Files

| File | Status | Notes |
|---|---|---|
| `first_outreach_subject.txt` | **Live** | Subject line used by the daily mailer. |
| `first_outreach.txt` | **Live** | Plain-text first outreach body (no `Subject:` line). |
| `first_outreach.html` | **Live** | HTML alternative for the same first outreach email. |
| `followup.txt` | **Live** | Plain-text follow-up body from the pack, sent by `followup_mailer.py` (plain text only; no HTML alternative). |
| `followup_subject.txt` | **Live** | Follow-up subject from the pack (already begins `Re:`), sent by `followup_mailer.py`. |
| `parent_whatsapp_message.txt` | Reference only | Copyable parent WhatsApp caption. Not included in or attached to any email. |
| `instant_assessment_reply.txt` | Reference only | Manual reply template for families asking for another date. Not sent by the mailer. |

## Follow-up mailer

`followup_mailer.py` sends at most one follow-up per school (via the separate
`/cron/pending-followups` queue and daily `gv-followup-mailer.yml` workflow).
A school is eligible only if its first outreach is `sent`/`opened`, at least
`gv_followup_delay_days` have elapsed since `pushed_at`, it has not already
received a follow-up, it is not in `gv_unsubscribes`, and it is not currently
claimed. Follow-ups are threaded under the original email using
`In-Reply-To`/`References` and share the same per-domain daily cap budget as
first-touch sends.

## Attachments

The live first-outreach email attaches, from `assets/`:

1. `GanitVeer_For_Parents.jpg` (default parent brochure, WhatsApp-friendly image)
2. `GanitVeer_Sample_Skill_Report.pdf` (six-page anonymised sample report)

`PARENT_BROCHURE_FORMAT=pdf` swaps the JPG for `GanitVeer_For_Parents.pdf`
instead; it does not attach both. `GanitVeer_Allies_Institutions.pdf` is a
reference asset for school management and is not auto-attached. The parent
WhatsApp caption is never generated or attached.

If a required attachment is missing on disk, the mailer skips the school and
logs an error rather than sending an incomplete email.

## Preview and validation

No network or SMTP access is needed:

```bash
python github_mailer.py --preview
python github_mailer.py --validate
```

`--preview` renders the first-outreach subject, plain text, and HTML using a
sample school name containing `&` and an apostrophe. `--validate` checks
template loading, placeholder coverage, HTML escaping, no unresolved
placeholder tokens, required attachments, and the absence of Season 1 copy.

## Test send (manual)

`--send-test` sends **one real production-identical email** to a recipient you
choose: it calls the real Ally-code admin endpoint and real SMTP with the same
Season 2 template and attachments as the daily mailer, but never touches
`pending-schools`, `mark-sent`, or `mark-failed` (so no school queue entry is
affected). The default school name is
`GanitVeer Internal Test — do not contact`.

Trigger it from GitHub (manual only, no schedule/push trigger):

1. **Actions tab UI:** open the repo's **Actions** tab → **GanitVeer Mailer
   Test Send (manual)** → **Run workflow**, enter `to_email` (and optionally
   `school_name` / `city`), then run it.
2. **CLI:**

   ```bash
   gh workflow run gv-mailer-test-send.yml -f to_email=you@example.com
   # optional overrides:
   gh workflow run gv-mailer-test-send.yml -f to_email=you@example.com \
     -f school_name="GanitVeer Internal Test — do not contact" -f city=Bengaluru
   ```

Required repo Actions secrets: `GV_ADMIN_URL`, `GV_CRON_SECRET` (for real Ally
code issuance), plus `RAILWAY_API_URL` and `CRON_SECRET` (to fetch a real
enabled sender domain from the Railway backend). SMTP credentials and the From
identity come from that domain record, exactly as in production — the
`SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `FROM_EMAIL`, and `FROM_NAME`
env vars are only a fallback in `_smtp_config()` and are not required for
`--send-test` (or production). Run the same mode locally with:

```bash
python github_mailer.py --send-test --to you@example.com \
  [--school-name NAME] [--city CITY]
```
