import main
from diff import DiffResult


def _stub_run(monkeypatch, result):
    """Wire run() so it reaches the notify stage without ERP/disk access."""
    calls = []
    monkeypatch.setattr(main, "gather_records", lambda fixtures: [{"id": "x"}])
    monkeypatch.setattr(main.diff, "detect", lambda *a, **k: (result, {}))
    monkeypatch.setattr(main.diff, "save_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(main.notify, "send_alert",
                        lambda *a, **k: calls.append(("alert",)))
    monkeypatch.setattr(main.notify, "send_first_run",
                        lambda total, dry_run=False: calls.append(("first_run", total)))
    return calls


def test_quiet_run_sends_no_mail(monkeypatch):
    calls = _stub_run(monkeypatch, DiffResult(first_run=False, total=5))
    assert main.run(fixtures=["ignored"]) == 0
    assert calls == []


def test_new_items_send_alert(monkeypatch):
    result = DiffResult(first_run=False, new=[{"id": "n"}], changed=[], total=3)
    calls = _stub_run(monkeypatch, result)
    assert main.run(fixtures=["ignored"]) == 0
    assert calls == [("alert",)]


def test_first_run_sends_baseline(monkeypatch):
    calls = _stub_run(monkeypatch, DiffResult(first_run=True, total=9))
    assert main.run(fixtures=["ignored"]) == 0
    assert calls == [("first_run", 9)]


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
