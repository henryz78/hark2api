"""Map upstream and validation errors to HTTP responses."""
from __future__ import annotations

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from services.hark import HarkAuthError, HarkBusyError, HarkError, HarkGenerationError, HarkNetworkError


log = logging.getLogger("hark2api.errors")


def _error_type(status: int) -> str:
    if status == 401:
        return "authentication_error"
    if status == 404:
        return "not_found_error"
    if status == 504:
        return "timeout_error"
    if status == 501:
        return "not_implemented_error"
    if status == 503:
        return "overloaded_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


def openai_error(message: str, status: int) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {
        "message": message,
        "type": _error_type(status),
        "param": None,
        "code": status,
    }})


async def http_error(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        return openai_error(str(exc.detail), exc.status_code)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


async def validation_error(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/v1/"):
        return openai_error("request validation failed", 422)
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


async def auth_error(request: Request, exc: HarkAuthError):
    log.warning("%s %s failed: %s", request.method, request.url.path, exc)
    return openai_error(str(exc), 401) if request.url.path.startswith("/v1/") else JSONResponse(status_code=401, content={"detail": str(exc)})


async def generation_error(request: Request, exc: HarkGenerationError):
    log.warning("%s %s failed: %s", request.method, request.url.path, exc)
    status = 504 if "timed out" in str(exc).lower() else 502
    return openai_error(str(exc), status) if request.url.path.startswith("/v1/") else JSONResponse(status_code=status, content={"detail": str(exc)})


async def busy_error(request: Request, exc: HarkBusyError):
    log.warning("%s %s failed: %s", request.method, request.url.path, exc)
    headers = {"Retry-After": "5"}
    if request.url.path.startswith("/v1/"):
        response = openai_error(str(exc), 503)
        response.headers.update(headers)
        return response
    return JSONResponse(status_code=503, content={"detail": str(exc)}, headers=headers)


async def network_error(request: Request, exc: HarkNetworkError):
    log.warning("%s %s failed: %s", request.method, request.url.path, exc)
    return openai_error(str(exc), 502) if request.url.path.startswith("/v1/") else JSONResponse(status_code=502, content={"detail": str(exc)})


async def upstream_error(request: Request, exc: HarkError):
    log.warning("%s %s failed: %s", request.method, request.url.path, exc)
    return openai_error(str(exc), 502) if request.url.path.startswith("/v1/") else JSONResponse(status_code=502, content={"detail": str(exc)})


def register_error_handlers(app: FastAPI) -> None:
    """Answer /v1/* errors in OpenAI's error shape, others as {"detail": ...}."""
    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(HarkAuthError, auth_error)
    app.add_exception_handler(HarkGenerationError, generation_error)
    app.add_exception_handler(HarkBusyError, busy_error)
    app.add_exception_handler(HarkNetworkError, network_error)
    app.add_exception_handler(HarkError, upstream_error)
