"""Housekeeping, run as a Kubernetes CronJob every 15 minutes:

1. fail jobs that have been processing for too long (a worker crashed mid-job)
   or waiting in the queue for much longer (Redis lost it), so users see
   "failed, try again" instead of a spinner that never ends;
2. delete datasets older than RETENTION_DAYS (0 keeps them forever).

python -m datadigest.cleanup               # once
python -m datadigest.cleanup --every 900   # keep running, for Docker Compose
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timedelta

from sqlalchemy import delete, func, update
from sqlalchemy.orm import sessionmaker

from datadigest.config import get_settings
from datadigest.db import SessionLocal
from datadigest.models import Dataset, Optimization, Status, utcnow

log = logging.getLogger("datadigest.cleanup")


def delete_older_than(factory: sessionmaker, days: int, now: datetime | None = None) -> int:
    cutoff = (now or utcnow()) - timedelta(days=days)
    with factory() as db:
        # One SQL statement instead of loading rows; dataset_files go via ON DELETE CASCADE.
        result = db.execute(delete(Dataset).where(Dataset.created_at < cutoff))
        db.commit()
        return result.rowcount


STUCK_MESSAGE = "Processing did not finish (the worker may have stopped). Try running it again."


INTERRUPTED_MESSAGE = "The app stopped while this was running. Run it again."


def fail_stuck(
    factory: sessionmaker, minutes: int, now: datetime | None = None, queued_minutes: int | None = None
) -> int:
    """``minutes`` counts from when the work started; a job still waiting gets ``queued_minutes``
    (the same, if not given), so a long queue is not mistaken for a lost job."""
    now = now or utcnow()
    failed = 0
    with factory() as db:
        for model in (Dataset, Optimization):
            queued = func.coalesce(model.queued_at, model.created_at)
            for status, since, limit in (
                (Status.PROCESSING, func.coalesce(model.started_at, queued), minutes),
                (Status.QUEUED, queued, queued_minutes or minutes),
            ):
                result = db.execute(
                    update(model)
                    .where(model.status == status, since < now - timedelta(minutes=limit))
                    .values(status=Status.FAILED, error=STUCK_MESSAGE, finished_at=now)
                    .execution_options(synchronize_session=False)
                )
                failed += result.rowcount
        db.commit()
    return failed


def fail_interrupted(factory: sessionmaker) -> int:
    """Inline mode, at startup: jobs run inside the API process, so anything unfinished is lost."""
    failed = 0
    with factory() as db:
        for model in (Dataset, Optimization):
            result = db.execute(
                update(model)
                .where(model.status.in_([Status.QUEUED, Status.PROCESSING]))
                .values(status=Status.FAILED, error=INTERRUPTED_MESSAGE, finished_at=utcnow())
            )
            failed += result.rowcount
        db.commit()
    return failed


def run_once(factory: sessionmaker) -> None:
    settings = get_settings()
    stuck = fail_stuck(factory, settings.stuck_after_minutes, queued_minutes=settings.stuck_queued_minutes)
    log.info("marked %d stuck jobs as failed", stuck)
    if settings.retention_days > 0:
        deleted = delete_older_than(factory, settings.retention_days)
        log.info("deleted %d datasets older than %d days", deleted, settings.retention_days)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m datadigest.cleanup", description="Housekeeping.")
    parser.add_argument("--every", type=int, metavar="SECONDS", help="repeat forever with this pause")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.every:
        run_once(SessionLocal)
        return 0
    while True:
        try:
            run_once(SessionLocal)
        except Exception:  # the database may be restarting; try again next round
            log.exception("housekeeping failed")
        time.sleep(args.every)


if __name__ == "__main__":
    sys.exit(main())
