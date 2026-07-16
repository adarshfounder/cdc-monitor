import pytest

import notify
from diff import DiffResult
from notify import (
    ConfigError,
    _clean_detail,
    _config,
    _digest_status,
    _grouped,
    format_alert,
    format_alert_html,
    format_digest,
    format_digest_html,
    format_failure,
    format_first_run,
)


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
    assert "COMPANIES" in body
    assert "[NEW] Acme" in body
    assert "Deadline: 2025-07-03 23:59" in body


def test_alert_body_omits_link():
    _, body = format_alert([record("a", "Acme")], [])
    assert "https://example.test/jd" not in body
    assert "http" not in body


def test_alert_body_extracts_all_details():
    _, body = format_alert([record("a", "Acme")], [])
    for line in (
        "Company:  Acme",
        "Subject:  SDE Intern",
        "Type:     COMPANY",
        "Source:   company",
        "Posted:   2025-07-01 09:00",
        "Deadline: 2025-07-03 23:59",
        "Applied:  N",
    ):
        assert line in body


def test_alert_orders_companies_before_notices():
    notice = record(
        "n", "Notice Co", subject="Placement talk",
        source="notice", type="PLACEMENT", deadline=None, applied=None,
    )
    company = record("c", "Real Co")
    _, body = format_alert([notice, company], [])
    # Company block must appear before the notice block regardless of input order.
    assert body.index("Real Co") < body.index("Notice Co")


def test_alert_skips_empty_fields_for_notices():
    notice = record(
        "n", "Notice Co", source="notice", type="NOTICE",
        deadline=None, applied=None,
    )
    _, body = format_alert([notice], [])
    assert "Deadline: see notice" in body
    assert "Applied:" not in body


def test_alert_subject_mixed_and_truncated():
    new = [record(str(i), f"Co{i}") for i in range(4)]
    changed = [record("x", "Changed Co")]
    subject, body = format_alert(new, changed)
    assert subject == "[CDC] 4 new, 1 updated: Co0, Co1, Co2, +2 more"
    assert "[UPDATED] Changed Co" in body


def test_grouped_source_then_status_priority():
    # company NEW, company UPDATED, notice NEW, notice UPDATED — in that order.
    cn = record("cn", "Comp New")
    cu = record("cu", "Comp Upd")
    nn = record("nn", "Notice New", source="notice")
    nu = record("nu", "Notice Upd", source="notice")
    order = [r["id"] for r, _ in _grouped([cn, nn], [cu, nu])]
    assert order == ["cn", "cu", "nn", "nu"]


def test_alert_companies_section_before_notices_section():
    company = record("c", "Real Co")
    notice = record("n", "Notice Co", source="notice", deadline=None, applied=None)
    _, body = format_alert([notice, company], [])
    assert body.index("COMPANIES") < body.index("NOTICES")
    assert body.index("Real Co") < body.index("Notice Co")


def test_clean_detail_joins_and_drops_redundant():
    raw = "Type\n: INTERNSHIP\nSubject\n: CV Submission\nCompany\n: Optiver\nApply by 6 PM."
    cleaned = _clean_detail(raw)
    # colon-continuation lines joined, redundant Type/Subject/Company dropped
    assert cleaned == ["Apply by 6 PM."]


def test_alert_html_structure_and_priority():
    company = record("c", "Real Co")
    notice = record("n", "Notice Co", source="notice",
                    detail="Apply here: https://forms.gle/abc")
    html = format_alert_html([notice, company], [])
    assert "Companies" in html and "Notices" in html
    # company card rendered before notice card
    assert html.index("Real Co") < html.index("Notice Co")
    # NEW badge present, and prose URL linkified
    assert ">NEW<" in html
    assert '<a href="https://forms.gle/abc"' in html


def test_alert_html_escapes_untrusted_text():
    rec = record("x", "Evil <script>", detail="<b>bold</b> & co")
    html = format_alert_html([rec], [])
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "&lt;b&gt;bold&lt;/b&gt;" in html


def test_alert_missing_deadline_falls_back():
    _, body = format_alert([record("a", "Acme", deadline=None)], [])
    assert "Deadline: see notice" in body


def test_alert_renders_detail_block():
    rec = record("a", "Acme", detail="CTC: 18 LPA\nCGPA Cutoff: 7.5")
    _, body = format_alert([rec], [])
    assert "Details:" in body
    assert "CTC: 18 LPA" in body
    assert "CGPA Cutoff: 7.5" in body


def test_alert_no_detail_block_when_absent():
    _, body = format_alert([record("a", "Acme")], [])
    assert "Details:" not in body


def test_digest_lists_every_company_with_details():
    recs = [
        record("a", "Acme", detail="CTC: 18 LPA"),
        record("b", "Globex", applied="Y"),
    ]
    subject, body = format_digest(recs)
    assert subject == "[CDC] Company digest (2 companies)"
    assert "ALL COMPANIES" in body
    # both companies present, full fields and detail block rendered
    assert "Acme" in body and "Globex" in body
    assert "CTC: 18 LPA" in body
    assert "Deadline: 2025-07-03 23:59" in body


def test_digest_status_reflects_applied():
    assert _digest_status(record("a", "Acme", applied="N")) == "OPEN"
    assert _digest_status(record("a", "Acme", applied="")) == "OPEN"
    assert _digest_status(record("a", "Acme", applied=None)) == "OPEN"
    assert _digest_status(record("a", "Acme", applied="Y")) == "APPLIED"


def test_digest_html_renders_and_escapes():
    html = format_digest_html([record("x", "Evil <script>", applied="Y")])
    assert "All Companies" in html
    assert ">APPLIED<" in html
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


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


def test_send_uses_smtp_ssl(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent["host"], sent["port"] = host, port

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, password):
            sent["login"] = (user, password)

        def send_message(self, msg):
            sent["subject"] = msg["Subject"]
            sent["to"] = msg["To"]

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
