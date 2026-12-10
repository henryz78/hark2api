"""Task retention and media cleanup."""
from __future__ import annotations

import json
import os
import time

from storage.media import cleanup_media, media_files
from storage.task_store import TaskStore


def _age(store: TaskStore, task_id: str, seconds: float) -> None:
    store.tasks[task_id]["updated_at"] = int(time.time() - seconds)


def test_prunes_expired_finished_tasks_but_keeps_active(tmp_path):
    store = TaskStore(str(tmp_path / "tasks.json"), retention_seconds=3600)
    old_done = store.create("image", "a")["id"]
    store.update(old_done, status="completed")
    old_active = store.create("image", "b")["id"]
    _age(store, old_done, 7200)
    _age(store, old_active, 7200)

    new = store.create("image", "c")["id"]

    assert set(store.tasks) == {old_active, new}


def test_caps_number_of_finished_tasks(tmp_path):
    store = TaskStore(str(tmp_path / "tasks.json"))
    ids = []
    for index in range(4):
        task_id = store.create("image", str(index))["id"]
        store.update(task_id, status="failed")
        _age(store, task_id, 100 - index)  # later tasks are newer
        ids.append(task_id)

    store.max_records = 2
    assert store.prune() == 2
    assert set(store.tasks) == set(ids[2:])


def test_restart_fails_interrupted_tasks_and_prunes(tmp_path):
    path = tmp_path / "tasks.json"
    now = int(time.time())
    path.write_text(json.dumps({
        "old": {"id": "old", "status": "completed", "created_at": now - 10_000, "updated_at": now - 10_000},
        "busy": {"id": "busy", "status": "processing", "created_at": now, "updated_at": now},
    }))

    store = TaskStore(str(path), retention_seconds=3600)

    assert set(store.tasks) == {"busy"}
    assert store.get("busy")["status"] == "failed"
    assert set(json.loads(path.read_text())) == {"busy"}


def test_find_count_and_clear(tmp_path):
    store = TaskStore(str(tmp_path / "tasks.json"))
    first = store.create("image", "a", idempotency_key_hash="k")["id"]
    second = store.create("image", "b")["id"]
    store.update(second, status="completed")

    assert store.find(idempotency_key_hash="k")["id"] == first
    assert store.find(idempotency_key_hash="missing") is None
    assert store.count_active("image") == 1
    assert store.clear_finished() == 1
    assert set(store.tasks) == {first}


def _touch(path, age_seconds, size=4):
    path.write_bytes(b"x" * size)
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))


def test_cleanup_media_by_age(tmp_path):
    _touch(tmp_path / "old.png", 7200)
    _touch(tmp_path / "new.png", 10)
    _touch(tmp_path / ".gitkeep", 99999, size=0)

    preview = cleanup_media(str(tmp_path), 3600, dry_run=True)
    assert preview["removed"] == 1 and (tmp_path / "old.png").exists()

    result = cleanup_media(str(tmp_path), 3600)
    assert result == {"ok": True, "dry_run": False, "removed": 1, "bytes_removed": 4, "errors": []}
    assert sorted(path.name for path in tmp_path.iterdir()) == [".gitkeep", "new.png"]


def test_cleanup_removes_only_abandoned_partial_downloads(tmp_path):
    _touch(tmp_path / "stale.png.part", 2 * 3600)
    _touch(tmp_path / "live.png.part", 60)

    cleanup_media(str(tmp_path), 30 * 86400)

    assert sorted(path.name for path in tmp_path.iterdir()) == ["live.png.part"]


def test_media_files_skips_partials_and_placeholder(tmp_path):
    _touch(tmp_path / "a.png", 0)
    _touch(tmp_path / "b.png.part", 0)
    _touch(tmp_path / ".gitkeep", 0)
    assert [path.name for path in media_files(str(tmp_path))] == ["a.png"]
