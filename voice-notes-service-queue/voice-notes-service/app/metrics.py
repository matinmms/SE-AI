"""Prometheus text exposition built from the shared database, so every API/worker replica reports the same truth."""
from __future__ import annotations


def _esc(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_prometheus(stats: dict) -> str:
    lines: list[str] = []

    def metric(name: str, help_: str, kind: str, samples: list[tuple[dict, float]]) -> None:
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} {kind}")
        for labels, value in samples:
            lab = ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items())
            lines.append(f"{name}{{{lab}}} {value}" if lab else f"{name} {value}")

    c = stats["counters"]
    metric("vq_queue_depth", "Tasks waiting (QUEUED + RETRYING).", "gauge", [({}, stats["queue_depth"])])
    metric("vq_tasks", "Tasks currently stored, by state.", "gauge", [({"state": k}, v) for k, v in stats["tasks_by_state"].items()])
    metric("vq_oldest_waiting_seconds", "Age of the oldest waiting task.", "gauge", [({}, stats["oldest_waiting_seconds"])])
    metric("vq_dead_letter_tasks", "Tasks in the dead-letter queue.", "gauge", [({}, stats["dead_letter_count"])])
    metric("vq_spool_bytes", "Bytes of audio held in the spool.", "gauge", [({}, stats["spool_bytes"])])
    metric("vq_workers_active", "Worker processes with a fresh heartbeat.", "gauge", [({}, stats["workers_active"])])
    metric("vq_workers_busy", "Worker processes currently running a task.", "gauge", [({}, stats["workers_busy"])])
    metric("vq_worker_rss_megabytes", "Resident memory of each worker process.", "gauge",
           [({"worker": w["worker_id"]}, w["rss_mb"]) for w in stats["workers"] if w["rss_mb"] is not None])
    metric("vq_circuit_breaker_open", "1 while workers are paused because the provider looks unavailable.", "gauge",
           [({}, 0 if stats["circuit_breaker"]["state"] == "closed" else 1)])
    for key, help_ in (("tasks_submitted_total", "Tasks accepted."), ("tasks_completed_total", "Tasks completed."),
                       ("tasks_failed_total", "Tasks failed permanently."), ("tasks_dead_lettered_total", "Tasks that exhausted retries."),
                       ("task_retries_total", "Retry attempts scheduled."), ("tasks_reaped_total", "Tasks recovered from lost workers."),
                       ("tasks_cancelled_total", "Tasks cancelled by users."), ("breaker_trips_total", "Circuit breaker trips."),
                       ("uploads_deduplicated_total", "Uploads answered with an existing task.")):
        metric(f"vq_{key}", help_, "counter", [({}, c.get(key, 0))])
    rejected = [({"reason": k.split(":", 1)[1]}, v) for k, v in c.items() if k.startswith("uploads_rejected_total:")]
    metric("vq_uploads_rejected_total", "Uploads refused, by reason.", "counter", rejected or [({"reason": "none"}, 0)])
    for base, help_ in (("queue_wait_seconds", "Time tasks waited before a worker took them."),
                        ("processing_seconds", "Time workers spent on each attempt.")):
        metric(f"vq_{base}_sum", help_ + " (sum)", "counter", [({}, c.get(f"{base}_sum", 0))])
        metric(f"vq_{base}_count", help_ + " (count)", "counter", [({}, c.get(f"{base}_count", 0))])
    return "\n".join(lines) + "\n"
