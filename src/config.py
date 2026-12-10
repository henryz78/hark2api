"""Runtime configuration for hark2api."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parents[1]
BASE_DIR = str(PROJECT_DIR)


def _load_dotenv() -> None:
    path = os.path.join(os.environ.get("HARK2API_HOME", BASE_DIR), ".env")
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip("'\"")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        pass


_load_dotenv()


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


class ConfigError(ValueError):
    """A HARK2API_* setting has a value the server cannot use."""


def _int(name: str, default: str) -> int:
    value = _env(name, default)
    try:
        return int(value.strip())
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {value!r}") from None


def _float(name: str, default: str) -> float:
    value = _env(name, default)
    try:
        return float(value.strip())
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {value!r}") from None


@dataclass(slots=True)
class Config:
    base_dir: str = field(default_factory=lambda: _env("HARK2API_HOME", BASE_DIR))
    host: str = field(default_factory=lambda: _env("HARK2API_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _int("HARK2API_PORT", "18611"))
    upstream: str = field(default_factory=lambda: _env("HARK2API_UPSTREAM", "https://hark.com"))
    cookie_header: str = field(default_factory=lambda: _env("HARK2API_COOKIE", ""))
    cookie_file: str = field(default_factory=lambda: _env("HARK2API_COOKIE_FILE", ""))
    locale: str = field(default_factory=lambda: _env("HARK2API_LOCALE", "zh-CN"))
    timezone: str = field(default_factory=lambda: _env("HARK2API_TIMEZONE", "Asia/Shanghai"))
    user_agent: str = field(default_factory=lambda: _env(
        "HARK2API_USER_AGENT",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    ))
    log_level: str = field(default_factory=lambda: _env("HARK2API_LOG_LEVEL", "INFO").strip().upper())
    api_key: str = field(default_factory=lambda: _env("HARK2API_KEY", ""))
    # Guards /admin/* (accounts, cookie export, cleanup). Falls back to api_key when empty.
    admin_key: str = field(default_factory=lambda: _env("HARK2API_ADMIN_KEY", ""))
    public_base: str = field(default_factory=lambda: _env("HARK2API_PUBLIC_BASE", ""))
    request_timeout: int = field(default_factory=lambda: _int("HARK2API_REQUEST_TIMEOUT", "30"))
    chat_timeout: int = field(default_factory=lambda: _int("HARK2API_CHAT_TIMEOUT", "300"))
    poll_interval: float = field(default_factory=lambda: _float("HARK2API_POLL_INTERVAL", "1"))
    settle_seconds: float = field(default_factory=lambda: _float("HARK2API_SETTLE_SECONDS", "1.5"))
    max_media_bytes: int = field(default_factory=lambda: _int("HARK2API_MAX_MEDIA_BYTES", str(128 * 1024 * 1024)))
    task_queue_limit: int = field(default_factory=lambda: _int("HARK2API_TASK_QUEUE_LIMIT", "8"))
    # Seconds between SSE comment heartbeats while a stream waits for Hark (0 disables).
    sse_keepalive: float = field(default_factory=lambda: _float("HARK2API_SSE_KEEPALIVE", "15"))
    # Requests one Hark account runs at the same time.
    account_concurrency: int = field(default_factory=lambda: max(1, _int("HARK2API_ACCOUNT_CONCURRENCY", "1")))
    # Seconds a request may wait for a free account before failing with 503.
    queue_timeout: float = field(default_factory=lambda: _float("HARK2API_QUEUE_TIMEOUT", "300"))
    # Seconds an account is skipped after a rate-limit/quota error, and after other retryable errors.
    quota_cooldown: float = field(default_factory=lambda: _float("HARK2API_QUOTA_COOLDOWN", "60"))
    error_cooldown: float = field(default_factory=lambda: _float("HARK2API_ERROR_COOLDOWN", "10"))
    # Finished task records older than this many days are dropped (0 keeps them by age).
    task_retention_days: float = field(default_factory=lambda: _float("HARK2API_TASK_RETENTION_DAYS", "30"))
    # At most this many finished task records are kept (0 means no limit).
    task_max_records: int = field(default_factory=lambda: _int("HARK2API_TASK_MAX_RECORDS", "1000"))
    # Generated media older than this many days is deleted in the background (0 disables).
    media_retention_days: float = field(default_factory=lambda: _float("HARK2API_MEDIA_RETENTION_DAYS", "0"))
    # Largest n accepted by the image endpoints; each image is its own Hark run.
    max_images_per_request: int = field(default_factory=lambda: max(1, _int("HARK2API_MAX_IMAGES_PER_REQUEST", "4")))
    # Images a chat request may attach (the most recent ones are kept).
    max_input_images: int = field(default_factory=lambda: max(0, _int("HARK2API_MAX_INPUT_IMAGES", "4")))
    # Whether chat image parts may reference http(s) URLs that the server downloads.
    remote_images: bool = field(default_factory=lambda: _env("HARK2API_REMOTE_IMAGES", "true").strip().lower() in {"1", "true", "yes", "on"})
    media_cleanup_interval: float = field(default_factory=lambda: _float("HARK2API_MEDIA_CLEANUP_INTERVAL", "3600"))

    @property
    def data_dir(self) -> str:
        return os.path.join(self.base_dir, "data")

    @property
    def media_dir(self) -> str:
        return os.path.join(self.data_dir, "media")

    @property
    def accounts_file(self) -> str:
        return _env("HARK2API_ACCOUNTS_FILE", os.path.join(self.data_dir, "accounts.json"))

    @property
    def tasks_file(self) -> str:
        return _env("HARK2API_TASKS_FILE", os.path.join(self.data_dir, "tasks.json"))

    def ensure_dirs(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.media_dir, exist_ok=True)


CFG = Config()
