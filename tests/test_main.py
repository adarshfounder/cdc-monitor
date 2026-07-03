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
    detail_calls = []
    monkeypatch.setattr(main, "gather_records", lambda fixtures: (records, object()))

    def fake_details(session, recs, limit=None):
        detail_calls.append((len(recs), limit))
        return {recs[0]["id"]: {"text": "body text", "attachments": []}}

    monkeypatch.setattr(main, "gather_details", fake_details)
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

    assert main.run_test_alert("all") == 0
    assert "Acme" in sent["subject"] and "Globex" in sent["subject"]

    # Test alerts must fetch details for EVERY picked item, uncapped
    assert all(limit == count for count, limit in detail_calls)

    assert main.run_test_alert("no_such_id") == 1


def test_gather_details_respects_limit(monkeypatch):
    import fetch

    fetched = []
    monkeypatch.setattr(
        fetch, "fetch_details",
        lambda session, record, headers: fetched.append(record["id"]) or {},
    )
    recs = [{"id": str(i)} for i in range(5)]

    monkeypatch.setattr(main, "DETAIL_FETCH_LIMIT", 2)
    main.gather_details(object(), recs)
    assert fetched == ["0", "1"]  # scheduled runs stay capped

    fetched.clear()
    main.gather_details(object(), recs, limit=len(recs))
    assert fetched == ["0", "1", "2", "3", "4"]  # test alerts are not
