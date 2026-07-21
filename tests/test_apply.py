import apply


def company(applied="N", rid="company_JNF101_C101_2025", **extra):
    rec = {"id": rid, "source": "company", "company": "Acme", "applied": applied}
    rec.update(extra)
    return rec


# --- gating ------------------------------------------------------------------

def test_auto_apply_enabled_truthy_values():
    for v in ("1", "true", "TRUE", "yes", "on"):
        assert apply.auto_apply_enabled({"CDC_AUTO_APPLY": v})
    for v in ("", "0", "false", "no", "off"):
        assert not apply.auto_apply_enabled({"CDC_AUTO_APPLY": v})
    assert not apply.auto_apply_enabled({})


def test_eligible_only_open_companies():
    assert apply.eligible_for_apply(company(applied="N"))
    assert apply.eligible_for_apply(company(applied=None))       # blank == not applied
    assert not apply.eligible_for_apply(company(applied="Y"))    # already applied
    assert not apply.eligible_for_apply({"id": "notice_1_2025", "source": "notice"})
    assert not apply.eligible_for_apply(company(rid="company_bad"))  # unparseable id


def test_apply_ids_parse():
    assert apply._apply_ids(company()) == ("JNF101", "C101", "2025")
    assert apply._apply_ids(company(rid="company_JNF101_C101")) is None
    assert apply._apply_ids({"id": "notice_1_2025"}) is None


# --- request building --------------------------------------------------------

def test_build_request_unconfigured_raises(monkeypatch):
    monkeypatch.setattr(apply, "APPLY_URL", None)
    monkeypatch.setattr(apply, "CV_FIELD", None)
    try:
        apply.build_apply_request(company())
        assert False, "expected ApplyNotConfigured"
    except apply.ApplyNotConfigured:
        pass


def test_build_request_configured(monkeypatch):
    monkeypatch.setattr(apply, "APPLY_URL", "https://erp/apply?com={com_id}")
    monkeypatch.setattr(apply, "CV_FIELD", "cv_id")
    monkeypatch.setattr(apply, "CV1_VALUE", "1")
    method, url, data = apply.build_apply_request(company())
    assert method == "POST"
    assert url == "https://erp/apply?com=C101"
    assert data["jnf_id"] == "JNF101"
    assert data["com_id"] == "C101"
    assert data["year"] == "2025"
    assert data["cv_id"] == "1"


# --- apply_records orchestration ---------------------------------------------

class FakeResp:
    def raise_for_status(self):
        pass


class FakeSession:
    def __init__(self):
        self.calls = []

    def request(self, method, url, data=None, headers=None, timeout=None):
        self.calls.append((method, url, data))
        return FakeResp()


def test_dry_run_never_submits():
    sess = FakeSession()
    recs = [company()]
    acted = apply.apply_records(sess, {}, recs, dry_run=True)
    assert sess.calls == []
    assert recs[0]["apply_result"] == "would apply (dry-run)"
    assert acted == recs


def test_skips_ineligible_and_applies_eligible(monkeypatch):
    monkeypatch.setattr(apply, "APPLY_URL", "https://erp/apply")
    monkeypatch.setattr(apply, "CV_FIELD", "cv_id")
    sess = FakeSession()
    recs = [
        company(applied="N", rid="company_J1_C1_2025", company="Open"),
        company(applied="Y", rid="company_J2_C2_2025", company="Done"),
        {"id": "notice_9_2025", "source": "notice"},
    ]
    apply.apply_records(sess, {}, recs)
    assert len(sess.calls) == 1                       # only the open company
    assert recs[0]["apply_result"] == "applied"
    assert "apply_result" not in recs[1]
    assert "apply_result" not in recs[2]


def test_unconfigured_records_not_configured(monkeypatch):
    monkeypatch.setattr(apply, "APPLY_URL", None)
    monkeypatch.setattr(apply, "CV_FIELD", None)
    sess = FakeSession()
    recs = [company()]
    apply.apply_records(sess, {}, recs)
    assert sess.calls == []
    assert recs[0]["apply_result"] == "not configured"


def test_submit_failure_recorded_not_raised(monkeypatch):
    monkeypatch.setattr(apply, "APPLY_URL", "https://erp/apply")
    monkeypatch.setattr(apply, "CV_FIELD", "cv_id")

    class BoomSession:
        def request(self, *a, **k):
            raise RuntimeError("network down")

    recs = [company()]
    apply.apply_records(BoomSession(), {}, recs)       # must not raise
    assert recs[0]["apply_result"].startswith("failed:")
