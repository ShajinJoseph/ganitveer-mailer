# Season 2 school outreach templates

Copy source of truth: `GanitVeer_School_Email_Pack.zip` (Bhavya's Season 2 pack,
17 December 2026). The plain-text bodies and subjects are copied verbatim from
the pack; the HTML keeps the same copy and placeholders with light inline-CSS
layout polish for email clients.

## Placeholders

Templates use single-brace tokens, substituted with `str.replace` by
`github_mailer.py`:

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
| `followup.txt` | Reference only | Plain-text follow-up body from the pack. Intentionally not loaded or sent yet. |
| `followup_subject.txt` | Reference only | Follow-up subject from the pack. Intentionally not loaded or sent yet. |
| `parent_whatsapp_message.txt` | Reference only | Copyable parent WhatsApp caption. Not included in or attached to any email. |
| `instant_assessment_reply.txt` | Reference only | Manual reply template for families asking for another date. Not sent by the mailer. |

## Why follow-up is deferred

The follow-up sequence (delayed send, same-thread headers, reply/opt-out
exclusion, and a separate follow-up queue/workflow) is intentionally out of
scope for this mailer change. The founder's cold-outreach inboxes are not
actively monitored for replies yet, so sending automated follow-ups without
reply/opt-out handling would be unsafe. `followup.txt` and
`followup_subject.txt` are kept as inert references for that later work.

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
