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
"""

import argparse
import logging
import os
import sys

import diff
import notify
from fetch import parse_fixture

log = logging.getLogger("cdc-monitor")

# Full details (notice body, PDFs, JD text) are fetched only for this many
# new/changed items per run; the rest still get the basic alert line. 20 is
# high enough that even a season-opening burst gets full details.
DETAIL_FETCH_LIMIT = int(os.environ.get("DETAIL_FETCH_LIMIT", "20"))


def gather_records(fixtures):
    """Fetch fresh records from fixtures or the live ERP.

    Returns (records, session) — session is None in fixture mode and is
    reused later to fetch per-item details.
    """
    if fixtures:
        records = []
        for path in fixtures:
            records += parse_fixture(path)
        log.info("Parsed %d records from %d fixture(s)", len(records), len(fixtures))
        return records, None

    from erp_session import HEADERS, get_session
    from fetch import fetch_all

    log.info("Logging into ERP")
    session, sso_token = get_session()
    return fetch_all(session, sso_token, HEADERS), session


def gather_details(session, records, limit=None):
    """Fetch body/PDF details per record; failures degrade to a basic alert."""
    from erp_session import HEADERS
    from fetch import fetch_details

    if limit is None:
        limit = DETAIL_FETCH_LIMIT
    details = {}
    for record in records[:limit]:
        try:
            details[record["id"]] = fetch_details(session, record, HEADERS)
        except Exception as e:
            log.warning("Could not fetch details for %s: %s", record["id"], e)
    return details


def run_test_alert(selector, dry_run=False):
    """Send a rich alert for EXISTING live item(s) to verify the format.

    selector: a record id (e.g. 'notice_82_2025'), a count like '2'
    (first N live records), or 'all' (every current item). Sends a real
    email with '[TEST]' in the subject; does not touch the snapshot.
    """
    records, session = gather_records(None)
    if selector == "all":
        picked = records
    elif selector.isdigit():
        picked = records[: int(selector)]
    else:
        picked = [r for r in records if r["id"] == selector]
    if not picked:
        log.error("No records match %r (have: %s)", selector, [r["id"] for r in records])
        return 1

    # Test mode is for verifying delivery: fetch COMPLETE details for every
    # picked item instead of stopping at DETAIL_FETCH_LIMIT.
    details = gather_details(session, picked, limit=len(picked))
    attachments = notify.collect_attachments(picked, details)
    attached = {name for name, _ in attachments}
    subject, body = notify.format_alert(picked, [], details, attached=attached)
    html = notify.format_alert_html(picked, [], details, attached=attached)
    notify.send("[TEST] " + subject, body, html=html, attachments=attachments, dry_run=dry_run)
    log.info("Test alert sent for %d item(s), %d attachment(s)", len(picked), len(attachments))
    return 0


def run(fixtures=None, dry_run=False):
    stage = "login/fetch"
    try:
        records, session = gather_records(fixtures)
        if not records:
            # A totally empty result usually means a broken/redirected
            # response, not an empty noticeboard — refuse to diff against
            # it so the snapshot is never wiped by a bad fetch.
            raise RuntimeError("Fetch returned 0 records; treating as failure")

        stage = "diff"
        result, merged = diff.detect(records)

        stage = "notify"
        if result.first_run:
            log.info("First run: %d existing items", result.total)
            notify.send_first_run(result.total, dry_run=dry_run)
        elif result.has_alerts:
            log.info("%d new, %d changed items", len(result.new), len(result.changed))
            details = {}
            if session is not None:
                stage = "details"
                details = gather_details(session, result.new + result.changed)
            stage = "notify"
            notify.send_alert(result, details=details, dry_run=dry_run)
        else:
            log.info("No changes (%d items tracked)", result.total)

        stage = "snapshot"
        if dry_run:
            log.info("Dry run: snapshot not saved")
        else:
            diff.save_snapshot(merged)
        return 0

    except Exception as e:
        log.exception("Monitor failed during %s", stage)
        notify.send_failure(stage, e, dry_run=dry_run)
        return 1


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
        "--test-alert",
        metavar="N_OR_ID_OR_ALL",
        help="send a rich [TEST] alert for existing live item(s): a record "
        "id, a count like '2', or 'all'; verifies body/PDF fetching end to end",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    if args.test_alert:
        return run_test_alert(args.test_alert, dry_run=args.dry_run)
    return run(fixtures=args.fixture, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
