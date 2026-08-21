"""Change detection against a JSON snapshot (module 3 of the CDC monitor).

The snapshot maps record id -> record. Fresh records are compared by their
stable id (built in fetch.py): unknown id = new, known id with different
fields = changed. Snapshots are MERGED, not replaced: records that scroll
off the ERP's 20-row window stay in the snapshot, so a notice reappearing
later is not re-alerted as new.

Field changes in IGNORED_FIELDS do not count as "changed" — 'applied' only
flips when you apply yourself, which needs no alert.

First run (no snapshot file) is special-cased: nothing is reported as new;
the caller should send a single "monitoring started, N existing items"
email instead (handled in notify.py/main.py).

Saving is left to the caller (main.py saves only after the alert email
went out, so a failed run never swallows an alert).

CLI (manual testing):
    python fetch.py --fixture fixtures/notices.xml > records.json
    python diff.py --records records.json [--snapshot data/snapshot.json] [--dry-run]
"""

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone

log = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1
DEFAULT_SNAPSHOT_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "snapshot.json"
)

# Field changes that should not trigger a "changed" alert. 'applied' only
# flips when you apply yourself. 'detail'/'detail_link' are transient
# per-run fields (see main.TRANSIENT_FIELDS) that are stripped before saving
# but are still present on the fresh (not-yet-stripped) side of this
# comparison, so they must be ignored here too or every company record would
# show as "changed" on every run.
IGNORED_FIELDS = {"applied", "detail", "detail_link"}


@dataclass
class DiffResult:
    first_run: bool
    new: list = field(default_factory=list)
    changed: list = field(default_factory=list)
    total: int = 0
    "Number of records in the merged snapshot."

    @property
    def has_alerts(self):
        return bool(self.new or self.changed)


def snapshot_path():
    return os.environ.get("SNAPSHOT_FILE", DEFAULT_SNAPSHOT_FILE)


def load_snapshot(path=None):
    """Load the snapshot record map, or None when it doesn't exist (first run)."""
    path = path or snapshot_path()
    if not os.path.exists(path):
        return None
    with open(path) as f:
        data = json.load(f)
    return data["records"]


def save_snapshot(records_by_id, path=None):
    """Write the snapshot map atomically (write temp file, then rename)."""
    path = path or snapshot_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload = {
        "version": SNAPSHOT_VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "records": records_by_id,
    }
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    log.info("Saved snapshot with %d records to %s", len(records_by_id), path)


def _differs(old, new):
    keys = (set(old) | set(new)) - IGNORED_FIELDS
    return any(old.get(k) != new.get(k) for k in keys)


def compare(previous, fresh_records):
    """Pure comparison: (previous snapshot map or None, fresh record list).

    Returns a DiffResult; does not touch disk.
    """
    if previous is None:
        return DiffResult(first_run=True, total=len(fresh_records))

    new, changed = [], []
    for record in fresh_records:
        old = previous.get(record["id"])
        if old is None:
            new.append(record)
        elif _differs(old, record):
            changed.append(record)

    merged_total = len(previous | {r["id"]: r for r in fresh_records})
    return DiffResult(first_run=False, new=new, changed=changed, total=merged_total)


def merge(previous, fresh_records):
    """Merged snapshot map: previous records kept, fresh records win on clash."""
    merged = dict(previous or {})
    merged.update({r["id"]: r for r in fresh_records})
    return merged


def detect(fresh_records, path=None):
    """Convenience: load snapshot, compare, return (result, merged_map).

    The caller decides when to save_snapshot(merged_map).
    """
    previous = load_snapshot(path)
    result = compare(previous, fresh_records)
    return result, merge(previous, fresh_records)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Snapshot diff for CDC records")
    parser.add_argument(
        "--records", required=True, metavar="FILE",
        help="JSON list of records as printed by fetch.py ('-' for stdin)",
    )
    parser.add_argument("--snapshot", metavar="FILE", help="snapshot path override")
    parser.add_argument(
        "--dry-run", action="store_true", help="compare only, do not save the snapshot"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.records == "-":
        fresh = json.load(sys.stdin)
    else:
        with open(args.records) as f:
            fresh = json.load(f)

    result, merged_map = detect(fresh, path=args.snapshot)

    if result.first_run:
        print(f"First run: {result.total} existing item(s), none alerted")
    else:
        print(f"{len(result.new)} new, {len(result.changed)} changed, {result.total} total")
        for r in result.new:
            print(f"  NEW     {r['id']} | {r['company']} | {r['subject']}")
        for r in result.changed:
            print(f"  CHANGED {r['id']} | {r['company']} | {r['subject']}")

    if not args.dry_run:
        save_snapshot(merged_map, path=args.snapshot)
    return 0


if __name__ == "__main__":
    sys.exit(main())
