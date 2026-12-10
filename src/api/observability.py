"""Logging setup, request IDs and the access log.

Every request gets an ID (taken from a well-formed incoming X-Request-ID, or
generated) that is echoed in the response header and attached to each log
line written while handling it, including lines from the worker threads it
starts. Prompts, images and credentials are never logged.
"""
from __future__ import annotations

import contextvars
import logging
import re
import threading
import time
import uuid
from typing import Any, Callable

log = logging.getLogger("hark2api")
access_log = logging.getLogger("hark2api.access")

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("hark2api_request_id", default="-")
_VALID_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def configure_logging(level: str = "INFO") -> None:
    """Attach one stderr handler to the hark2api logger (idempotent)."""
    if not any(getattr(handler, "_hark2api", False) for handler in log.handlers):
        handler = logging.StreamHandler()
        handler._hark2api = True  # type: ignore[attr-defined]
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-7s [%(request_id)s] %(name)s: %(message)s",
            "%Y-%m-%d %H:%M:%S",
        ))
        handler.addFilter(_RequestIdFilter())
        log.addHandler(handler)
        log.propagate = False
    log.setLevel(getattr(logging, level.upper(), logging.INFO))


def spawn(target: Callable[[], Any], name: str | None = None) -> threading.Thread:
    """Start a daemon thread that keeps the caller's request ID for its logs."""
    context = contextvars.copy_context()
    thread = threading.Thread(target=context.run, args=(target,), daemon=True, name=name)
    thread.start()
    return thread


def in_context(func: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap ``func`` to run in a copy of the current context (for executors)."""
    context = contextvars.copy_context()
    return lambda *args, **kwargs: context.copy().run(func, *args, **kwargs)


class RequestLogMiddleware:
    """Pure ASGI middleware, so streaming responses pass through untouched."""

    QUIET_PATHS = ("/healthz", "/readyz", "/favicon.ico")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if _VALID_ID.fullmatch(incoming) else uuid.uuid4().hex[:16]
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status = 500

        async def send_with_id(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"]
                headers.append((b"x-request-id", request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            self._log(scope, status, (time.perf_counter() - started) * 1000)
            request_id_var.reset(token)

    def _log(self, scope, status: int, elapsed_ms: float) -> None:
        method, path = scope.get("method", "-"), scope.get("path", "-")
        if status >= 500:
            level = logging.WARNING
        elif method == "GET" and status < 400 or path in self.QUIET_PATHS:
            # Polling, media and page loads would drown everything else.
            level = logging.DEBUG
        else:
            level = logging.INFO
        access_log.log(level, "%s %s -> %s in %.0fms", method, path, status, elapsed_ms)
