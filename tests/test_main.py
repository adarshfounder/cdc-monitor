import main
from diff import DiffResult


def _stub_run(monkeypatch, result, merged=None):
    """Wire run() so it reaches the notify stage without ERP/disk access."""
    calls = []
    monkeypatch.setattr(main, "gather_records",
                        lambda fixtures: ([{"id": "x"}], None, None))
    monkeypatch.setattr(main.diff, "detect",
                        lambda *a, **k: (result, {} if merged is None else merged))
    monkeypatch.setattr(main.diff, "save_snapshot",
                        lambda records, *a, **k: calls.append(("save", records)))
    monkeypatch.setattr(main.notify, "send_alert",
                        lambda *a, **k: calls.append(("alert",)))
    monkeypatch.setattr(main.notify, "send_first_run",
                        lambda total, dry_run=False: calls.append(("first_run", total)))
    return calls


def _mail_calls(calls):
    return [c for c in calls if c[0] in ("alert", "first_run")]


def test_quiet_run_sends_no_mail(monkeypatch):
    calls = _stub_run(monkeypatch, DiffResult(first_run=False, total=5))
    assert main.run(fixtures=["ignored"]) == 0
    assert _mail_calls(calls) == []


def test_new_items_send_alert(monkeypatch):
    result = DiffResult(first_run=False, new=[{"id": "n"}], changed=[], total=3)
    calls = _stub_run(monkeypatch, result)
    assert main.run(fixtures=["ignored"]) == 0
    assert _mail_calls(calls) == [("alert",)]


def test_first_run_sends_baseline(monkeypatch):
    calls = _stub_run(monkeypatch, DiffResult(first_run=True, total=9))
    assert main.run(fixtures=["ignored"]) == 0
    assert _mail_calls(calls) == [("first_run", 9)]


def test_detail_stripped_before_snapshot(monkeypatch):
    # Records enriched with 'detail' for the email must be persisted without it.
    merged = {"n": {"id": "n", "detail": "full JNF text"}}
    result = DiffResult(first_run=False, new=[merged["n"]], changed=[], total=1)
    calls = _stub_run(monkeypatch, result, merged=merged)
    assert main.run(fixtures=["ignored"]) == 0
    saved = [c[1] for c in calls if c[0] == "save"][0]
    assert "detail" not in saved["n"]


def test_live_enriches_only_alerted(monkeypatch):
    # Live mode (session present) fetches detail pages for the alerted items.
    session = object()
    new = [{"id": "n", "link": "http://x/jd"}]
    result = DiffResult(first_run=False, new=new, changed=[], total=1)
    monkeypatch.setattr(main, "gather_records",
                        lambda fixtures: ([{"id": "n"}], session, {"H": "1"}))
    monkeypatch.setattr(main.diff, "detect", lambda *a, **k: (result, {}))
    monkeypatch.setattr(main.diff, "save_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(main.notify, "send_alert", lambda *a, **k: None)

    enriched = []
    import fetch
    monkeypatch.setattr(fetch, "enrich_records",
                        lambda s, h, recs: enriched.append((s, recs)))
    monkeypatch.setattr("erp_session.logout", lambda *a, **k: None)

    assert main.run(fixtures=None) == 0
    assert enriched == [(session, new)]


def test_company_digest_emails_all_companies(monkeypatch):
    # Only company records are digested; notices are dropped, snapshot untouched.
    records = [
        {"id": "c1", "source": "company", "company": "Acme"},
        {"id": "c2", "source": "company", "company": "Globex"},
        {"id": "n1", "source": "notice", "company": "Notice Co"},
    ]
    monkeypatch.setattr(main, "gather_records", lambda fixtures: (records, None, None))
    sent = []
    monkeypatch.setattr(main.notify, "send_digest",
                        lambda recs, dry_run=False: sent.append(recs))

    assert main.run_company_digest(fixtures=["ignored"]) == 0
    assert [r["id"] for r in sent[0]] == ["c1", "c2"]


def test_company_digest_enriches_all_when_live(monkeypatch):
    session = object()
    companies = [{"id": "c1", "source": "company", "link": "http://x/jd"}]
    monkeypatch.setattr(main, "gather_records",
                        lambda fixtures: (companies, session, {"H": "1"}))
    monkeypatch.setattr(main.notify, "send_digest", lambda *a, **k: None)
    monkeypatch.setattr("erp_session.logout", lambda *a, **k: None)

    enriched = []
    import fetch
    monkeypatch.setattr(fetch, "enrich_records",
                        lambda s, h, recs: enriched.append((s, recs)))

    assert main.run_company_digest(fixtures=None) == 0
    assert enriched == [(session, companies)]


def test_company_digest_no_companies_is_failure(monkeypatch):
    monkeypatch.setattr(main, "gather_records",
                        lambda fixtures: ([{"id": "n", "source": "notice"}], None, None))
    sent = []
    monkeypatch.setattr(main.notify, "send_failure",
                        lambda stage, err, dry_run=False: sent.append(stage))

    assert main.run_company_digest(fixtures=["ignored"], dry_run=True) == 1
    assert sent == ["login/fetch"]


def test_failure_writes_notified_marker(tmp_path, monkeypatch):
    marker = tmp_path / ".failure_notified"
    monkeypatch.setattr(main, "FAILURE_MARKER", str(marker))
    monkeypatch.setattr(main, "gather_records",
                        lambda fixtures: (_ for _ in ()).throw(RuntimeError("boom")))
    sent = []
    monkeypatch.setattr(main.notify, "send_failure",
                        lambda stage, err, dry_run=False: sent.append(stage))

    assert main.run(fixtures=["ignored"]) == 1
    assert sent == ["login/fetch"]
    assert marker.exists()


def test_failure_marker_skipped_on_dry_run(tmp_path, monkeypatch):
    marker = tmp_path / ".failure_notified"
    monkeypatch.setattr(main, "FAILURE_MARKER", str(marker))
    monkeypatch.setattr(main, "gather_records",
                        lambda fixtures: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(main.notify, "send_failure", lambda *a, **k: None)

    assert main.run(fixtures=["ignored"], dry_run=True) == 1
    assert not marker.exists()
