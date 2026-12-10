"""OpenAI-compatible HTTP facade for Hark: application wiring.

Routes live in api.routes.*; shared objects (account pool, task store, auth)
in api.deps; prompt building in api.prompts; error mapping in api.errors.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.deps import client, tasks
from api.errors import register_error_handlers
from api.observability import RequestLogMiddleware, configure_logging, log
from api.routes import admin, chat, images, pages
from config import CFG
from storage.media import start_media_janitor


__all__ = ["app", "client", "tasks"]

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

configure_logging(CFG.log_level)


def startup_report() -> None:
    """Log what the service runs with and warn about risky settings."""
    stats = client.stats()
    log.info(
        "hark2api ready: %s account(s) (%s enabled), %s request(s) per account, queue wait %.0fs",
        stats.get("total", 0), stats.get("enabled", 0), CFG.account_concurrency, CFG.queue_timeout,
    )
    if not stats.get("total"):
        log.warning("no Hark account configured: add one in the console or set HARK2API_COOKIE")
    exposed = CFG.host not in LOOPBACK_HOSTS
    if not CFG.api_key and exposed:
        log.warning("HARK2API_KEY is empty: anyone who can reach this server can use the API")
    if not (CFG.admin_key or CFG.api_key) and exposed:
        log.warning("no admin key: anyone who can reach the console can read and export account cookies")
    if CFG.media_retention_days > 0:
        log.info("media older than %g day(s) is deleted automatically", CFG.media_retention_days)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    startup_report()
    janitor = None
    if CFG.media_retention_days > 0:
        janitor = start_media_janitor(
            CFG.media_dir,
            CFG.media_retention_days * 86400,
            CFG.media_cleanup_interval,
        )
    try:
        yield
    finally:
        if janitor is not None:
            janitor.set()


app = FastAPI(title="hark2api", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["*"],
)
app.add_middleware(RequestLogMiddleware)
register_error_handlers(app)
for module in (pages, chat, images, admin):
    app.include_router(module.router)
