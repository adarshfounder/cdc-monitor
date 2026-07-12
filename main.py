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
import datetime
import logging
import os
import sys

import diff
import notify
from fetch import parse_fixture

log = logging.getLogger("cdc-monitor")

# Tracks the date (UTC) of the last day an email went out, so a "still alive"
# digest is sent at most once per quiet day. Lives under data/ so the workflow
# commits it back alongside the snapshot and it survives across runs.
DIGEST_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "last_digest.txt")

# Written when main.py has already sent its own failure email, so the
# workflow-level failure step can skip a duplicate alert. Not under data/,
# so it is never committed; the runner checks out fresh each run.
FAILURE_MARKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".failure_notified")


def _mark_failure_notified(path=None):
    """Signal to the workflow that a failure alert already went out."""
    path = path or FAILURE_MARKER
    try:
        with open(path, "w") as f:
            f.write(_today() + "\n")
    except OSError as e:
        log.warning("Could not write failure marker %s: %s", path, e)


def _today():
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


def _digest_due(path=None):
    """True when no email has gone out yet today."""
    path = path or DIGEST_STATE_FILE
    try:
        with open(path) as f:
            return f.read().strip() != _today()
    except FileNotFoundError:
        return True


def _mark_email_sent(path=None):
    """Record that an email went out today (suppresses the day's digest)."""
    path = path or DIGEST_STATE_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(_today() + "\n")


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
        sent_mail = False
        if result.first_run:
            log.info("First run: %d existing items", result.total)
            notify.send_first_run(result.total, dry_run=dry_run)
            sent_mail = True
        elif result.has_alerts:
            log.info("%d new, %d changed items", len(result.new), len(result.changed))
            notify.send_alert(result, dry_run=dry_run)
            sent_mail = True
        elif _digest_due():
            # Nothing changed, but no mail has gone out today: send a short
            # daily digest so silence never looks like a broken monitor.
            log.info("Daily digest: %d items tracked", result.total)
            notify.send_digest(result.total, dry_run=dry_run)
            sent_mail = True
        else:
            log.info("No changes (%d items tracked)", result.total)

        if sent_mail and not dry_run:
            _mark_email_sent()

        stage = "snapshot"
        if dry_run:
            log.info("Dry run: snapshot not saved")
        else:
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
