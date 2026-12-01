"""
Check (and optionally fix) the stored counters: followers, following and posts per
user; likes and comments per post.

    python -m scripts.reconcile_counters          report only (exit code 1 if any drift)
    python -m scripts.reconcile_counters --fix    report, then repair

The exit code makes it usable from a cron job or CI: non-zero = someone
should look at the bug that caused the drift. (Rules: app/services/counter_check.py.)
"""

import argparse
import asyncio
import sys

from app.core.database import SessionLocal, engine
from app.services.counter_check import find_drift, repair


async def run(fix: bool) -> int:
    async with SessionLocal() as db:
        drifts = await find_drift(db)
        await db.rollback()  # end the read transaction before repairing
        if not drifts:
            print("All stored counters match the rows they count.")
            return 0

        print(f"{len(drifts)} drifted counter(s):")
        for drift in drifts:
            print(f"  {drift.label} {drift.field}: stored {drift.stored}, actual {drift.actual}")
        if not fix:
            print("Run with --fix to repair.")
            return 1

        await repair(db, drifts)
        remaining = await find_drift(db)
        print(f"Repaired. Drift left: {len(remaining)}.")
        return 0 if not remaining else 1


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fix", action="store_true", help="repair the drifted counters")
    arguments = parser.parse_args()
    try:
        return await run(arguments.fix)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
