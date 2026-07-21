"""Auto-apply layer (module 5 of the CDC monitor).

Submits "Apply with CV1" for eligible company listings the monitor has just
detected.

This is the only module that WRITES to the ERP, and the write is irreversible
(a real placement/internship application). Three guardrails gate it:

  1. OPT-IN. It runs only when the CDC_AUTO_APPLY env var is truthy. Off by
     default, so an ordinary run never applies to anything.
  2. ELIGIBILITY. Only company-source records whose listing still shows the
     application as not-yet-submitted (applied == "N") are touched; notices and
     already-applied companies are skipped.
  3. DRY-RUN. Under --dry-run nothing is submitted; each eligible item is logged
     as "WOULD apply" instead.

The actual submit request (the ERP's client-side ``applyJNF()`` handler) is not
in this repo and cannot be guessed safely — a wrong POST would fire real
applications incorrectly. It is captured once from a real browser "Apply with
CV1" (README → "Auto-apply") and dropped into the constants below. Until then
``build_apply_request`` raises :class:`ApplyNotConfigured`, so enabling the
feature before the request is filled in fails loudly per item instead of
submitting garbage.
"""

import logging
import os

log = logging.getLogger(__name__)

# --- Captured apply request (fill from a real browser submit) ----------------
# Copy these out of the request the ERP fires when you click "Apply" and pick
# CV1 (DevTools → Network → the submit request → Copy as cURL). Leave APPLY_URL
# / CV_FIELD as None until you have them: the code refuses to submit while
# unconfigured.
#
#   APPLY_URL  : the endpoint applyJNF() POSTs to. {jnf_id}/{com_id}/{year} are
#                substituted from each record; drop the placeholders you don't
#                need. Example (SHAPE ONLY, NOT REAL):
#                "https://erp.iitkgp.ac.in/TrainingPlacementSSO/TPStudentApply.jsp"
#   APPLY_METHOD: usually "POST".
#   CV_FIELD   : the form field that selects the CV (e.g. "cv_id", "resume").
#   CV1_VALUE  : the value of CV_FIELD that means CV1 in the captured request
#                (e.g. "1", "CV1", a resume id). Verify against your capture.
#   EXTRA_FIELDS: any other constant form fields the request carries.
APPLY_URL = None
APPLY_METHOD = "POST"
CV_FIELD = None
CV1_VALUE = "1"
EXTRA_FIELDS = {}


class ApplyNotConfigured(Exception):
    """Raised when auto-apply is enabled but the apply request isn't filled in."""


def auto_apply_enabled(env=None):
    """True when CDC_AUTO_APPLY is set to a truthy value."""
    env = os.environ if env is None else env
    return env.get("CDC_AUTO_APPLY", "").strip().lower() in ("1", "true", "yes", "on")


def _apply_ids(record):
    """Extract (jnf_id, com_id, year) from a company record id, or None.

    Company ids are built in fetch.py as ``company_{jnf_id}_{com_id}_{year}``.
    Returns None for anything that doesn't split cleanly into those four parts,
    so a malformed id skips instead of applying with wrong arguments.
    """
    rid = record.get("id") or ""
    parts = rid.split("_")
    if len(parts) != 4 or parts[0] != "company":
        return None
    _, jnf_id, com_id, year = parts
    if not (jnf_id and com_id and year):
        return None
    return jnf_id, com_id, year


def eligible_for_apply(record):
    """True when `record` is a company still open for application (applied 'N').

    ``applied`` comes from the listing cell: "N" = not applied, "Y" = applied.
    Missing/blank is treated as not-applied. Records with an unparseable id are
    ineligible (we can't build a correct request for them).
    """
    if record.get("source") != "company":
        return False
    if (record.get("applied") or "N").strip().upper() != "N":
        return False
    return _apply_ids(record) is not None


def build_apply_request(record):
    """Return (method, url, data) to apply to `record` with CV1.

    Raises ApplyNotConfigured until the captured request constants are filled
    in. Raises ValueError if the record's id can't yield apply arguments.
    """
    if not APPLY_URL or not CV_FIELD:
        raise ApplyNotConfigured(
            "Auto-apply is enabled but the apply request is not configured. "
            "Capture a real 'Apply with CV1' submit and fill APPLY_URL / "
            "CV_FIELD in apply.py (see README → Auto-apply)."
        )
    ids = _apply_ids(record)
    if ids is None:
        raise ValueError(f"Cannot derive apply arguments from id {record.get('id')!r}")
    jnf_id, com_id, year = ids

    url = APPLY_URL.format(jnf_id=jnf_id, com_id=com_id, year=year)
    data = {
        "jnf_id": jnf_id,
        "com_id": com_id,
        "year": year,
        CV_FIELD: CV1_VALUE,
    }
    data.update(EXTRA_FIELDS)
    return APPLY_METHOD, url, data


def submit_application(session, headers, record, timeout=30):
    """Fire the CV1 application for one record. Returns True on HTTP success.

    Isolated so the irreversible network call has exactly one home; everything
    else in this module is pure/gating logic that tests can exercise without a
    live ERP.
    """
    method, url, data = build_apply_request(record)
    resp = session.request(method, url, data=data, headers=headers, timeout=timeout)
    resp.raise_for_status()
    log.info("Applied with CV1: %s (%s)", record.get("company", "?"), record.get("id"))
    return True


def apply_records(session, headers, records, dry_run=False):
    """Apply with CV1 to every eligible record; annotate each in place.

    Sets ``record['apply_result']`` to a short human string ("applied",
    "would apply (dry-run)", "not configured", or "failed: ...") for the ones we
    acted on, so the alert email can report the outcome. ``apply_result`` is
    transient — main.py strips it before the snapshot is saved.

    Never raises: a single failed submit is caught and recorded so it can't
    abort the run or block the other applications.
    """
    acted = []
    for record in records:
        if not eligible_for_apply(record):
            continue

        if dry_run:
            log.info("WOULD apply with CV1: %s (%s)", record.get("company", "?"), record.get("id"))
            record["apply_result"] = "would apply (dry-run)"
            acted.append(record)
            continue

        try:
            submit_application(session, headers, record)
            record["apply_result"] = "applied"
        except ApplyNotConfigured as e:
            log.warning("Auto-apply not configured: %s", e)
            record["apply_result"] = "not configured"
        except Exception as e:  # noqa: BLE001 — one bad apply must not sink the run
            log.warning("Apply failed for %s: %s", record.get("id"), e)
            record["apply_result"] = f"failed: {e}"
        acted.append(record)
    return acted
