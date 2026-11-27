"""Task states and the allowed transitions between them."""
from __future__ import annotations

RECEIVED = "RECEIVED"
QUEUED = "QUEUED"
PROCESSING = "PROCESSING"
COMPLETED = "COMPLETED"
FAILED = "FAILED"
RETRYING = "RETRYING"
CANCELLED = "CANCELLED"

ALL_STATES = (RECEIVED, QUEUED, PROCESSING, RETRYING, COMPLETED, FAILED, CANCELLED)
TERMINAL_STATES = frozenset({COMPLETED, FAILED, CANCELLED})
ACTIVE_STATES = frozenset({RECEIVED, QUEUED, PROCESSING, RETRYING})
WAITING_STATES = frozenset({QUEUED, RETRYING})

TRANSITIONS: dict[str, frozenset[str]] = {
    RECEIVED: frozenset({QUEUED, FAILED, CANCELLED}),
    QUEUED: frozenset({PROCESSING, CANCELLED, FAILED}),
    RETRYING: frozenset({PROCESSING, CANCELLED, FAILED}),
    PROCESSING: frozenset({COMPLETED, FAILED, RETRYING, CANCELLED, QUEUED}),
    COMPLETED: frozenset(),
    CANCELLED: frozenset(),
    FAILED: frozenset({QUEUED}),  # explicit retry of a dead-lettered task
}


def can_transition(src: str, dst: str) -> bool:
    return dst in TRANSITIONS.get(src, frozenset())
