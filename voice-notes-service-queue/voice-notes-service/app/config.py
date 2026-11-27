"""Configuration, read once from environment variables (optionally from a .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]

# Extensions accepted by the pipeline (voice_notes.runner.AUDIO_SUFFIXES) -- kept identical on purpose.
ALLOWED_EXTENSIONS = frozenset({".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma", ".mp4", ".webm", ".amr"})


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader (KEY=VALUE lines); never overrides variables already in the environment."""
    path = path or ROOT_DIR / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value[:1] not in {'"', "'"} and " #" in value:
            value = value.split(" #", 1)[0].strip()
        os.environ.setdefault(key.strip(), value.strip('"').strip("'"))


def _int(env: dict, name: str, default: int, minimum: int = 0) -> int:
    raw = env.get(name, "")
    try:
        value = int(raw) if raw != "" else default
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _float(env: dict, name: str, default: float, minimum: float = 0.0) -> float:
    raw = env.get(name, "")
    try:
        value = float(raw) if raw != "" else default
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _bool(env: dict, name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if raw == "":
        return default
    return raw in {"1", "true", "yes", "on"}


def _token_map(raw: str) -> dict[str, str]:
    """``token:user,token2:user2`` -> {token: user}."""
    out: dict[str, str] = {}
    for part in filter(None, (p.strip() for p in raw.split(","))):
        token, sep, user = part.partition(":")
        if not sep or not token or not user:
            raise ValueError("VQ_API_TOKENS entries must look like 'token:user_id'")
        out[token] = user
    return out


@dataclass(frozen=True)
class Settings:
    env: str
    data_dir: Path
    database_url: str
    auth_mode: str  # "tokens" | "none"
    api_tokens: dict
    admin_token: str
    max_upload_bytes: int
    max_duration_seconds: int
    min_duration_seconds: float
    require_probe: bool
    probe_concurrency: int
    max_queue_depth: int
    max_spool_bytes: int
    min_free_disk_bytes: int
    per_user_max_active: int
    per_user_max_running: int
    global_max_processing: int
    submit_rate_per_minute: int
    max_attempts: int
    backoff_base_seconds: float
    backoff_max_seconds: float
    outage_requeue_limit: int
    lease_seconds: float
    heartbeat_seconds: float
    worker_concurrency: int
    poll_interval_seconds: float
    shutdown_grace_seconds: float
    maintenance_interval_seconds: float
    breaker_failure_threshold: int
    breaker_cooldown_seconds: float
    breaker_max_cooldown_seconds: float
    result_ttl_hours: float
    row_ttl_days: float
    pipeline_backend: str  # "real" | "fake"
    pipeline_service_dir: Path
    make_pdf: bool

    @property
    def spool_dir(self) -> Path:
        return self.data_dir / "spool"

    @property
    def results_dir(self) -> Path:
        return self.data_dir / "results"

    @property
    def sqlite_path(self) -> Path:
        return self.data_dir / "queue.sqlite3"

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith(("postgres://", "postgresql://"))

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        mb = 1024 * 1024
        gb = 1024 * mb
        settings = cls(
            env=env.get("VQ_ENV", "development"),
            data_dir=Path(env.get("VQ_DATA_DIR") or ROOT_DIR / "data" / "queue").expanduser().resolve(),
            database_url=env.get("VQ_DATABASE_URL", "").strip(),
            auth_mode=env.get("VQ_AUTH_MODE", "tokens").strip().lower(),
            api_tokens=_token_map(env.get("VQ_API_TOKENS", "")),
            admin_token=env.get("VQ_ADMIN_TOKEN", "").strip(),
            max_upload_bytes=_int(env, "VQ_MAX_UPLOAD_MB", 200, 1) * mb,
            max_duration_seconds=_int(env, "VQ_MAX_DURATION_SECONDS", 150 * 60, 1),
            min_duration_seconds=_float(env, "VQ_MIN_DURATION_SECONDS", 0.5, 0.0),
            require_probe=_bool(env, "VQ_REQUIRE_PROBE", True),
            probe_concurrency=_int(env, "VQ_PROBE_CONCURRENCY", 4, 1),
            max_queue_depth=_int(env, "VQ_MAX_QUEUE_DEPTH", 1000, 1),
            max_spool_bytes=int(_float(env, "VQ_MAX_SPOOL_GB", 50, 0.001) * gb),
            min_free_disk_bytes=int(_float(env, "VQ_MIN_FREE_DISK_GB", 2, 0) * gb),
            per_user_max_active=_int(env, "VQ_PER_USER_MAX_ACTIVE", 30, 1),
            per_user_max_running=_int(env, "VQ_PER_USER_MAX_RUNNING", 4, 1),
            global_max_processing=_int(env, "VQ_GLOBAL_MAX_PROCESSING", 4, 1),
            submit_rate_per_minute=_int(env, "VQ_SUBMIT_RATE_PER_MINUTE", 30, 1),
            max_attempts=_int(env, "VQ_MAX_ATTEMPTS", 4, 1),
            backoff_base_seconds=_float(env, "VQ_BACKOFF_BASE_SECONDS", 30.0, 0.0),
            backoff_max_seconds=_float(env, "VQ_BACKOFF_MAX_SECONDS", 900.0, 0.0),
            outage_requeue_limit=_int(env, "VQ_OUTAGE_REQUEUE_LIMIT", 50, 0),
            lease_seconds=_float(env, "VQ_LEASE_SECONDS", 120.0, 1.0),
            heartbeat_seconds=_float(env, "VQ_HEARTBEAT_SECONDS", 20.0, 0.1),
            worker_concurrency=_int(env, "VQ_WORKER_CONCURRENCY", 4, 1),
            poll_interval_seconds=_float(env, "VQ_POLL_INTERVAL_SECONDS", 1.0, 0.01),
            shutdown_grace_seconds=_float(env, "VQ_SHUTDOWN_GRACE_SECONDS", 300.0, 0.0),
            maintenance_interval_seconds=_float(env, "VQ_MAINTENANCE_INTERVAL_SECONDS", 30.0, 0.1),
            breaker_failure_threshold=_int(env, "VQ_BREAKER_FAILURE_THRESHOLD", 3, 1),
            breaker_cooldown_seconds=_float(env, "VQ_BREAKER_COOLDOWN_SECONDS", 60.0, 0.0),
            breaker_max_cooldown_seconds=_float(env, "VQ_BREAKER_MAX_COOLDOWN_SECONDS", 600.0, 0.0),
            result_ttl_hours=_float(env, "VQ_RESULT_TTL_HOURS", 72.0, 0.0),
            row_ttl_days=_float(env, "VQ_ROW_TTL_DAYS", 30.0, 0.0),
            pipeline_backend=env.get("VQ_PIPELINE_BACKEND", "real").strip().lower(),
            pipeline_service_dir=Path(env.get("VQ_PIPELINE_SERVICE_DIR") or ROOT_DIR / "service").resolve(),
            make_pdf=_bool(env, "VQ_MAKE_PDF", False),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.auth_mode not in {"tokens", "none"}:
            raise ValueError("VQ_AUTH_MODE must be 'tokens' or 'none'")
        if self.pipeline_backend not in {"real", "fake"}:
            raise ValueError("VQ_PIPELINE_BACKEND must be 'real' or 'fake'")
        if self.env == "production":
            if self.auth_mode == "none":
                raise ValueError("VQ_AUTH_MODE=none is not allowed when VQ_ENV=production")
            if self.pipeline_backend == "fake":
                raise ValueError("VQ_PIPELINE_BACKEND=fake is not allowed when VQ_ENV=production")
            if not self.is_postgres and self.worker_concurrency > 1:
                # SQLite in WAL mode works for several processes on ONE host; warn via README, do not block.
                pass
        if self.auth_mode == "tokens" and not self.api_tokens:
            raise ValueError("VQ_AUTH_MODE=tokens requires VQ_API_TOKENS (token:user_id,...)")
        if self.heartbeat_seconds * 2 > self.lease_seconds:
            raise ValueError("VQ_HEARTBEAT_SECONDS must be at most half of VQ_LEASE_SECONDS")

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.spool_dir, self.results_dir):
            path.mkdir(parents=True, exist_ok=True)
