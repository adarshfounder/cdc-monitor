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
import sys

import diff
import notify
from fetch import parse_fixture

log = logging.getLogger("cdc-monitor")


def gather_records(fixtures):
    """Fetch fresh records, either from fixtures or from the live ERP."""
    if fixtures:
        records = []
        for path in fixtures:
            records += parse_fixture(path)
        log.info("Parsed %d records from %d fixture(s)", len(records), len(fixtures))
        return records

    from erp_session import HEADERS, get_session, logout
    from fetch import fetch_all

    log.info("Logging into ERP")
    session, sso_token = get_session()
    try:
        return fetch_all(session, sso_token, HEADERS)
    finally:
        # Always sign out once fetching is done — even if the fetch failed —
        # so a run never leaves a live ERP session behind.
        logout(session, HEADERS)


def run(fixtures=None, dry_run=False):
    stage = "login/fetch"
    try:
        records = gather_records(fixtures)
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
            notify.send_alert(result, dry_run=dry_run)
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
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    return run(fixtures=args.fixture, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
