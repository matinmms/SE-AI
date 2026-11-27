"""Adapters between a worker and the existing pipeline.

RealPipeline calls ``voice_notes.process_audio`` (service/voice_notes/runner.py) unchanged.
FakePipeline exists ONLY for tests/local development (blocked when VQ_ENV=production); it never calls any provider.
"""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings
from .errors import PipelineConfigError, PipelineInputError

RESULT_FILES = ("note.html", "note.json", "transcript.txt", "note.pdf")


@dataclass
class PipelineOutcome:
    status: str  # COMPLETED | FAILED
    error_stage: str = ""
    error: str = ""
    files: dict = field(default_factory=dict)
    title: str = ""
    duration_seconds: int = 0
    warnings: list = field(default_factory=list)


class RealPipeline:
    """One call = one voice. Must run inside a dedicated worker PROCESS (SCALING.md: never threads)."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._process_audio = None

    def _load(self):
        if self._process_audio is None:
            service_dir = str(self.settings.pipeline_service_dir)
            if service_dir not in sys.path:
                sys.path.insert(0, service_dir)
            os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.service")
            from voice_notes import process_audio  # imports django.setup() inside

            self._process_audio = process_audio
        return self._process_audio

    def process(self, job, audio_path: Path, out_dir: Path) -> PipelineOutcome:
        process_audio = self._load()
        try:
            result = process_audio(audio_path, out_dir=out_dir, title=job.title, course_name=job.course_name,
                                   professor_name=job.professor_name, make_pdf=bool(job.make_pdf) and self.settings.make_pdf)
        except (FileNotFoundError, ValueError) as exc:  # bad input per runner.py docstring
            raise PipelineInputError(str(exc)) from exc
        except RuntimeError as exc:  # runner raises RuntimeError only for a missing AVALAI_API_KEY
            raise PipelineConfigError(str(exc)) from exc
        files = {name: str(Path(p)) for name, p in (("note.html", result.note_html), ("note.json", result.note_json),
                                                    ("transcript.txt", result.transcript_txt), ("note.pdf", result.note_pdf)) if p}
        return PipelineOutcome(status=result.status, error_stage=result.error_stage, error=result.error, files=files,
                               title=result.title, duration_seconds=result.duration_seconds, warnings=list(result.warnings))


class FakePipeline:
    """Deterministic stand-in driven by the task title, e.g. ``fake:sleep=2``, ``fake:fail=permanent``,
    ``fake:flaky=2`` (fail the first 2 attempts), ``fake:outage`` (fail while <data_dir>/fake_outage exists),
    ``fake:crash`` (hard-kill the worker process on attempt 1)."""

    def __init__(self, settings: Settings):
        self.settings = settings

    @staticmethod
    def _directives(title: str) -> dict:
        out = {}
        for token in title.split():
            if token.startswith("fake:"):
                key, _, value = token[5:].partition("=")
                out[key] = value or "1"
        return out

    def process(self, job, audio_path: Path, out_dir: Path) -> PipelineOutcome:
        d = self._directives(job.title)
        time.sleep(float(d.get("sleep", os.environ.get("VQ_FAKE_SECONDS", "0.2"))))
        out_dir.mkdir(parents=True, exist_ok=True)
        if "outage" in d and (self.settings.data_dir / "fake_outage").exists():
            return PipelineOutcome("FAILED", "NOTE_MODEL_PRECHECK", "provider unavailable (simulated)")
        if d.get("fail") == "permanent":
            return PipelineOutcome("FAILED", "AUDIO_INPUT", "unreadable audio (simulated)")
        if "flaky" in d and job.attempts <= int(d["flaky"]):
            return PipelineOutcome("FAILED", "NOTE_GENERATION", "transient failure (simulated)")
        if "crash" in d and job.attempts == 1:
            os._exit(137)
        text = f"transcript of {audio_path.name} ({audio_path.stat().st_size} bytes)"
        (out_dir / "transcript.txt").write_text(text, encoding="utf-8")
        (out_dir / "note.html").write_text(f"<html><body><p>{text}</p></body></html>", encoding="utf-8")
        (out_dir / "note.json").write_text('{"blocks": []}', encoding="utf-8")
        files = {n: str(out_dir / n) for n in ("transcript.txt", "note.html", "note.json")}
        return PipelineOutcome("COMPLETED", files=files, title=job.title or job.filename, duration_seconds=int(job.duration_seconds or 0))


def make_pipeline(settings: Settings):
    return FakePipeline(settings) if settings.pipeline_backend == "fake" else RealPipeline(settings)
