import main
import notify


def test_run_test_alert_sends_marked_email(monkeypatch):
    records = [
        {
            "id": "notice_82_2025",
            "source": "notice",
            "type": "INTERNSHIP",
            "company": "Acme",
            "subject": "Opening",
            "date": "02-07-2025 10:15",
            "deadline": None,
            "link": "https://erp.example/n",
            "applied": None,
        },
        {
            "id": "company_J1_C1_2025",
            "source": "company",
            "type": "COMPANY",
            "company": "Globex",
            "subject": "Intern",
            "date": "x",
            "deadline": "y",
            "link": "https://erp.example/c",
            "applied": "N",
        },
    ]
    sent = {}
    monkeypatch.setattr(main, "gather_records", lambda fixtures: (records, object()))
    monkeypatch.setattr(
        main, "gather_details",
        lambda session, recs: {recs[0]["id"]: {"text": "body text", "attachments": []}},
    )
    monkeypatch.setattr(
        notify, "send",
        lambda subject, body, html=None, attachments=None, dry_run=False: sent.update(
            subject=subject, body=body, html=html, attachments=attachments
        ),
    )

    assert main.run_test_alert("notice_82_2025") == 0
    assert sent["subject"].startswith("[TEST] [CDC] 1 new: Acme")
    assert "body text" in sent["body"]

    assert main.run_test_alert("2") == 0
    assert "Acme" in sent["subject"] and "Globex" in sent["subject"]

    assert main.run_test_alert("no_such_id") == 1
