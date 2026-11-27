"""Decide what to do with a failed pipeline attempt: give up, retry with back-off, or treat as a provider outage."""
from __future__ import annotations

NON_RETRYABLE_STAGES = frozenset({"VALIDATION", "AUDIO_INPUT"})  # SCALING.md: never retry bad/unreadable audio
OUTAGE_STAGES = frozenset({"NOTE_MODEL_PRECHECK", "CONFIGURATION"})  # provider down / bad key: wait, don't burn retries
_OUTAGE_HINTS = ("connection", "connect timeout", "429", "rate limit", "502", "503", "504", "unavailable", "temporarily", "name resolution")


def classify(stage: str, message: str) -> tuple[bool, bool]:
    """Returns (retryable, outage)."""
    stage = (stage or "").upper()
    if stage in NON_RETRYABLE_STAGES:
        return False, False
    if stage in OUTAGE_STAGES:
        return True, True
    lowered = (message or "").lower()
    return True, any(h in lowered for h in _OUTAGE_HINTS)


class PipelineInputError(Exception):
    """The audio itself is unusable (never retried)."""


class PipelineConfigError(Exception):
    """The pipeline cannot run until an operator fixes configuration (e.g. missing API key). Tasks wait, nothing is lost."""
