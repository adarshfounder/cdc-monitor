"""Email delivery via Gmail SMTP (module 4 of the CDC monitor).

Three message kinds, one email per run:
  * alert          — new/changed items, subject like "[CDC] 2 new: Acme, Globex"
  * first-run      — "monitoring started, N existing items"
  * failure alert  — the monitor itself broke (login/fetch/parse), so the
                     system never fails silently.

Env vars: SMTP_USER (Gmail address), SMTP_PASS (16-char Gmail app password),
ALERT_TO (recipient; comma-separate for several). SMTP_HOST/SMTP_PORT
default to Gmail's SSL endpoint.

CLI smoke test:
    python notify.py --test             # sends a real test email
    python notify.py --test --dry-run   # prints it instead
"""

import argparse
import logging
import os
import smtplib
import sys
from email.message import EmailMessage

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

log = logging.getLogger(__name__)

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))  # SSL

SUBJECT_MAX_COMPANIES = 3


class ConfigError(Exception):
    """Missing SMTP configuration."""


def _config(env=None):
    env = os.environ if env is None else env
    user = env.get("SMTP_USER", "").strip()
    password = env.get("SMTP_PASS", "").strip()
    to = [addr.strip() for addr in env.get("ALERT_TO", "").split(",") if addr.strip()]
    missing = [
        name
        for name, value in (("SMTP_USER", user), ("SMTP_PASS", password), ("ALERT_TO", to))
        if not value
    ]
    if missing:
        raise ConfigError(f"Missing required environment variables: {', '.join(missing)}")
    return user, password, to


# Per-item detail fields, in display order, as (label, record-key). Every
# extractable field is shown so the alert is self-contained; 'id' (internal)
# and 'link' (excluded by request) are deliberately left out.
ITEM_FIELDS = [
    ("Company", "company"),
    ("Subject", "subject"),
    ("Type", "type"),
    ("Source", "source"),
    ("Posted", "date"),
    ("Deadline", "deadline"),
    ("Applied", "applied"),
]

_LABEL_WIDTH = max(len(label) for label, _ in ITEM_FIELDS) + 1


def _company_first(records):
    """Order records company-first, everything else after; stable within groups."""
    return sorted(records, key=lambda r: 0 if r.get("source") == "company" else 1)


def _item_lines(record, tag):
    """Structured, link-free detail block for one record.

    One 'Label: value' line per available field; empty fields are skipped so
    notices (no deadline/applied) don't render blank rows.
    """
    lines = [f"[{tag}]"]
    for label, key in ITEM_FIELDS:
        value = record.get(key)
        if key == "deadline" and not value:
            value = "see notice"
        if value in (None, ""):
            continue
        lines.append(f"  {(label + ':'):<{_LABEL_WIDTH}} {value}")
    lines.append("")
    return lines


def format_alert(new, changed):
    """Build (subject, body) for new/changed records.

    Within each section records are ordered company-first, then everything
    else, and each is rendered as a structured, link-free detail block.
    """
    counts = []
    if new:
        counts.append(f"{len(new)} new")
    if changed:
        counts.append(f"{len(changed)} updated")

    companies = []
    for record in _company_first(new) + _company_first(changed):
        name = record.get("company", "?")
        if name not in companies:
            companies.append(name)
    shown = companies[:SUBJECT_MAX_COMPANIES]
    if len(companies) > SUBJECT_MAX_COMPANIES:
        shown.append(f"+{len(companies) - SUBJECT_MAX_COMPANIES} more")

    subject = f"[CDC] {', '.join(counts)}: {', '.join(shown)}"

    lines = []
    if new:
        lines.append(f"NEW ({len(new)}):")
        lines.append("")
        for record in _company_first(new):
            lines += _item_lines(record, "NEW")
    if changed:
        lines.append(f"UPDATED ({len(changed)}):")
        lines.append("")
        for record in _company_first(changed):
            lines += _item_lines(record, "UPDATED")
    lines.append("— CDC monitor")
    return subject, "\n".join(lines)


def format_first_run(total):
    subject = f"[CDC] Monitoring started ({total} existing items)"
    body = (
        f"The CDC monitor is now running. Found {total} existing item(s) on the "
        "noticeboard/company listing; these were recorded as the baseline and "
        "will NOT be alerted. You will get an email whenever something new "
        "appears or an existing item changes.\n\n— CDC monitor"
    )
    return subject, body


def format_digest(total):
    subject = f"[CDC] Daily digest — {total} items tracked"
    body = (
        "CDC monitor daily check-in.\n\n"
        f"No new or changed items since the last alert. {total} item(s) are "
        "currently tracked; you'll get an immediate email the moment something "
        "new appears or an existing item changes.\n\n— CDC monitor"
    )
    return subject, body


def format_failure(stage, error):
    subject = f"[CDC] MONITOR FAILURE ({stage})"
    body = (
        f"The CDC monitor failed during: {stage}\n\n"
        f"Error: {error!r}\n\n"
        "No notices were checked this run. If this keeps happening, check the "
        "GitHub Actions logs — likely causes: expired Gmail token.json, changed "
        "ERP password/security answers, or an ERP layout change.\n\n— CDC monitor"
    )
    return subject, body


def send(subject, body, dry_run=False):
    """Send one plain-text email to ALERT_TO. Raises on failure."""
    if dry_run:
        print(f"--- DRY RUN: email not sent ---\nSubject: {subject}\n\n{body}")
        return

    user, password, to = _config()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to)
    msg.set_content(body)

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)
    log.info("Sent email to %s: %s", ", ".join(to), subject)


def send_alert(result, dry_run=False):
    subject, body = format_alert(result.new, result.changed)
    send(subject, body, dry_run=dry_run)


def send_first_run(total, dry_run=False):
    subject, body = format_first_run(total)
    send(subject, body, dry_run=dry_run)


def send_digest(total, dry_run=False):
    subject, body = format_digest(total)
    send(subject, body, dry_run=dry_run)


def send_failure(stage, error, dry_run=False):
    """Best-effort failure alert: never raises (logs instead)."""
    try:
        subject, body = format_failure(stage, error)
        send(subject, body, dry_run=dry_run)
    except Exception as e:
        log.error("Could not send failure alert (%s); original error: %r", e, error)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Email notifier for the CDC monitor")
    parser.add_argument("--test", action="store_true", help="send a test email")
    parser.add_argument("--dry-run", action="store_true", help="print instead of sending")
    args = parser.parse_args(argv)

    if not args.test:
        parser.print_help()
        return 2

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        send("[CDC] Test email", "SMTP configuration works.\n\n— CDC monitor", dry_run=args.dry_run)
    except (ConfigError, smtplib.SMTPException, OSError) as e:
        print(f"SEND FAILED: {e}")
        return 1
    print("SEND OK" if not args.dry_run else "DRY RUN OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
