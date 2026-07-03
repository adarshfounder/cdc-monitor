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
    records = parse_companies(read_fixture("companies.xml"), roll_number="24XX12345")
    assert len(records) == 3

    acme = records[0]
    assert acme["id"] == "company_JNF101_C101_2025"
    assert acme["company"] == "Acme Analytics"
    assert acme["subject"] == "Data Science Intern"
    assert acme["date"] == "2025-07-02 09:00"
    assert acme["deadline"] == "2025-07-04 23:59"
    assert acme["applied"] == "N"
    assert "jnf_id=JNF101" in acme["link"]
    assert "com_id=C101" in acme["link"]
    assert "rollno=24XX12345" in acme["link"]

    assert records[1]["applied"] == "Y"


def test_parse_companies_without_roll_number_uses_details_link():
    records = parse_companies(read_fixture("companies.xml"))
    assert "TPComView.jsp" in records[0]["link"]
    assert "rollno" not in records[0]["link"]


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


class DetailFakeSession:
    """Serves a notice body page and a PDF depending on URL."""

    def __init__(self, pdf=b"%PDF-1.4 fake pdf bytes"):
        self.pdf = pdf
        self.urls = []

    def get(self, url, headers=None, stream=False):
        self.urls.append(url)

        class R:
            pass

        r = R()
        if "AdmFilePDF" in url:
            data = self.pdf
            r.iter_content = lambda size, d=data: iter([d])
        else:
            r.text = (
                "<html><body><div id='printableArea'>"
                "<p>Apply via ERP by <b>04-07-2025</b>.</p></div></body></html>"
            )
        return r


def test_fetch_notice_details():
    session = DetailFakeSession()
    record = {"id": "notice_82_2025", "source": "notice", "company": "Acme Analytics"}
    details = fetch.fetch_notice_details(session, record, headers={})

    assert "Apply via ERP by" in details["text"]
    assert "printableArea" in details["html"]
    assert len(details["attachments"]) == 1
    name, data = details["attachments"][0]
    assert name == "Acme_Analytics_notice_82.pdf"
    assert data.startswith(b"%PDF")
    assert "year=2025&id=82" in session.urls[0]


def test_fetch_notice_details_no_pdf():
    # AdmFilePDF returns an HTML error page when there is no attachment
    session = DetailFakeSession(pdf=b"<html>No file found</html>")
    record = {"id": "notice_82_2025", "source": "notice", "company": "Acme"}
    details = fetch.fetch_notice_details(session, record, headers={})
    assert details["attachments"] == []


def test_fetch_company_details_id_parsing():
    session = DetailFakeSession()
    record = {
        "id": "company_JNF101_C101_2025",
        "source": "company",
        "company": "Acme Analytics",
        "link": "https://erp.example/jd",
    }
    details = fetch.fetch_details(session, record, headers={})
    assert details["text"]  # JD page text captured
    assert details["attachments"][0][0].endswith(".pdf")
    # JNF PDF URL rebuilt from the record id
    assert "type=JNF&year=2025&jnf_id=JNF101&com_id=C101" in session.urls[-1]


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
