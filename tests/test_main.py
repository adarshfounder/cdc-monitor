import main
from diff import DiffResult


def test_digest_due_and_mark(tmp_path):
    path = str(tmp_path / "last_digest.txt")
    assert main._digest_due(path) is True
    main._mark_email_sent(path)
    assert main._digest_due(path) is False


def _stub_run(monkeypatch, tmp_path, result):
    """Wire run() so it reaches the notify stage without ERP/disk access."""
    calls = []
    monkeypatch.setattr(main, "DIGEST_STATE_FILE", str(tmp_path / "d.txt"))
    monkeypatch.setattr(main, "gather_records", lambda fixtures: [{"id": "x"}])
    monkeypatch.setattr(main.diff, "detect", lambda *a, **k: (result, {}))
    monkeypatch.setattr(main.diff, "save_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(main.notify, "send_digest",
                        lambda total, dry_run=False: calls.append(("digest", total)))
    monkeypatch.setattr(main.notify, "send_alert",
                        lambda *a, **k: calls.append(("alert",)))
    monkeypatch.setattr(main.notify, "send_first_run",
                        lambda *a, **k: calls.append(("first_run",)))
    return calls


def test_quiet_run_sends_one_digest_per_day(tmp_path, monkeypatch):
    calls = _stub_run(monkeypatch, tmp_path,
                      DiffResult(first_run=False, total=5))

    assert main.run(fixtures=["ignored"]) == 0
    assert calls == [("digest", 5)]

    # Same day, still quiet: no second digest.
    calls.clear()
    assert main.run(fixtures=["ignored"]) == 0
    assert calls == []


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


def test_alert_suppresses_the_days_digest(tmp_path, monkeypatch):
    result = DiffResult(first_run=False, new=[{"id": "n"}], changed=[], total=3)
    calls = _stub_run(monkeypatch, tmp_path, result)

    assert main.run(fixtures=["ignored"]) == 0
    assert calls == [("alert",)]

    # An alert already proved the monitor is alive today, so a later quiet
    # run must NOT also send a digest.
    calls.clear()
    monkeypatch.setattr(main.diff, "detect",
                        lambda *a, **k: (DiffResult(first_run=False, total=3), {}))
    assert main.run(fixtures=["ignored"]) == 0
    assert calls == []
