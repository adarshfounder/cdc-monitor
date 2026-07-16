"""Orchestrator: login -> fetch -> diff -> notify.

Exit code is non-zero on any failure, and a failure-alert email is
attempted before exiting so the system never fails silently.

The snapshot is saved only AFTER the alert email went out; if sending
fails, the same items are re-detected (and re-alerted) on the next run
instead of being lost.

Local end-to-end test without ERP access:
    python main.py --fixture fixtures/notices.xml --fixture fixtures/companies.xml --dry-run

Real run (needs .env / secrets):
    python main.py

On-demand company digest (one mail with every listed company + full details,
no diff, no snapshot touched):
    python main.py --company-digest
"""

import argparse
import datetime
import logging
import os
import sys

import diff
import notify
from fetch import parse_fixture

log = logging.getLogger("cdc-monitor")

# Written when main.py has already sent its own failure email, so the
# workflow-level failure step can skip a duplicate alert. Not under data/,
# so it is never committed; the runner checks out fresh each run.
FAILURE_MARKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".failure_notified")


def _today():
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


def _mark_failure_notified(path=None):
    """Signal to the workflow that a failure alert already went out."""
    path = path or FAILURE_MARKER
    try:
        with open(path, "w") as f:
            f.write(_today() + "\n")
    except OSError as e:
        log.warning("Could not write failure marker %s: %s", path, e)


# Fields attached transiently for the alert email (per-item detail-page text)
# but never persisted — a snapshot carrying detail text would make every later
# run see a field mismatch and re-alert the item as "changed".
TRANSIENT_FIELDS = ("detail",)


def _strip_transient(records_by_id):
    for record in records_by_id.values():
        for key in TRANSIENT_FIELDS:
            record.pop(key, None)


def gather_records(fixtures):
    """Fetch fresh records; return (records, session, headers).

    session/headers are None in fixture mode. In live mode the session is left
    OPEN so the caller can enrich the items it is about to email; the caller
    owns logging out (run()'s finally block). A fetch failure logs out here so
    a broken fetch never leaks a live session.
    """
    if fixtures:
        records = []
        for path in fixtures:
            records += parse_fixture(path)
        log.info("Parsed %d records from %d fixture(s)", len(records), len(fixtures))
        return records, None, None

    from erp_session import HEADERS, get_session, logout
    from fetch import fetch_all

    log.info("Logging into ERP")
    session, sso_token = get_session()
    try:
        records = fetch_all(session, sso_token, HEADERS)
    except Exception:
        logout(session, HEADERS)
        raise
    return records, session, HEADERS


def run(fixtures=None, dry_run=False):
    session = None
    headers = None
    stage = "login/fetch"
    try:
        records, session, headers = gather_records(fixtures)
        if not records:
            # A totally empty result usually means a broken/redirected
            # response, not an empty noticeboard — refuse to diff against
            # it so the snapshot is never wiped by a bad fetch.
            raise RuntimeError("Fetch returned 0 records; treating as failure")

        stage = "diff"
        result, merged = diff.detect(records)

        stage = "enrich"
        # Only the items we are about to email are worth a detail-page fetch,
        # and only when we have a live session (fixtures carry no detail page).
        if session is not None and result.has_alerts:
            from fetch import enrich_records

            to_alert = result.new + result.changed
            log.info("Fetching detail pages for %d item(s)", len(to_alert))
            enrich_records(session, headers, to_alert)

        stage = "notify"
        # Automatic runs email only when there is something to report: the
        # first run's baseline, or new/changed items. Quiet runs stay silent.
        if result.first_run:
            log.info("First run: %d existing items", result.total)
            notify.send_first_run(result.total, dry_run=dry_run)
        elif result.has_alerts:
            log.info("%d new, %d changed items", len(result.new), len(result.changed))
            notify.send_alert(result, dry_run=dry_run)
        else:
            log.info("No changes (%d items tracked)", result.total)

        stage = "snapshot"
        if dry_run:
            log.info("Dry run: snapshot not saved")
        else:
            # Drop transient detail text before persisting (see TRANSIENT_FIELDS).
            _strip_transient(merged)
            diff.save_snapshot(merged)
        return 0

    except Exception as e:
        log.exception("Monitor failed during %s", stage)
        notify.send_failure(stage, e, dry_run=dry_run)
        if not dry_run:
            # main.py already emailed this failure; tell the workflow so it
            # doesn't send a second, vaguer alert for the same run.
            _mark_failure_notified()
        return 1

    finally:
        # Sign out of any live session, whatever happened above.
        if session is not None:
            from erp_session import logout

            try:
                logout(session, headers)
            except Exception:
                log.warning("Logout failed", exc_info=True)


def run_company_digest(fixtures=None, dry_run=False):
    """Fetch the whole company listing and email it all in one digest.

    Unlike run(), this ignores the snapshot entirely: it reports every company
    currently listed (not just new/changed ones) and never saves state. Every
    company is enriched with its detail page so the mail is self-contained.
    """
    session = None
    headers = None
    stage = "login/fetch"
    try:
        records, session, headers = gather_records(fixtures)
        companies = [r for r in records if r.get("source") == "company"]
        if not companies:
            raise RuntimeError("Fetch returned 0 companies; treating as failure")

        stage = "enrich"
        if session is not None:
            from fetch import enrich_records

            log.info("Fetching detail pages for %d compan(ies)", len(companies))
            enrich_records(session, headers, companies)

        stage = "notify"
        log.info("Sending company digest: %d companies", len(companies))
        notify.send_digest(companies, dry_run=dry_run)
        return 0

    except Exception as e:
        log.exception("Company digest failed during %s", stage)
        notify.send_failure(stage, e, dry_run=dry_run)
        if not dry_run:
            _mark_failure_notified()
        return 1

    finally:
        if session is not None:
            from erp_session import logout

            try:
                logout(session, headers)
            except Exception:
                log.warning("Logout failed", exc_info=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="ERP CDC monitor: login -> fetch -> diff -> notify")
    parser.add_argument(
        "--fixture",
        action="append",
        metavar="FILE",
        help="use saved XML fixture(s) instead of the live ERP (repeatable)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print emails instead of sending, and do not save the snapshot",
    )
    parser.add_argument(
        "--company-digest",
        action="store_true",
        help="email every listed company with full details in one mail; "
        "no diff, snapshot untouched",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    if args.company_digest:
        return run_company_digest(fixtures=args.fixture, dry_run=args.dry_run)
    return run(fixtures=args.fixture, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
