"""Upload validation: filename, magic bytes, streamed size-capped write, ffprobe sanity check."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable

from .config import ALLOWED_EXTENSIONS


class InvalidUpload(Exception):
    def __init__(self, code: str, message: str, http_status: int = 422):
        super().__init__(message)
        self.code, self.message, self.http_status = code, message, http_status


class ServiceMisconfigured(Exception):
    pass


# leading-bytes signature -> extensions it may legitimately carry
_KIND_EXTENSIONS = {
    "wav": {".wav"},
    "mpeg": {".mp3", ".aac"},  # ID3 tag or MPEG/ADTS frame sync
    "mp4": {".m4a", ".mp4", ".aac"},
    "ogg": {".ogg", ".opus"},
    "flac": {".flac"},
    "ebml": {".webm"},
    "asf": {".wma"},
    "amr": {".amr"},
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_filename(name: str) -> str:
    """Display-only name. The client's filename is never used as a path on disk."""
    base = os.path.basename((name or "").replace("\\", "/"))
    base = _CONTROL.sub("", base).strip().lstrip(".")
    return (base or "audio")[:120]


def extension_of(name: str) -> str:
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise InvalidUpload("unsupported_media_type", f"Unsupported audio type {ext or '(none)'!r}. Supported: {', '.join(sorted(ALLOWED_EXTENSIONS))}", 415)
    return ext


def sniff_kind(head: bytes) -> str | None:
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mpeg"
    if head[4:8] == b"ftyp":
        return "mp4"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "ebml"
    if head[:8] == bytes.fromhex("3026b2758e66cf11"):
        return "asf"
    if head[:5] == b"#!AMR":
        return "amr"
    return None


def check_magic(ext: str, head: bytes) -> None:
    kind = sniff_kind(head)
    if kind is None or ext not in _KIND_EXTENSIONS[kind]:
        raise InvalidUpload("invalid_audio", f"The file content does not look like a {ext} audio file", 415)


def stream_to_disk(read: Callable[[int], bytes], dest: Path, max_bytes: int, chunk: int = 1024 * 1024) -> tuple[int, str]:
    """Copy a stream to ``dest`` in 1 MiB chunks (constant memory), enforcing the size cap while writing.
    Written to ``dest.part`` and renamed only when complete, so a half-written upload is never mistaken for a file."""
    part = dest.with_name(dest.name + ".part")
    digest, size = hashlib.sha256(), 0
    try:
        with open(part, "wb") as fh:
            while True:
                data = read(chunk)
                if not data:
                    break
                size += len(data)
                if size > max_bytes:
                    raise InvalidUpload("file_too_large", f"File exceeds the {max_bytes // (1024 * 1024)} MB limit", 413)
                digest.update(data)
                fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if size == 0:
            raise InvalidUpload("empty_file", "The uploaded file is empty", 422)
        os.replace(part, dest)
        return size, digest.hexdigest()
    except BaseException:
        part.unlink(missing_ok=True)
        dest.unlink(missing_ok=True)
        raise


class Prober:
    """ffprobe wrapper with a concurrency cap so a burst of uploads cannot fork-bomb the API host."""

    def __init__(self, concurrency: int, required: bool, max_duration: float, min_duration: float, timeout: float = 30.0):
        self._sem = threading.BoundedSemaphore(concurrency)
        self.required, self.max_duration, self.min_duration, self.timeout = required, max_duration, min_duration, timeout

    def probe(self, path: Path) -> float | None:
        if shutil.which("ffprobe") is None:
            if self.required:
                raise ServiceMisconfigured("ffprobe is not installed on the API host")
            return None
        cmd = ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries", "format=duration:stream=codec_type",
               "-of", "json", "-i", str(path)]
        with self._sem:
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout, check=False)
            except subprocess.TimeoutExpired as exc:
                raise InvalidUpload("invalid_audio", "The audio could not be analysed in time (corrupted or malicious file)", 422) from exc
        if proc.returncode != 0:
            raise InvalidUpload("invalid_audio", "The file is corrupted or is not readable audio", 422)
        try:
            info = json.loads(proc.stdout or "{}")
            duration = float(info["format"]["duration"])
            has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
        except (KeyError, ValueError, TypeError) as exc:
            raise InvalidUpload("invalid_audio", "The audio duration could not be determined (incomplete or corrupted file)", 422) from exc
        if not has_audio:
            raise InvalidUpload("invalid_audio", "The file contains no audio stream", 422)
        if duration < self.min_duration:
            raise InvalidUpload("audio_too_short", "The recording is too short", 422)
        if duration > self.max_duration:
            raise InvalidUpload("audio_too_long", f"Recording is longer than the {int(self.max_duration // 60)} minute limit", 413)
        return duration
