# GanitVeer Mailer

School outreach mailer for GanitVeer (ganitveer.com).
Sends daily emails to schools about the GanitVeer mathematics championship.

Operated by IgniVeer Ventures LLP, Bengaluru.

## Season 2 cold outreach

The daily cold-outreach mailer (`github_mailer.py`, run by
`.github/workflows/gv-mailer-daily.yml`) now sends the Season 2 school pack
copy to schools only (no coaching/abacus segmentation). Queue selection on
`pending-schools` is unchanged: there is no campaign/season filtering or
"already contacted" exclusion.

### Templates

Templates live in [`templates/season2/`](templates/season2/README.md) and are
loaded relative to `github_mailer.py`:

- **Live, sent by the mailer:** `first_outreach_variations.json` (10 paired
  subject/opening/closing variations), `first_outreach.txt` (shared plain-text
  body with `{opening}` and `{closing}` tokens), `first_outreach.html` (shared
  HTML alternative with the same tokens).
- **Reference only, not loaded or sent:** `followup.txt`,
  `followup_subject.txt`, `parent_whatsapp_message.txt`.

The first-touch email rotates across 10 paired variations (variant *i* uses
subject *i*, opening *i* and closing *i*). Each send picks one variant at
random, giving 10 distinct subjects, openings and closings over the shared
middle body. The only rotated parts are the subject, opening paragraph and
closing paragraph; Ally tiers, Coordinator payouts, prizes, skill report,
event details and registration block are shared across all 10. The rendered
`template_id` records the selected variant, e.g. `s2_first_text_html:v3`.

A DB-backed active template override (`/cron/active-template?key=first_outreach`,
configured in the admin Templates tab) remains a manual single-version escape
hatch: when one is active, it replaces all 10 variations for every send (and
keeps its own `template_id`, e.g. `db:first_outreach:v4`). When no override is
active (404), the mailer rotates through the 10 local variations.

Placeholders are single-brace tokens substituted with `str.replace`:
`{school_name}`, `{register_url}`, `{ally_code}`, `{unsubscribe_url}`. Plain
text substitutes values verbatim; HTML escapes every substituted value with
`html.escape(..., quote=True)` (including inside `href="..."`). Any unresolved
`{...}` token aborts that school's send (logged and skipped, not marked failed).

The email is sent as `multipart/mixed` containing a `multipart/alternative`
(plain text first, HTML second) plus attachments, with a generated `Message-ID`
via `email.utils.make_msgid`.

### Ally codes and links

Before each send, the mailer gets/creates the school's Ally referral code via
the admin endpoint (`GV_ADMIN_URL` + `GV_CRON_SECRET`, `sourceChannel=cold_email`)
and builds:

```
https://www.ganitveer.com/register?ally=<url-encoded code>
```

The canonical host is `https://www.ganitveer.com` (both apex and `www` resolve
to `www`, and `?ally=` survives). If no code/city is available the school is
skipped for this run and retried later. The sign-off is **Co-founder** (Shajin
and Bhavya are co-founders of IgniVeer Ventures LLP). Unsubscribe links use
`https://www.ganitveer.com/unsubscribe?email=<url-encoded email>`.

### Attachment policy

Default required attachments for the first outreach email:

1. `assets/GanitVeer_For_Parents.jpg` — parent brochure image (WhatsApp-friendly)
2. `assets/GanitVeer_Sample_Skill_Report.pdf` — anonymised six-page sample report

Set `PARENT_BROCHURE_FORMAT=pdf` to swap the JPG for
`assets/GanitVeer_For_Parents.pdf` instead (never both).
`assets/GanitVeer_Allies_Institutions.pdf` is kept as a reference asset for
school management and is **not** auto-attached. If either required attachment
is missing on disk, the mailer skips sending (logged as an error; schools are
not marked failed) rather than sending without it.

### Follow-up and parent caption are deferred

The follow-up sequence and parent WhatsApp caption are intentionally **not**
implemented in this mailer. `followup.txt`, `followup_subject.txt`, and
`parent_whatsapp_message.txt` are stored as inert reference files only: no
follow-up endpoint, workflow, threading header, reply/opt-out handling, inline
caption section, or generated caption attachment exists yet. Automated
follow-up is deferred until reply/opt-out monitoring and a follow-up queue
contract are in place.

### Preview and validation

Both commands are offline (no network or SMTP) and need no secrets:

```bash
python github_mailer.py --preview
python github_mailer.py --validate
```

`--preview` lists all 10 variation subjects and renders variant 1's plain text
and HTML with sample data (school name `St. Mary's & St. Joseph's School`, plus
a URL-sensitive Ally code) and lists the required attachments.

`--validate` checks all 10 variations for template loading, required
placeholders, HTML escaping (including attribute values), absence of unresolved
tokens, required attachment files, absence of Season 1 facts/copy, no Mitra or
Instant mentions, no em dashes, and presence of the Coordinator payouts
section. The daily workflow runs `--validate` before the send step.

### Runtime environment

Required for sending:

- `RAILWAY_API_URL`, `CRON_SECRET`
- `GV_ADMIN_URL`, `GV_CRON_SECRET`
- `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `FROM_EMAIL`, `FROM_NAME`
- Optional: `PARENT_BROCHURE_FORMAT` (`jpg` default or `pdf`)
- Optional workflow controls: `MAILER_DOMAIN`, `MAILER_SHARD`,
  `MAILER_SHARD_COUNT`, `MAX_PER_RUN`
