"""Console page, static assets and health checks."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response

from api.deps import client
from config import PROJECT_DIR


router = APIRouter()


def _admin_html() -> str:
    try:
        return (PROJECT_DIR / "web" / "admin.html").read_text(encoding="utf-8")
    except OSError:
        return "<!doctype html><title>hark2api</title><p>admin.html is missing.</p>"


@router.get("/", response_class=HTMLResponse)
def root():
    return _admin_html()


@router.get("/admin", response_class=HTMLResponse)
def admin_page():
    return _admin_html()


@router.get("/favicon.ico")
def favicon():
    return Response(content=b"", media_type="image/x-icon")


@router.get("/docs/images/qq-group.png")
def community_qr():
    path = PROJECT_DIR / "docs" / "images" / "qq-group.png"
    if not path.is_file():
        raise HTTPException(404, "community QR code not found")
    return FileResponse(path, media_type="image/png")


@router.get("/healthz")
def healthz():
    return {"ok": True, "service": "hark2api", "cookie_configured": client.cookie_count() > 0}


@router.get("/readyz")
def readyz():
    if not client.cookie_count():
        raise HTTPException(503, "HARK2API_COOKIE or HARK2API_COOKIE_FILE is not configured")
    return {"ok": True}
