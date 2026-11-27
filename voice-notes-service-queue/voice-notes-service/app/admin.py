"""Operator CLI:  python -m app.admin stats | dlq | requeue <task_id>"""
from __future__ import annotations

import argparse
import json
import sys

from .config import Settings, load_dotenv
from .db import open_database
from .store import JobStore


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(prog="app.admin")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stats")
    sub.add_parser("dlq", help="list dead-lettered tasks")
    rq = sub.add_parser("requeue", help="give a dead-lettered task a fresh retry budget")
    rq.add_argument("task_id")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    store = JobStore(open_database(settings), settings)
    if args.cmd == "stats":
        print(json.dumps(store.stats(), indent=2))
    elif args.cmd == "dlq":
        for j in store.dead_letters():
            print(json.dumps({"task_id": j.id, "user_id": j.user_id, "stage": j.error_stage, "error": j.error_message, "attempts": j.attempts}))
    else:
        job = store.requeue_dead_letter(args.task_id)
        if job is None:
            print("not found, not dead-lettered, or its audio was already purged", file=sys.stderr)
            return 1
        print(f"re-queued {job.id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
