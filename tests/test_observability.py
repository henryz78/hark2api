"""Request IDs, log context in worker threads, and config validation."""
from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import app as appmod
from api.observability import _RequestIdFilter
from api.routes import images as image_routes
from config import CFG, Config, ConfigError
from services.hark import HarkResult


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(CFG, "api_key", "")
    monkeypatch.setattr(image_routes, "schedule_usage_refresh", lambda *a, **k: None)
    return TestClient(appmod.app)


@pytest.fixture
def records():
    captured: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record):
            captured.append(record)

    handler = Collect(level=logging.DEBUG)
    handler.addFilter(_RequestIdFilter())
    logger = logging.getLogger("hark2api")
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield captured
    logger.removeHandler(handler)
    logger.setLevel(previous)


def test_response_carries_generated_request_id(api):
    request_id = api.get("/healthz").headers["x-request-id"]
    assert len(request_id) == 16


def test_valid_incoming_request_id_is_kept(api):
    assert api.get("/healthz", headers={"X-Request-ID": "abc-123"}).headers["x-request-id"] == "abc-123"


def test_malformed_incoming_request_id_is_replaced(api):
    assert api.get("/healthz", headers={"X-Request-ID": "bad id\nwith newline"}).headers["x-request-id"] != "bad id\nwith newline"


def test_access_log_and_worker_logs_share_request_id(api, monkeypatch, records):
    name = "observed.png"
    path = Path(CFG.media_dir) / name
    path.write_bytes(b"png")

    def run(prompt, **kwargs):
        logging.getLogger("hark2api.test").info("inside worker")
        return HarkResult("c", "m", "", [{"filename": name, "path": str(path), "mediaType": "image/png"}], account_id="acc")

    monkeypatch.setattr(appmod.client, "run", run)
    response = api.post("/v1/images/tasks", json={"prompt": "p"}, headers={"X-Request-ID": "req-42"})
    task_id = response.json()["task_id"]
    for _ in range(100):
        if appmod.tasks.get(task_id)["status"] == "completed":
            break
        time.sleep(0.02)

    by_message = {record.getMessage(): record.request_id for record in records}
    assert by_message["inside worker"] == "req-42"
    assert any(msg.startswith("POST /v1/images/tasks -> 202") and rid == "req-42" for msg, rid in by_message.items())
    assert not any("p" == record.getMessage() for record in records)  # prompt text is not logged


def test_invalid_number_setting_names_the_variable(monkeypatch):
    monkeypatch.setenv("HARK2API_QUEUE_TIMEOUT", "soon")
    with pytest.raises(ConfigError, match="HARK2API_QUEUE_TIMEOUT must be a number, got 'soon'"):
        Config()
