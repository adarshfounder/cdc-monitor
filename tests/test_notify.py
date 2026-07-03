import pytest

import notify
from diff import DiffResult
from notify import ConfigError, _config, format_alert, format_failure, format_first_run


def record(id_, company, subject="SDE Intern", **overrides):
    base = {
        "id": id_,
        "source": "company",
        "type": "COMPANY",
        "company": company,
        "subject": subject,
        "date": "2025-07-01 09:00",
        "deadline": "2025-07-03 23:59",
        "link": "https://example.test/jd",
        "applied": "N",
    }
    base.update(overrides)
    return base


def test_alert_subject_two_new():
    subject, body = format_alert(
        [record("a", "Acme"), record("b", "Globex")], []
    )
    assert subject == "[CDC] 2 new: Acme, Globex"
    assert "NEW (2):" in body
    assert "https://example.test/jd" in body
    assert "Deadline: 2025-07-03 23:59" in body


def test_alert_subject_mixed_and_truncated():
    new = [record(str(i), f"Co{i}") for i in range(4)]
    changed = [record("x", "Changed Co")]
    subject, body = format_alert(new, changed)
    assert subject == "[CDC] 4 new, 1 updated: Co0, Co1, Co2, +2 more"
    assert "UPDATED (1):" in body
    assert "[UPDATED]" in body


def test_alert_body_sectioned_by_category():
    new = [
        record("c1", "Bain and Company"),  # source=company
        record("n1", "Acme", source="notice", type="PLACEMENT"),
        record("n2", "Globex", source="notice", type="INTERNSHIP"),
    ]
    _, body = format_alert(new, [])
    internship = body.index("Internship notices (1)")
    placement = body.index("Placement notices (1)")
    company = body.index("Company application forms (1)")
    # Fixed reading order: internships, placements, then apply forms
    assert internship < placement < company
    # Each item sits under its own category heading
    assert internship < body.index("Globex") < placement
    assert placement < body.index("Acme") < company

    html = notify.format_alert_html(new, [])
    assert "Internship notices" in html
    assert "Company application forms" in html
    assert html.index("NEW (3)") < html.index("Internship notices")


def test_alert_missing_deadline_falls_back():
    _, body = format_alert([record("a", "Acme", deadline=None)], [])
    assert "Deadline: see notice" in body


def test_first_run_and_failure_formats():
    subject, body = format_first_run(7)
    assert subject == "[CDC] Monitoring started (7 existing items)"
    assert "7 existing item(s)" in body
    assert "will NOT be alerted" in body

    subject, body = format_failure("login/fetch", ValueError("boom"))
    assert subject == "[CDC] MONITOR FAILURE (login/fetch)"
    assert "login/fetch" in body
    assert "boom" in body


def test_config_missing(monkeypatch):
    with pytest.raises(ConfigError, match="SMTP_USER, SMTP_PASS, ALERT_TO"):
        _config({})


def test_config_multiple_recipients():
    user, password, to = _config(
        {"SMTP_USER": "u@x.com", "SMTP_PASS": "p", "ALERT_TO": "a@x.com, b@x.com"}
    )
    assert to == ["a@x.com", "b@x.com"]


def test_send_dry_run_prints(capsys):
    notify.send("[CDC] subj", "body text", dry_run=True)
    out = capsys.readouterr().out
    assert "Subject: [CDC] subj" in out
    assert "body text" in out


def test_send_failure_never_raises(monkeypatch):
    def explode(*a, **k):
        raise OSError("smtp down")

    monkeypatch.setattr(notify, "send", explode)
    notify.send_failure("fetch", ValueError("original"))  # must not raise


class FakeSMTP:
    sent = {}

    def __init__(self, host, port, timeout=None):
        FakeSMTP.sent["host"], FakeSMTP.sent["port"] = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, password):
        FakeSMTP.sent["login"] = (user, password)

    def send_message(self, msg):
        FakeSMTP.sent["subject"] = msg["Subject"]
        FakeSMTP.sent["to"] = msg["To"]
        FakeSMTP.sent["msg"] = msg


def test_send_uses_smtp_ssl(monkeypatch):
    sent = FakeSMTP.sent = {}
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("SMTP_USER", "u@x.com")
    monkeypatch.setenv("SMTP_PASS", "apppass")
    monkeypatch.setenv("ALERT_TO", "me@x.com")

    result = DiffResult(first_run=False, new=[record("a", "Acme")], changed=[])
    notify.send_alert(result)

    assert sent["host"] == "smtp.gmail.com"
    assert sent["port"] == 465
    assert sent["login"] == ("u@x.com", "apppass")
    assert sent["to"] == "me@x.com"
    assert sent["subject"] == "[CDC] 1 new: Acme"


def test_send_alert_with_details_attaches_pdf_and_html(monkeypatch):
    FakeSMTP.sent = {}
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("SMTP_USER", "u@x.com")
    monkeypatch.setenv("SMTP_PASS", "apppass")
    monkeypatch.setenv("ALERT_TO", "me@x.com")

    rec = record("notice_82_2025", "Acme")
    details = {
        "notice_82_2025": {
            "text": "Apply by 04-07-2025.",
            "html": "<div id='printableArea'><p>Apply by <b>04-07-2025</b>.</p></div>",
            "attachments": [("Acme_notice_82.pdf", b"%PDF-1.4 data")],
        }
    }
    result = DiffResult(first_run=False, new=[rec], changed=[])
    notify.send_alert(result, details=details)

    msg = FakeSMTP.sent["msg"]
    attachments = list(msg.iter_attachments())
    assert [a.get_filename() for a in attachments] == ["Acme_notice_82.pdf"]
    assert attachments[0].get_content() == b"%PDF-1.4 data"

    body = msg.get_body(preferencelist=("html",))
    assert body is not None
    assert "printableArea" in body.get_content()

    plain = msg.get_body(preferencelist=("plain",)).get_content()
    assert "Apply by 04-07-2025." in plain
    assert "[attached: Acme_notice_82.pdf" in plain


def test_alert_shows_applied_status():
    _, body = format_alert([record("a", "Acme", applied="N")], [])
    assert "Applied: No" in body
    html = notify.format_alert_html([record("a", "Acme", applied="Y")], [])
    assert "Applied: Yes" in html
    # Notices have no applied flag and must not show one
    _, body = format_alert([record("n", "Acme", source="notice", applied=None)], [])
    assert "Applied:" not in body


def test_skipped_attachment_is_reported_honestly(monkeypatch):
    FakeSMTP.sent = {}
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("SMTP_USER", "u@x.com")
    monkeypatch.setenv("SMTP_PASS", "apppass")
    monkeypatch.setenv("ALERT_TO", "me@x.com")
    monkeypatch.setattr(notify, "TOTAL_ATTACHMENT_BUDGET", 100)

    recs = [record("a", "A"), record("b", "B")]
    details = {
        "a": {"text": "t", "attachments": [("a.pdf", b"x" * 80)]},
        "b": {"text": "t", "attachments": [("b.pdf", b"x" * 80)]},
    }
    notify.send_alert(DiffResult(first_run=False, new=recs, changed=[]), details=details)

    msg = FakeSMTP.sent["msg"]
    assert [a.get_filename() for a in msg.iter_attachments()] == ["a.pdf"]
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    assert "[attached: a.pdf" in plain
    assert "PDF too big for this mail: b.pdf" in plain
    html = msg.get_body(preferencelist=("html",)).get_content()
    assert "PDF too big for this mail" in html


def test_collect_attachments_respects_budget(monkeypatch):
    monkeypatch.setattr(notify, "TOTAL_ATTACHMENT_BUDGET", 100)
    recs = [record("a", "A"), record("b", "B")]
    details = {
        "a": {"attachments": [("a.pdf", b"x" * 80)]},
        "b": {"attachments": [("b.pdf", b"x" * 80)]},
    }
    kept = notify.collect_attachments(recs, details)
    assert [name for name, _ in kept] == ["a.pdf"]
