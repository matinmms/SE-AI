"""Periodic housekeeping, safe to run from every worker supervisor at the same time (all operations are idempotent)."""
from __future__ import annotations

import logging
import shutil
import time

from .config import Settings
from .store import JobStore

log = logging.getLogger("vq.maintenance")


def run_maintenance(store: JobStore, settings: Settings) -> dict:
    now = store.clock()
    report = {"reaped": 0, "purged": 0, "orphans": 0, "rows_deleted": 0}
    for job_id in store.reap_expired():
        report["reaped"] += 1
        log.warning("requeued task after worker loss", extra={"task_id": job_id})

    ttl = settings.result_ttl_hours * 3600
    for job in store.purgeable(older_than=now - ttl):
        shutil.rmtree(settings.results_dir / job.id, ignore_errors=True)
        shutil.rmtree(settings.spool_dir / job.id, ignore_errors=True)
        store.mark_purged(job.id)
        report["purged"] += 1
    report["rows_deleted"] = store.delete_old_rows(older_than=now - settings.row_ttl_days * 86400)

    # Spool directories with no database row = uploads that never finished (client vanished, API crashed).
    if settings.spool_dir.is_dir():
        stale = [p for p in settings.spool_dir.iterdir() if p.is_dir() and time.time() - p.stat().st_mtime > 3600]
        known = store.known_job_ids([p.name for p in stale])
        for path in stale:
            if path.name not in known:
                shutil.rmtree(path, ignore_errors=True)
                report["orphans"] += 1
    return report
