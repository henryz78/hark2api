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
from api.routes import admin, chat, images, pages
from config import CFG
from storage.media import start_media_janitor


__all__ = ["app", "client", "tasks"]


@asynccontextmanager
async def lifespan(_app: FastAPI):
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
register_error_handlers(app)
for module in (pages, chat, images, admin):
    app.include_router(module.router)
