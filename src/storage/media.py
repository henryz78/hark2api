"""Local media directory helpers: listing and age-based cleanup."""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any


log = logging.getLogger("hark2api.media")

PARTIAL_SUFFIX = ".part"
# Partial downloads younger than this may still be in progress.
PARTIAL_GRACE_SECONDS = 3600


def media_files(media_dir: str) -> list[Path]:
    """Finished media files (no placeholders, no in-flight partial downloads)."""
    directory = Path(media_dir)
    if not directory.is_dir():
        return []
    return [
        path for path in directory.iterdir()
        if path.is_file() and path.name != ".gitkeep" and not path.name.endswith(PARTIAL_SUFFIX)
    ]


def cleanup_media(media_dir: str, max_age_seconds: float, dry_run: bool = False) -> dict[str, Any]:
    """Delete media older than ``max_age_seconds``, plus abandoned partial downloads."""
    now = time.time()
    cutoff = now - max_age_seconds
    partial_cutoff = now - PARTIAL_GRACE_SECONDS
    removed = 0
    bytes_removed = 0
    errors: list[str] = []
    directory = Path(media_dir)
    if not directory.is_dir():
        return {"ok": True, "dry_run": dry_run, "removed": 0, "bytes_removed": 0, "errors": []}
    for path in directory.iterdir():
        if not path.is_file() or path.name == ".gitkeep":
            continue
        try:
            stat = path.stat()
        except OSError:
            continue  # removed concurrently
        limit = partial_cutoff if path.name.endswith(PARTIAL_SUFFIX) else cutoff
        if stat.st_mtime > limit:
            continue
        if not dry_run:
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(f"{path.name}: {exc}")
                continue
        removed += 1
        bytes_removed += stat.st_size
    return {"ok": not errors, "dry_run": dry_run, "removed": removed,
            "bytes_removed": bytes_removed, "errors": errors}


def start_media_janitor(media_dir: str, retention_seconds: float, interval: float) -> threading.Event:
    """Run cleanup_media now and then every ``interval`` seconds until the event is set."""
    stop = threading.Event()

    def loop() -> None:
        while True:
            try:
                result = cleanup_media(media_dir, retention_seconds)
                if result["removed"] or result["errors"]:
                    log.info("media cleanup removed %s files (%s bytes), errors: %s",
                             result["removed"], result["bytes_removed"], result["errors"])
            except Exception:  # keep the janitor alive whatever happens
                log.exception("media cleanup failed")
            if stop.wait(max(60.0, interval)):
                return

    threading.Thread(target=loop, daemon=True, name="hark-media-janitor").start()
    return stop
