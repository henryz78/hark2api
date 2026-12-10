"""Shared fixtures. Nothing here talks to the real Hark service."""
from __future__ import annotations

import os
import tempfile

# config.CFG is built at import time, so point it at a throwaway home (no .env,
# no real accounts) before any test module imports the application.
_HOME = tempfile.mkdtemp(prefix="hark2api-test-")
os.environ["HARK2API_HOME"] = _HOME
for _name in list(os.environ):
    if _name.startswith("HARK2API_") and _name != "HARK2API_HOME":
        del os.environ[_name]

import pytest  # noqa: E402

from config import Config  # noqa: E402


@pytest.fixture
def cfg(tmp_path):
    config = Config(
        base_dir=str(tmp_path),
        poll_interval=0.01,
        settle_seconds=0,
        queue_timeout=2,
        chat_timeout=5,
    )
    config.ensure_dirs()
    return config
