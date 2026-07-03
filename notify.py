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
# Safety valve only — high enough that real ERP pages never hit it, so the
# mail carries the complete detail text. (Gmail merely collapses very long
# mails behind a "View entire message" link; nothing is lost.)
DETAIL_TEXT_LIMIT = 20000         # chars of body text quoted per item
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

CATEGORY_COMPANY = "Company application forms"


def _category(record):
    if record.get("source") == "company":
        return CATEGORY_COMPANY
    kind = (record.get("type") or "").strip().title() or "Other"
    return f"{kind} notices"


def _grouped(records):
    """Group records by category, in a stable reader-friendly order."""
    priority = {"Internship notices": 0, "Placement notices": 1, CATEGORY_COMPANY: 3}
    groups = {}
    for record in records:
        groups.setdefault(_category(record), []).append(record)
    return sorted(groups.items(), key=lambda kv: (priority.get(kv[0], 2), kv[0]))


def _applied_text(record):
    applied = record.get("applied")
    if applied is None:
        return None
    return {"Y": "Applied: Yes", "N": "Applied: No"}.get(applied, f"Applied: {applied}")


def _item_lines(record, tag, details=None, attached=None):
    deadline = record.get("deadline") or "see notice"
    meta = [f"Posted: {record.get('date', '?')}", f"Deadline: {deadline}"]
    if _applied_text(record):
        meta.append(_applied_text(record))
    lines = [
        f"* {record.get('company', '?')} — {record.get('subject', '?')}  [{tag}]",
        f"  {' | '.join(meta)}",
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
        if attached is None or name in attached:
            lines.append(f"  [attached: {name}, {len(data) // 1024} KB]")
        else:
            lines.append(
                f"  [PDF too big for this mail: {name}, {len(data) // 1024} KB "
                "— download via the ERP link]"
            )
    lines.append("")
    return lines


# All styles are inline: Gmail and most mobile clients drop <style> blocks,
# so the design has to be carried attribute by attribute. The design itself
# is deliberately minimal — typography, whitespace and hairline rules only;
# no fills, buttons or icons.

TAG_COLORS = {"NEW": "#1a7f37", "UPDATED": "#9a6700"}

_LABEL = (
    "font-size:11px;font-weight:600;letter-spacing:.1em;"
    "text-transform:uppercase;color:#6b7280"
)


def _wrap_html(inner, summary):
    esc = html_lib.escape
    return (
        "<!DOCTYPE html><html><body style='margin:0;padding:0;background:#ffffff'>"
        "<div style='max-width:620px;margin:0 auto;padding:40px 20px;"
        "font-family:-apple-system,\"Segoe UI\",Roboto,Helvetica,Arial,sans-serif;"
        "color:#111111'>"
        f"<div style='{_LABEL}'>CDC Monitor &middot; IIT KGP ERP</div>"
        f"<div style='font-size:22px;font-weight:600;letter-spacing:-.01em;"
        f"margin:6px 0 0'>{esc(summary)}</div>"
        "<hr style='border:none;border-top:1px solid #e5e7eb;margin:24px 0 0'>"
        + inner +
        "<hr style='border:none;border-top:1px solid #e5e7eb;margin:32px 0 10px'>"
        "<div style='font-size:11px;color:#9ca3af'>Automated alert &mdash; do not reply</div>"
        "</div></body></html>"
    )


def _item_html(record, tag, details=None, attached=None):
    deadline = record.get("deadline")
    esc = html_lib.escape
    meta = [f"Posted {esc(record.get('date', '?'))}"]
    if deadline:
        meta.append(
            f"<span style='color:#b3261e;font-weight:600'>Due {esc(str(deadline))}</span>"
        )
    else:
        meta.append("Deadline: see notice")
    if _applied_text(record):
        meta.append(esc(_applied_text(record)))
    meta.append(
        f"<a href='{esc(record.get('link', ''))}' style='color:#111111;"
        "font-weight:600;text-decoration:underline'>Open in ERP &#8594;</a>"
    )
    parts = [
        "<div style='padding:14px 0;border-bottom:1px solid #f0f1f3'>",
        "<div style='font-size:15px;font-weight:600;color:#111111'>"
        f"{esc(record.get('company', '?'))}"
        f"<span style='font-size:10px;font-weight:700;letter-spacing:.1em;"
        f"color:{TAG_COLORS.get(tag, '#6b7280')};margin-left:8px'>{esc(tag)}</span></div>",
        f"<div style='font-size:13px;color:#4b5563;margin:1px 0 5px'>"
        f"{esc(record.get('subject', '?'))}</div>",
        f"<div style='font-size:12px;color:#6b7280'>{' &nbsp;&middot;&nbsp; '.join(meta)}</div>",
    ]
    detail = (details or {}).get(record["id"]) or {}
    if detail.get("html"):
        # Detail pages straight from the ERP (their own markup, shown as-is).
        parts.append(
            "<div style='margin:12px 0 2px;padding:2px 0 2px 14px;"
            "border-left:2px solid #e5e7eb;font-size:13px;color:#374151;"
            f"overflow:auto'>{detail['html']}</div>"
        )
    elif detail.get("text"):
        snippet = detail["text"][:DETAIL_TEXT_LIMIT]
        if len(detail["text"]) > DETAIL_TEXT_LIMIT:
            snippet += "\n[… truncated, full content in ERP]"
        parts.append(
            "<pre style='margin:12px 0 2px;padding:2px 0 2px 14px;"
            "border-left:2px solid #e5e7eb;white-space:pre-wrap;"
            f"font-family:inherit;font-size:13px;color:#374151'>{esc(snippet)}</pre>"
        )
    for name, data in detail.get("attachments") or []:
        if attached is None or name in attached:
            note = f"Attached &mdash; {esc(name)} ({len(data) // 1024} KB)"
        else:
            note = (
                f"PDF too big for this mail &mdash; {esc(name)} "
                f"({len(data) // 1024} KB), download via the ERP link"
            )
        parts.append(f"<div style='margin-top:7px;font-size:12px;color:#6b7280'>{note}</div>")
    parts.append("</div>")
    return "".join(parts)


def format_alert(new, changed, details=None, attached=None):
    """Build (subject, body) for new/changed records.

    attached: set of filenames actually attached to the mail (None means
    all of them) — items whose PDF was left out say so honestly.
    """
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
                lines += _item_lines(record, tag, details, attached)
    lines.append("— CDC monitor")
    return subject, "\n".join(lines)


def format_alert_html(new, changed, details=None, attached=None):
    """HTML alternative for the alert body: a styled page, sectioned by
    NEW/UPDATED and then by category."""
    esc = html_lib.escape
    counts = []
    if new:
        counts.append(f"{len(new)} new")
    if changed:
        counts.append(f"{len(changed)} updated")

    parts = []
    for tag, records in (("NEW", new), ("UPDATED", changed)):
        if not records:
            continue
        parts.append(
            f"<div style='margin:28px 0 0;font-size:12px;font-weight:700;"
            f"letter-spacing:.1em;text-transform:uppercase;"
            f"color:{TAG_COLORS[tag]}'>{tag} ({len(records)})</div>"
        )
        for category, group in _grouped(records):
            parts.append(
                f"<div style='margin:18px 0 0;{_LABEL}'>{esc(category)} ({len(group)})</div>"
            )
            parts += [_item_html(r, tag, details, attached) for r in group]
    return _wrap_html("".join(parts), ", ".join(counts))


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
    attachments = collect_attachments(records, details)
    attached = {name for name, _ in attachments}
    subject, body = format_alert(result.new, result.changed, details, attached=attached)
    html = (
        format_alert_html(result.new, result.changed, details, attached=attached)
        if details
        else None
    )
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
