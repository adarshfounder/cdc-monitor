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
import re
import sys
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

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
NOTICE_PDF_URL = "https://erp.iitkgp.ac.in/TrainingPlacementSSO/AdmFilePDF.htm?type=NOTICE&year={}&id={}"
JNF_PDF_URL = (
    "https://erp.iitkgp.ac.in/TrainingPlacementSSO/AdmFilePDF.htm"
    "?type=JNF&year={}&jnf_id={}&com_id={}"
)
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

            if roll_number:
                link = JD_URL.format(jnf_id, com_id, year, roll_number)
            else:
                link = COMPANY_DETAILS_URL.format(year, com_id)

            records.append(
                {
                    "id": f"company_{jnf_id}_{com_id}_{year}",
                    "source": "company",
                    "type": "COMPANY",
                    "company": name,
                    "subject": role,
                    "date": _safe_text(row.find("cell[10]")),
                    # ASSUMPTION: end date format is "YYYY-MM-DD HH:MM"
                    # (mftp parses it with that strptime format).
                    "deadline": _safe_text(row.find("cell[11]"), None),
                    "link": link,
                    "applied": _safe_text(row.find("cell[9]"), "N"),
                }
            )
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


# --- Per-record detail enrichment ---------------------------------------------
# Fetched only for new/changed records (after diff), never for the whole
# listing, so scheduled runs stay light on the ERP.

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # skip anything bigger; ERP link remains


def _download_pdf(session, url, headers):
    """Download a PDF, or None when absent/not-a-PDF/too big.

    AdmFilePDF.htm serves an HTML error page when there is no attachment,
    hence the %PDF magic check (mftp attaches blindly; we don't).
    """
    r = session.get(url, headers=headers, stream=True)
    data = b""
    for chunk in r.iter_content(4096):
        data += chunk
        if len(data) > MAX_ATTACHMENT_BYTES:
            log.warning("Attachment at %s exceeds %d bytes; skipping", url, MAX_ATTACHMENT_BYTES)
            return None
    if not data.startswith(b"%PDF"):
        return None
    return data


def _collapse_text(soup):
    """Flatten markup to readable text.

    Table rows become single ' | '-joined lines so the ERP's label/value
    tables (Job Profile, Other Details) stay paired instead of scattering
    labels and values across separate lines.
    """
    lines = []

    def emit(node):
        name = getattr(node, "name", None)
        if name == "tr":
            cells = [
                " ".join(cell.stripped_strings)
                for cell in node.find_all(["th", "td"], recursive=False)
            ]
            cells = [c for c in cells if c]
            if cells:
                lines.append(" | ".join(cells))
            return
        if name is None:  # text node
            text = node.strip()
            if text:
                lines.append(text)
            return
        for child in node.children:
            emit(child)

    emit(soup)
    return "\n".join(lines)


def _sanitize(root, base_url):
    """Make an ERP page fragment safe/useful to embed in an email, in place.

    Drops scripts, styles and form controls; rewrites relative links to
    absolute ERP URLs; unwraps javascript: pseudo-links (dead in a mail).
    """
    for tag in root(
        ["script", "style", "meta", "link", "iframe", "form",
         "input", "button", "select", "textarea", "img"]
    ):
        tag.decompose()
    for anchor in root.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href or href == "#" or href.lower().startswith("javascript:"):
            anchor.unwrap()
        else:
            anchor["href"] = urljoin(base_url, href)


# Per-page cap for HTML embedded in the alert mail; over the cap we fall
# back to the plain-text rendering of the same page. Generous on purpose:
# Gmail only collapses long mails behind "View entire message", so a big
# page costs one click rather than losing information.
MAX_FRAGMENT_HTML = 400 * 1024


def _fetch_fragment(session, url, headers):
    """GET one ERP detail page and return (embeddable_html, text)."""
    r = session.get(url, headers=headers)
    soup = bs(r.text, "html.parser")
    _sanitize(soup, url)
    body = soup.body or soup
    text = _collapse_text(body).strip()
    if not text:
        return None, None
    html = body.decode_contents() if soup.body else str(soup)
    if len(html) > MAX_FRAGMENT_HTML:
        html = None
    return html, text


def _safe_filename(stem):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_") or "attachment"


def fetch_notice_details(session, record, headers):
    """Body HTML/text and PDF attachment for one notice record."""
    _, notice_id, year = record["id"].split("_")
    details = {"text": None, "html": None, "attachments": []}

    url = NOTICE_CONTENT_URL.format(year, notice_id)
    r = session.get(url, headers=headers)
    soup = bs(r.text, "html.parser")
    # mftp reads the div with id='printableArea' as the notice body.
    area = soup.find("div", {"id": "printableArea"})
    if area:
        _sanitize(area, url)
        details["html"] = str(area)
        details["text"] = _collapse_text(area)

    pdf = _download_pdf(session, NOTICE_PDF_URL.format(year, notice_id), headers)
    if pdf:
        name = _safe_filename(f"{record.get('company', 'notice')}_notice_{notice_id}")
        details["attachments"].append((f"{name}.pdf", pdf))
    return details


def fetch_company_details(session, record, headers):
    """Everything the ERP shows for one company/JNF record.

    Two pages are fetched and embedded in the alert:
      * the full JNF view (TPJNFView.jsp) — Job Profile, Job Description,
        and the 'Other Details' block (stipend, tentative CTC/PPO,
        internship duration, CGPA criteria...). This is the page the ERP
        shows behind the Apply link / 'Click Here for more details'.
      * the company overview (TPComView.jsp) — eligibility note, CGPA
        cut-off, and the 'Allowed Departments and degrees' list.
    Plus the JNF PDF attachment when one exists.
    """
    parts = record["id"].split("_")
    year, com_id = parts[-1], parts[-2]
    jnf_id = "_".join(parts[1:-2])
    details = {"text": None, "html": None, "attachments": []}

    # record['link'] is the JNF view (with rollno) when ERP_ROLL_NUMBER is
    # configured, else already the company overview — don't fetch it twice.
    urls = [record["link"]]
    overview_url = COMPANY_DETAILS_URL.format(year, com_id)
    if overview_url != record["link"]:
        urls.append(overview_url)

    texts, htmls = [], []
    for url in urls:
        try:
            html, text = _fetch_fragment(session, url, headers)
        except Exception as e:
            log.warning("Could not fetch company page %s: %s", url, e)
            continue
        if text:
            texts.append(text)
        if html:
            htmls.append(html)

    # Cap is a safety valve only; real JNF + overview pages sit well below it.
    details["text"] = "\n\n".join(texts)[:40000] or None
    if htmls:
        details["html"] = "<hr>".join(htmls)

    pdf = _download_pdf(session, JNF_PDF_URL.format(year, jnf_id, com_id), headers)
    if pdf:
        name = _safe_filename(f"{record.get('company', 'company')}_JNF_{jnf_id}")
        details["attachments"].append((f"{name}.pdf", pdf))
    return details


def fetch_details(session, record, headers):
    """Dispatch enrichment by record source."""
    if record["source"] == "notice":
        return fetch_notice_details(session, record, headers)
    return fetch_company_details(session, record, headers)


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
