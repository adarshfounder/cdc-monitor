import json

from diff import compare, detect, load_snapshot, merge, save_snapshot


def record(id_, **overrides):
    base = {
        "id": id_,
        "source": "company",
        "type": "COMPANY",
        "company": "Acme",
        "subject": "SDE Intern",
        "date": "2025-07-01 09:00",
        "deadline": "2025-07-03 23:59",
        "link": "https://example.test/jd",
        "applied": "N",
    }
    base.update(overrides)
    return base


def test_first_run_reports_total_but_no_alerts():
    result = compare(None, [record("a"), record("b")])
    assert result.first_run
    assert result.new == []
    assert result.changed == []
    assert result.total == 2
    assert not result.has_alerts


def test_no_changes():
    previous = {"a": record("a"), "b": record("b")}
    result = compare(previous, [record("a"), record("b")])
    assert not result.first_run
    assert not result.has_alerts
    assert result.total == 2


def test_one_new_item():
    previous = {"a": record("a")}
    fresh = [record("a"), record("b", company="Globex")]
    result = compare(previous, fresh)
    assert [r["id"] for r in result.new] == ["b"]
    assert result.changed == []
    assert result.total == 2


def test_changed_item():
    previous = {"a": record("a")}
    fresh = [record("a", deadline="2025-07-05 23:59")]
    result = compare(previous, fresh)
    assert result.new == []
    assert [r["id"] for r in result.changed] == ["a"]


def test_applied_flip_is_not_a_change():
    previous = {"a": record("a", applied="N")}
    result = compare(previous, [record("a", applied="Y")])
    assert not result.has_alerts


def test_disappeared_record_is_kept_and_not_realerted():
    previous = {"old": record("old")}
    fresh = [record("new")]
    merged = merge(previous, fresh)
    assert set(merged) == {"old", "new"}

    # 'old' scrolls back into the window later: still not new
    result = compare(merged, [record("old"), record("new")])
    assert not result.has_alerts


def test_detect_and_save_roundtrip(tmp_path):
    path = str(tmp_path / "data" / "snapshot.json")

    # first run
    result, merged = detect([record("a")], path=path)
    assert result.first_run
    save_snapshot(merged, path=path)

    # second run with one addition
    result, merged = detect([record("a"), record("b")], path=path)
    assert not result.first_run
    assert [r["id"] for r in result.new] == ["b"]
    save_snapshot(merged, path=path)

    stored = load_snapshot(path)
    assert set(stored) == {"a", "b"}

    # snapshot file is valid, versioned JSON
    with open(path) as f:
        raw = json.load(f)
    assert raw["version"] == 1
    assert "updated_at" in raw
