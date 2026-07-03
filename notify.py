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
import html as html_lib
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
DETAIL_TEXT_LIMIT = 6000          # chars of body text quoted per item
TOTAL_ATTACHMENT_BUDGET = 18 * 1024 * 1024  # stay under Gmail's 25MB cap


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


# --- Category grouping --------------------------------------------------------
# Alerts are sectioned by what the item IS: each noticeboard type (the ERP
# uses INTERNSHIP, PLACEMENT, ...) gets its own heading, and the company
# application forms (the Apply grid) get theirs.

CATEGORY_COMPANY = "🏢 Company application forms"


def _category(record):
    if record.get("source") == "company":
        return CATEGORY_COMPANY
    kind = (record.get("type") or "").strip().title() or "Other"
    return f"📢 {kind} notices"


def _grouped(records):
    """Group records by category, in a stable reader-friendly order."""
    priority = {"📢 Internship notices": 0, "📢 Placement notices": 1, CATEGORY_COMPANY: 3}
    groups = {}
    for record in records:
        groups.setdefault(_category(record), []).append(record)
    return sorted(groups.items(), key=lambda kv: (priority.get(kv[0], 2), kv[0]))


def _item_lines(record, tag, details=None):
    deadline = record.get("deadline") or "see notice"
    lines = [
        f"* {record.get('company', '?')} — {record.get('subject', '?')}  [{tag}]",
        f"  Posted: {record.get('date', '?')} | Deadline: {deadline}",
        f"  {record.get('link', '')}  (needs ERP login)",
    ]
    detail = (details or {}).get(record["id"]) or {}
    text = detail.get("text")
    if text:
        snippet = text[:DETAIL_TEXT_LIMIT]
        if len(text) > DETAIL_TEXT_LIMIT:
            snippet += "\n  [… truncated, full content in ERP]"
        lines.append("  ----")
        lines.extend(f"  {line}" for line in snippet.splitlines() if line.strip())
        lines.append("  ----")
    for name, data in detail.get("attachments") or []:
        lines.append(f"  [attached: {name}, {len(data) // 1024} KB]")
    lines.append("")
    return lines


def _item_html(record, tag, details=None):
    deadline = record.get("deadline") or "see notice"
    esc = html_lib.escape
    parts = [
        "<div style='margin:0 0 20px 0;padding:12px;border:1px solid #ddd;border-radius:6px'>",
        f"<b>{esc(record.get('company', '?'))}</b> — {esc(record.get('subject', '?'))} "
        f"<span style='color:#888'>[{esc(tag)}]</span><br>",
        f"Posted: {esc(record.get('date', '?'))} | "
        f"<b>Deadline: {esc(str(deadline))}</b><br>",
        f"<a href='{esc(record.get('link', ''))}'>Open in ERP</a> (needs login)",
    ]
    detail = (details or {}).get(record["id"]) or {}
    if detail.get("html"):
        # Notice body straight from the ERP (its own markup, shown as-is).
        parts.append(
            "<div style='margin-top:10px;padding:10px;background:#fafafa;"
            f"border-left:3px solid #bbb'>{detail['html']}</div>"
        )
    elif detail.get("text"):
        snippet = detail["text"][:DETAIL_TEXT_LIMIT]
        if len(detail["text"]) > DETAIL_TEXT_LIMIT:
            snippet += "\n[… truncated, full content in ERP]"
        parts.append(
            "<pre style='margin-top:10px;padding:10px;background:#fafafa;"
            "border-left:3px solid #bbb;white-space:pre-wrap;font-family:inherit'>"
            f"{esc(snippet)}</pre>"
        )
    for name, data in detail.get("attachments") or []:
        parts.append(f"<br><i>attached: {html_lib.escape(name)} ({len(data) // 1024} KB)</i>")
    parts.append("</div>")
    return "".join(parts)


def format_alert(new, changed, details=None):
    """Build (subject, body) for new/changed records."""
    counts = []
    if new:
        counts.append(f"{len(new)} new")
    if changed:
        counts.append(f"{len(changed)} updated")

    companies = []
    for record in new + changed:
        name = record.get("company", "?")
        if name not in companies:
            companies.append(name)
    shown = companies[:SUBJECT_MAX_COMPANIES]
    if len(companies) > SUBJECT_MAX_COMPANIES:
        shown.append(f"+{len(companies) - SUBJECT_MAX_COMPANIES} more")

    subject = f"[CDC] {', '.join(counts)}: {', '.join(shown)}"

    lines = []
    for tag, records in (("NEW", new), ("UPDATED", changed)):
        if not records:
            continue
        lines.append(f"{tag} ({len(records)}):")
        lines.append("")
        for category, group in _grouped(records):
            lines.append(f"===== {category} ({len(group)}) =====")
            lines.append("")
            for record in group:
                lines += _item_lines(record, tag, details)
    lines.append("— CDC monitor")
    return subject, "\n".join(lines)


def format_alert_html(new, changed, details=None):
    """HTML alternative for the alert body, sectioned by category."""
    esc = html_lib.escape
    parts = []
    for tag, records in (("NEW", new), ("UPDATED", changed)):
        if not records:
            continue
        color = "#1a7f37" if tag == "NEW" else "#9a6700"
        parts.append(
            f"<h2 style='margin:24px 0 4px;color:{color}'>{tag} ({len(records)})</h2>"
        )
        for category, group in _grouped(records):
            parts.append(
                "<h3 style='margin:16px 0 10px;padding:6px 10px;background:#eef3f8;"
                "border-left:4px solid #4a78a8;font-weight:600'>"
                f"{esc(category)} ({len(group)})</h3>"
            )
            parts += [_item_html(r, tag, details) for r in group]
    parts.append("<p style='color:#888'>— CDC monitor</p>")
    return "".join(parts)


def collect_attachments(records, details):
    """Flatten per-record PDFs, respecting the total size budget."""
    attachments, total = [], 0
    for record in records:
        detail = (details or {}).get(record["id"]) or {}
        for name, data in detail.get("attachments") or []:
            if total + len(data) > TOTAL_ATTACHMENT_BUDGET:
                log.warning("Attachment budget reached; skipping %s", name)
                continue
            attachments.append((name, data))
            total += len(data)
    return attachments


def format_first_run(total):
    subject = f"[CDC] Monitoring started ({total} existing items)"
    body = (
        f"The CDC monitor is now running. Found {total} existing item(s) on the "
        "noticeboard/company listing; these were recorded as the baseline and "
        "will NOT be alerted. You will get an email whenever something new "
        "appears or an existing item changes.\n\n— CDC monitor"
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


def send(subject, body, html=None, attachments=None, dry_run=False):
    """Send one email (plain text, optional HTML alternative and PDF
    attachments) to ALERT_TO. Raises on failure."""
    if dry_run:
        print(f"--- DRY RUN: email not sent ---\nSubject: {subject}\n\n{body}")
        for name, data in attachments or []:
            print(f"[would attach: {name}, {len(data) // 1024} KB]")
        return

    user, password, to = _config()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    for name, data in attachments or []:
        msg.add_attachment(data, maintype="application", subtype="pdf", filename=name)

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)
    log.info(
        "Sent email to %s: %s (%d attachment(s))",
        ", ".join(to), subject, len(attachments or []),
    )


def send_alert(result, details=None, dry_run=False):
    records = result.new + result.changed
    subject, body = format_alert(result.new, result.changed, details)
    html = format_alert_html(result.new, result.changed, details) if details else None
    attachments = collect_attachments(records, details)
    send(subject, body, html=html, attachments=attachments, dry_run=dry_run)


def send_first_run(total, dry_run=False):
    subject, body = format_first_run(total)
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
