"""CDC data retrieval (module 2 of the CDC monitor).

Fetches the CDC noticeboard and the company/application listing and
normalizes both into flat records:

    {id, source, type, company, subject, date, deadline, link, applied}

Endpoint URLs, the priming POST, and every cell-position rule below are
borrowed from metakgp/mftp (mftp/notice.py, mftp/company.py, verified
against its main branch); this is a minimal reimplementation, not a fork.

Fixture mode (no network, used by tests and for development):

    python fetch.py --fixture fixtures/notices.xml --fixture fixtures/companies.xml

Live mode (logs in via erp_session.py — the real-world local test):

    python fetch.py --live
"""

import argparse
import json
import logging
import os
import sys
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup as bs

log = logging.getLogger(__name__)

# --- ERP endpoints (from metakgp/mftp endpoints.py) -------------------------
# The 'nd' query param is a jqGrid cache-buster; mftp ships these fixed
# values in production, so they are kept verbatim.
# ASSUMPTION: rows=20 per page is enough — with a 10-minute poll we only need
# the newest handful of entries. Raise 'rows' if live testing shows gaps.
TPSTUDENT_URL = "https://erp.iitkgp.ac.in/TrainingPlacementSSO/TPStudent.jsp"
COMPANIES_URL = (
    "https://erp.iitkgp.ac.in/TrainingPlacementSSO/ERPMonitoring.htm"
    "?action=fetchData&jqqueryid=37&_search=false&nd=1448725351715"
    "&rows=20&page=1&sidx=&sord=asc&totalrows=50"
)
NOTICEBOARD_URL = "https://erp.iitkgp.ac.in/TrainingPlacementSSO/Notice.jsp"
NOTICES_URL = (
    "https://erp.iitkgp.ac.in/TrainingPlacementSSO/ERPMonitoring.htm"
    "?action=fetchData&jqqueryid=54&_search=false&nd=1448884994803"
    "&rows=20&page=1&sidx=&sord=asc&totalrows=50"
)
NOTICE_CONTENT_URL = "https://erp.iitkgp.ac.in/TrainingPlacementSSO/ShowContent.jsp?year={}&id={}"
COMPANY_DETAILS_URL = "https://erp.iitkgp.ac.in/TrainingPlacementSSO/TPComView.jsp?yop={}&com_id={}&user_type=SU"
JD_URL = (
    "https://erp.iitkgp.ac.in/TrainingPlacementSSO/TPJNFView.jsp"
    "?jnf_id={}&com_id={}&yop={}&user_type=SU&rollno={}"
)


def _safe_text(element, default="-"):
    """Stripped text of an XML element, or a default (mftp's safe_text)."""
    if element is not None and element.text:
        return element.text.strip()
    return default


def _xml_root(text):
    """Parse a jqGrid XML response tolerantly.

    mftp routes the response through BeautifulSoup's lxml-xml parser before
    ElementTree because the live ERP XML is not always well-formed; the same
    proven path is used here.
    """
    soup = bs(text, features="xml")
    return ET.fromstring(soup.prettify().encode("utf-8"))


# --- Noticeboard -------------------------------------------------------------

def parse_notices(text):
    """Parse the NOTICES_URL XML into normalized records."""
    root = _xml_root(text)
    rows = root.findall("row")
    if not rows:
        return []

    # The academic year lives in cell 8's view-link markup as the first
    # double-quoted token; mftp reads it from the first row for all rows.
    # ASSUMPTION: first double-quoted token of cell 8 is the year (mftp rule).
    year = _safe_text(rows[0].find("cell[8]")).split('"')[1].strip()

    records = []
    for row in rows:
        try:
            notice_id = _safe_text(row.find("cell[1]"))
            records.append(
                {
                    "id": f"notice_{notice_id}_{year}",
                    "source": "notice",
                    "type": _safe_text(row.find("cell[2]")),
                    "company": _safe_text(row.find("cell[4]")),
                    "subject": _safe_text(row.find("cell[3]")),
                    "date": _safe_text(row.find("cell[7]")),
                    "deadline": None,  # notices carry deadlines in prose only
                    "link": NOTICE_CONTENT_URL.format(year, notice_id),
                    "applied": None,
                }
            )
        except Exception as e:
            log.warning("Skipping malformed notice row: %s", e)
    return records


def fetch_notices(session, sso_token, headers):
    """Fetch and parse the CDC noticeboard (mftp's 3-request sequence)."""
    session.post(
        TPSTUDENT_URL,
        data=dict(ssoToken=sso_token, menu_id=11, module_id=26),
        headers=headers,
    )
    session.get(NOTICEBOARD_URL, headers=headers)
    r = session.get(NOTICES_URL, headers=headers)
    return parse_notices(r.text)


# --- Company / application listing -------------------------------------------

def parse_companies(text, roll_number=None):
    """Parse the COMPANIES_URL XML into normalized records."""
    root = _xml_root(text)

    records = []
    for row in root.findall("row"):
        try:
            # cell 1: "<a ...>Company Name</a>"
            name = _safe_text(row.find("cell[1]")).split(">")[1].split("<")[0].strip()

            # cell 4: single-quoted role, then a JS call whose double-quoted
            # args are (jnf_id, com_id, year) — exact mftp extraction.
            raw_role_cell = _safe_text(row.find("cell[4]"))
            role = raw_role_cell.split("'")[1].strip()
            jd_args = raw_role_cell.split("'")[5].split('"')
            jnf_id, com_id, year = jd_args[1], jd_args[3], jd_args[5]

            # 'link' is persisted to the snapshot (and committed to git), so it
            # never carries the roll number — the company-overview page needs
            # none. The roll-number-specific JD page (richer detail text) is
            # kept only as transient 'detail_link' (see main.TRANSIENT_FIELDS)
            # for enrich_records() to fetch from, never saved to disk.
            record = {
                "id": f"company_{jnf_id}_{com_id}_{year}",
                "source": "company",
                "type": "COMPANY",
                "company": name,
                "subject": role,
                "date": _safe_text(row.find("cell[10]")),
                # ASSUMPTION: end date format is "YYYY-MM-DD HH:MM"
                # (mftp parses it with that strptime format).
                "deadline": _safe_text(row.find("cell[11]"), None),
                "link": COMPANY_DETAILS_URL.format(year, com_id),
                "applied": _safe_text(row.find("cell[9]"), "N"),
            }
            if roll_number:
                record["detail_link"] = JD_URL.format(jnf_id, com_id, year, roll_number)
            records.append(record)
        except Exception as e:
            log.warning("Skipping malformed company row: %s", e)
    return records


def fetch_companies(session, sso_token, headers, roll_number=None):
    """Fetch and parse the company/application listing."""
    session.post(
        TPSTUDENT_URL,
        data=dict(ssoToken=sso_token, menu_id=11, module_id=26),
        headers=headers,
    )
    r = session.get(COMPANIES_URL, headers=headers)
    return parse_companies(r.text, roll_number=roll_number)


# --- Per-item detail pages ----------------------------------------------------
# The listing endpoints only carry a row's summary. Each record's 'link' points
# at a full detail page — the JNF/job-description form for companies, the notice
# body for notices — which holds the fields a student actually needs (CTC, CGPA
# cutoff, eligible branches, full instructions, etc). enrich_records() follows
# those links for the handful of items about to be emailed.

DETAIL_MAX_CHARS = 4000


def _extract_detail(html, max_chars=DETAIL_MAX_CHARS):
    """Best-effort readable text from an ERP detail page.

    Detail pages come in two shapes: label/value tables (JNF & company view)
    and prose (notice body). Two-column table rows are rendered as
    'Label: value'; otherwise the page text is flattened. Both forms carry
    layout boilerplate, so consecutive duplicate lines are dropped and the
    result is capped — enough to decide relevance without shipping the whole
    page.
    """
    soup = bs(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    pairs = []
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        cells = [c for c in cells if c]
        # A label/value row: short label, one value. Skip layout tables.
        if len(cells) == 2 and 0 < len(cells[0]) <= 60:
            pairs.append(f"{cells[0]}: {cells[1]}")

    text = "\n".join(pairs) if pairs else soup.get_text("\n", strip=True)

    deduped = []
    for line in (ln.strip() for ln in text.splitlines()):
        if line and (not deduped or deduped[-1] != line):
            deduped.append(line)
    text = "\n".join(deduped)

    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "\n…(truncated)"
    return text


def fetch_detail(session, headers, url, timeout=30):
    """Fetch one detail page and return its extracted text."""
    r = session.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    return _extract_detail(r.text)


def enrich_records(session, headers, records):
    """Attach record['detail'] (full detail-page text) to each record in place.

    Best-effort: a failed detail fetch leaves that record without 'detail'
    instead of aborting the run. 'detail' is transient — it is put in the
    alert email but stripped before the snapshot is saved, so it never
    pollutes change detection.
    """
    for record in records:
        url = record.get("detail_link") or record.get("link")
        if not url:
            continue
        try:
            record["detail"] = fetch_detail(session, headers, url)
        except Exception as e:
            log.warning("Detail fetch failed for %s: %s", record.get("id"), e)
    return records


# --- Combined entry point -----------------------------------------------------

def fetch_all(session, sso_token, headers=None):
    """Fetch noticeboard + company listing as one record list."""
    if headers is None:
        from erp_session import HEADERS
        headers = HEADERS

    roll_number = os.environ.get("ERP_ROLL_NUMBER", "").strip() or None
    records = fetch_notices(session, sso_token, headers)
    records += fetch_companies(session, sso_token, headers, roll_number=roll_number)
    log.info("Fetched %d records (notices + companies)", len(records))
    return records


def parse_fixture(path, roll_number=None):
    """Parse a saved XML fixture, auto-detecting its kind.

    Company rows have >= 10 cells, notice rows have 8 — that count picks
    the parser.
    """
    with open(path) as f:
        text = f.read()

    root = _xml_root(text)
    rows = root.findall("row")
    if not rows:
        return []
    if len(rows[0].findall("cell")) >= 10:
        return parse_companies(text, roll_number=roll_number)
    return parse_notices(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description="CDC noticeboard/company fetcher")
    parser.add_argument(
        "--fixture",
        action="append",
        metavar="FILE",
        help="parse a saved XML fixture instead of hitting the ERP (repeatable)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="log in via erp_session.py and fetch from the real ERP",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.fixture:
        records = []
        for path in args.fixture:
            records += parse_fixture(path, roll_number=os.environ.get("ERP_ROLL_NUMBER"))
    elif args.live:
        from erp_session import HEADERS, get_session

        session, sso_token = get_session()
        records = fetch_all(session, sso_token, HEADERS)
    else:
        parser.print_help()
        return 2

    json.dump(records, sys.stdout, indent=2)
    print()
    print(f"-- {len(records)} record(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
