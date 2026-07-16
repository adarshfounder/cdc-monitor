"""Email delivery via Gmail SMTP (module 4 of the CDC monitor).

Message kinds, one email per run:
  * alert          — new/changed items, subject like "[CDC] 2 new: Acme, Globex"
  * first-run      — "monitoring started, N existing items"
  * digest         — every currently-listed company with full details, in one
                     mail (on-demand snapshot of the whole listing, not a diff)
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
import re
import smtplib
import sys
from email.message import EmailMessage
from html import escape as html_escape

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


def _grouped(new, changed):
    """Records in display priority: company NEW, company UPDATED, notice NEW,
    notice UPDATED. Returns a list of (record, status) pairs.
    """
    def is_company(r):
        return r.get("source") == "company"

    return (
        [(r, "NEW") for r in new if is_company(r)]
        + [(r, "UPDATED") for r in changed if is_company(r)]
        + [(r, "NEW") for r in new if not is_company(r)]
        + [(r, "UPDATED") for r in changed if not is_company(r)]
    )


def _subject(new, changed):
    counts = []
    if new:
        counts.append(f"{len(new)} new")
    if changed:
        counts.append(f"{len(changed)} updated")

    companies = []
    for record, _ in _grouped(new, changed):
        name = record.get("company", "?")
        if name not in companies:
            companies.append(name)
    shown = companies[:SUBJECT_MAX_COMPANIES]
    if len(companies) > SUBJECT_MAX_COMPANIES:
        shown.append(f"+{len(companies) - SUBJECT_MAX_COMPANIES} more")
    return f"[CDC] {', '.join(counts)}: {', '.join(shown)}"


# Detail-page keys already surfaced as structured fields above the detail
# block; echoing them inside it is just noise, so they are dropped.
_REDUNDANT_DETAIL_KEYS = {"type", "subject", "company"}


def _clean_detail(detail):
    """Tidy raw detail-page text for display.

    * join a line that is only ': value' onto the label above it
      ('Type' + ': INTERNSHIP' -> 'Type: INTERNSHIP')
    * drop blank lines and the label:value rows that merely repeat fields
      already shown (Type/Subject/Company)
    """
    merged = []
    for line in detail.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(":") and merged:
            merged[-1] = f"{merged[-1]}{s}"
        else:
            merged.append(s)

    cleaned = []
    for line in merged:
        key = line.split(":", 1)[0].strip().lower() if ":" in line else ""
        if key in _REDUNDANT_DETAIL_KEYS:
            continue
        cleaned.append(line)
    return cleaned


def _item_lines(record, status):
    """Plain-text detail block for one record (fallback part of the email)."""
    lines = [f"[{status}] {record.get('company', '?')}"]
    for label, key in ITEM_FIELDS:
        value = record.get(key)
        if key == "deadline" and not value:
            value = "see notice"
        if value in (None, ""):
            continue
        lines.append(f"  {(label + ':'):<{_LABEL_WIDTH}} {value}")

    detail = record.get("detail")
    if detail:
        lines.append("  Details:")
        lines += [f"    {dl}" for dl in _clean_detail(detail)]

    lines.append("")
    return lines


def format_alert(new, changed):
    """Build (subject, plain-text body). Grouped by source: companies first
    (new then updated), then notices (new then updated).
    """
    subject = _subject(new, changed)
    grouped = _grouped(new, changed)
    companies = [(r, s) for r, s in grouped if r.get("source") == "company"]
    notices = [(r, s) for r, s in grouped if r.get("source") != "company"]

    lines = []
    for title, group in (("COMPANIES", companies), ("NOTICES", notices)):
        if not group:
            continue
        lines.append(title)
        lines.append("=" * len(title))
        lines.append("")
        for record, status in group:
            lines += _item_lines(record, status)
    lines.append("— CDC monitor")
    return subject, "\n".join(lines)


# --- HTML rendering (the pretty part; plain text above is the fallback) -------

_URL_RE = re.compile(r"(https?://[^\s<>()]+)")

# (label, key) shown as the compact meta table on each card. Company/Type are
# implied by the card's section + colour, so they are left out here.
_META_FIELDS = [
    ("Role", "subject"),
    ("Posted", "date"),
    ("Deadline", "deadline"),
]

_COMPANY_ACCENT = "#2563eb"
_NOTICE_ACCENT = "#d97706"


def _esc(value):
    return html_escape("" if value is None else str(value), quote=True)


def _linkify(escaped_text):
    return _URL_RE.sub(
        r'<a href="\1" style="color:#2563eb;text-decoration:underline">\1</a>',
        escaped_text,
    )


# Badge colour per status. NEW/UPDATED are the alert statuses; APPLIED/OPEN
# are the digest statuses (see _digest_status). Unknown falls back to orange.
_BADGE_COLORS = {
    "NEW": "#16a34a",
    "UPDATED": "#ea580c",
    "APPLIED": "#16a34a",
    "OPEN": "#2563eb",
}


def _badge_color(status):
    return _BADGE_COLORS.get(status, "#ea580c")


def _card_html(record, status):
    accent = _COMPANY_ACCENT if record.get("source") == "company" else _NOTICE_ACCENT
    badge_bg = _badge_color(status)

    meta_rows = []
    for label, key in _META_FIELDS:
        value = record.get(key)
        if key == "deadline" and not value:
            value = "see notice"
        if value in (None, ""):
            continue
        meta_rows.append(
            '<tr>'
            '<td style="color:#6b7280;font-size:13px;padding:1px 12px 1px 0;'
            'white-space:nowrap;vertical-align:top">{}</td>'
            '<td style="color:#111827;font-size:13px;padding:1px 0">{}</td>'
            '</tr>'.format(_esc(label), _esc(value))
        )
    meta_html = (
        '<table role="presentation" style="border-collapse:collapse;margin-top:8px">'
        + "".join(meta_rows)
        + "</table>"
        if meta_rows
        else ""
    )

    detail = record.get("detail")
    detail_html = ""
    if detail:
        body = _linkify("\n".join(_esc(x) for x in _clean_detail(detail)))
        detail_html = (
            '<div style="margin-top:10px;padding:10px 12px;background:#f8fafc;'
            'border-radius:6px;color:#374151;font-size:12.5px;line-height:1.55;'
            'white-space:pre-wrap;word-break:break-word;'
            'font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace">'
            f"{body}</div>"
        )

    return (
        '<div style="border:1px solid #e5e7eb;border-left:4px solid {accent};'
        'border-radius:8px;padding:14px 16px;margin:0 0 12px;background:#ffffff">'
        '<table role="presentation" width="100%" style="border-collapse:collapse">'
        '<tr>'
        '<td style="font-size:16px;font-weight:700;color:#111827;vertical-align:middle">'
        "{company}</td>"
        '<td align="right" style="vertical-align:middle;white-space:nowrap">'
        '<span style="background:{badge};color:#ffffff;font-size:11px;font-weight:700;'
        'padding:3px 9px;border-radius:999px;letter-spacing:.4px">{status}</span>'
        "</td></tr></table>"
        "{meta}{detail}</div>"
    ).format(
        accent=accent,
        company=_esc(record.get("company", "?")),
        badge=badge_bg,
        status=status,
        meta=meta_html,
        detail=detail_html,
    )


def _section_html(title, accent, items):
    cards = "".join(_card_html(record, status) for record, status in items)
    return (
        '<div style="font-size:13px;font-weight:700;letter-spacing:.8px;'
        'text-transform:uppercase;color:{accent};margin:22px 0 12px;'
        'padding-bottom:6px;border-bottom:2px solid {accent}">{title}</div>'
        "{cards}"
    ).format(accent=accent, title=_esc(title), cards=cards)


def _wrap_html(title, summary, sections):
    """Wrap rendered card sections in the shared email chrome."""
    return (
        '<div style="margin:0;padding:24px 12px;background:#f1f5f9">'
        '<div style="max-width:640px;margin:0 auto;font-family:-apple-system,'
        "BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif\">"
        '<div style="font-size:20px;font-weight:800;color:#0f172a">{title}</div>'
        '<div style="font-size:14px;color:#64748b;margin-top:2px">{summary}</div>'
        "{sections}"
        '<div style="margin-top:24px;font-size:12px;color:#94a3b8;'
        'border-top:1px solid #e2e8f0;padding-top:12px">CDC monitor · '
        "IIT Kharagpur</div>"
        "</div></div>"
    ).format(title=_esc(title), summary=_esc(summary or "update"), sections=sections)


def format_alert_html(new, changed):
    """Full HTML alternative for the alert email."""
    grouped = _grouped(new, changed)
    companies = [(r, s) for r, s in grouped if r.get("source") == "company"]
    notices = [(r, s) for r, s in grouped if r.get("source") != "company"]

    summary = []
    if new:
        summary.append(f"{len(new)} new")
    if changed:
        summary.append(f"{len(changed)} updated")

    sections = ""
    if companies:
        sections += _section_html("Companies", _COMPANY_ACCENT, companies)
    if notices:
        sections += _section_html("Notices", _NOTICE_ACCENT, notices)

    return _wrap_html("CDC Update", " · ".join(summary), sections)


# --- Digest: all companies, full details, one mail ---------------------------

def _digest_status(record):
    """Badge for a company in the digest: APPLIED if you've applied, else OPEN."""
    applied = (record.get("applied") or "").strip().upper()
    return "OPEN" if applied in ("", "N", "NO") else "APPLIED"


def format_digest(records):
    """Build (subject, plain-text body) listing every company with full detail."""
    subject = f"[CDC] Company digest ({len(records)} companies)"
    lines = ["ALL COMPANIES", "=" * len("ALL COMPANIES"), ""]
    for record in records:
        lines += _item_lines(record, _digest_status(record))
    lines.append("— CDC monitor")
    return subject, "\n".join(lines)


def format_digest_html(records):
    """Full HTML alternative for the digest email."""
    items = [(r, _digest_status(r)) for r in records]
    sections = _section_html("All Companies", _COMPANY_ACCENT, items) if items else ""
    summary = f"{len(records)} companies currently listed"
    return _wrap_html("CDC Company Digest", summary, sections)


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


def send(subject, body, dry_run=False, html=None):
    """Send one email to ALERT_TO (plain text, plus HTML when given).

    Raises on failure.
    """
    if dry_run:
        print(f"--- DRY RUN: email not sent ---\nSubject: {subject}\n\n{body}")
        if html:
            print(f"\n--- HTML alternative ({len(html)} chars) attached ---")
        return

    user, password, to = _config()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)
    log.info("Sent email to %s: %s", ", ".join(to), subject)


def send_alert(result, dry_run=False):
    subject, body = format_alert(result.new, result.changed)
    html = format_alert_html(result.new, result.changed)
    send(subject, body, dry_run=dry_run, html=html)


def send_digest(records, dry_run=False):
    subject, body = format_digest(records)
    html = format_digest_html(records)
    send(subject, body, dry_run=dry_run, html=html)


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
