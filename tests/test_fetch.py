import os

import fetch
from fetch import parse_companies, parse_fixture, parse_notices

FIXTURES = os.path.join(os.path.dirname(__file__), "..", "fixtures")


def fixture_path(name):
    return os.path.join(FIXTURES, name)


def read_fixture(name):
    with open(fixture_path(name)) as f:
        return f.read()


def test_parse_notices_fixture():
    records = parse_notices(read_fixture("notices.xml"))
    assert len(records) == 3

    first = records[0]
    assert first["id"] == "notice_82_2025"
    assert first["source"] == "notice"
    assert first["type"] == "INTERNSHIP"
    assert first["company"] == "ACME ANALYTICS PVT LTD"
    assert "Data Science Intern" in first["subject"]
    assert first["date"] == "02-07-2025 10:15"
    assert first["deadline"] is None
    assert first["link"] == (
        "https://erp.iitkgp.ac.in/TrainingPlacementSSO/ShowContent.jsp?year=2025&id=82"
    )

    assert records[1]["type"] == "PLACEMENT"
    assert records[2]["id"] == "notice_80_2025"


def test_parse_companies_fixture():
    # 'link' is what gets persisted to the (possibly public) snapshot, so it
    # must never carry the roll number, regardless of roll_number being set.
    records = parse_companies(read_fixture("companies.xml"), roll_number="24XX12345")
    assert len(records) == 3

    acme = records[0]
    assert acme["id"] == "company_JNF101_C101_2025"
    assert acme["company"] == "Acme Analytics"
    assert acme["subject"] == "Data Science Intern"
    assert acme["date"] == "2025-07-02 09:00"
    assert acme["deadline"] == "2025-07-04 23:59"
    assert acme["applied"] == "N"
    assert "TPComView.jsp" in acme["link"]
    assert "rollno" not in acme["link"]

    # The roll-number-specific JD link lives only in transient 'detail_link'
    # (main.TRANSIENT_FIELDS strips it before the snapshot is ever saved).
    assert "jnf_id=JNF101" in acme["detail_link"]
    assert "com_id=C101" in acme["detail_link"]
    assert "rollno=24XX12345" in acme["detail_link"]

    assert records[1]["applied"] == "Y"


def test_parse_companies_without_roll_number_uses_details_link():
    records = parse_companies(read_fixture("companies.xml"))
    assert "TPComView.jsp" in records[0]["link"]
    assert "rollno" not in records[0]["link"]
    assert "detail_link" not in records[0]


def test_empty_fixture():
    assert parse_fixture(fixture_path("empty.xml")) == []


def test_fixture_kind_autodetect():
    notices = parse_fixture(fixture_path("notices.xml"))
    companies = parse_fixture(fixture_path("companies.xml"))
    assert {r["source"] for r in notices} == {"notice"}
    assert {r["source"] for r in companies} == {"company"}


def test_malformed_company_row_is_skipped():
    xml = """<?xml version="1.0"?>
    <rows>
      <row>
        <cell><![CDATA[no anchor here]]></cell>
        <cell/><cell/>
        <cell><![CDATA[garbage without quotes]]></cell>
        <cell/><cell/><cell/><cell/><cell/><cell/><cell/><cell/>
      </row>
      <row>
        <cell><![CDATA[<a href='x'>Good Corp</a>]]></cell>
        <cell/><cell/>
        <cell><![CDATA[f('Role','x','g("J1","C1","2025")')]]></cell>
        <cell/><cell/><cell/><cell/>
        <cell><![CDATA[N]]></cell>
        <cell><![CDATA[2025-07-01 09:00]]></cell>
        <cell><![CDATA[2025-07-03 23:59]]></cell>
        <cell/>
      </row>
    </rows>"""
    records = parse_companies(xml)
    assert len(records) == 1
    assert records[0]["company"] == "Good Corp"


def test_fetch_notices_request_sequence(monkeypatch):
    """fetch_notices must prime TPStudent.jsp with the ssoToken, then read
    Notice.jsp and the notices data endpoint."""
    calls = []

    class FakeResponse:
        text = read_fixture("notices.xml")

    class FakeSession:
        def post(self, url, data=None, headers=None):
            calls.append(("POST", url, data))
            return FakeResponse()

        def get(self, url, headers=None):
            calls.append(("GET", url, None))
            return FakeResponse()

    records = fetch.fetch_notices(FakeSession(), "sso123", headers={})
    assert len(records) == 3
    assert calls[0] == (
        "POST",
        fetch.TPSTUDENT_URL,
        {"ssoToken": "sso123", "menu_id": 11, "module_id": 26},
    )
    assert calls[1][1] == fetch.NOTICEBOARD_URL
    assert calls[2][1] == fetch.NOTICES_URL


# --- detail-page extraction ---------------------------------------------------

def test_extract_detail_table_pairs():
    html = """
    <html><body>
      <script>ignore()</script>
      <table>
        <tr><td>CTC</td><td>18 LPA</td></tr>
        <tr><td>CGPA Cutoff</td><td>7.5</td></tr>
        <tr><td>Eligible Branches</td><td>CSE, ECE</td></tr>
      </table>
    </body></html>
    """
    text = fetch._extract_detail(html)
    assert "CTC: 18 LPA" in text
    assert "CGPA Cutoff: 7.5" in text
    assert "Eligible Branches: CSE, ECE" in text
    assert "ignore()" not in text


def test_extract_detail_prose_dedup_and_cap():
    body = "Line A\nLine A\nLine B"
    text = fetch._extract_detail(f"<html><body><p>{body}</p></body></html>")
    # consecutive duplicate lines collapse
    assert text.count("Line A") == 1
    assert "Line B" in text

    long = "<p>" + ("x" * 5000) + "</p>"
    capped = fetch._extract_detail(f"<html><body>{long}</body></html>", max_chars=100)
    assert len(capped) <= 100 + len("\n…(truncated)")
    assert capped.endswith("…(truncated)")


def test_enrich_records_attaches_detail_best_effort():
    class FakeResp:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    class FakeSession:
        def get(self, url, headers=None, timeout=None):
            if "boom" in url:
                raise RuntimeError("network down")
            return FakeResp("<table><tr><td>Role</td><td>SDE</td></tr></table>")

    records = [
        {"id": "a", "link": "http://x/ok"},
        {"id": "b", "link": "http://x/boom"},   # fetch fails, skipped
        {"id": "c"},                            # no link, skipped
    ]
    fetch.enrich_records(FakeSession(), {}, records)
    assert "Role: SDE" in records[0]["detail"]
    assert "detail" not in records[1]
    assert "detail" not in records[2]
