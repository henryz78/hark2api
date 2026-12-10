"""Shared runtime objects and request helpers used by every router."""
from __future__ import annotations

import hmac
import threading

from fastapi import Header, HTTPException, Request

from config import CFG
from services.account_pool import HarkAccountPool
from storage.task_store import TaskStore


CFG.ensure_dirs()
client = HarkAccountPool(CFG)
tasks = TaskStore(
    CFG.tasks_file,
    retention_seconds=CFG.task_retention_days * 86400,
    max_records=CFG.task_max_records,
)


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing Authorization: Bearer <key>")
    return authorization[len("bearer "):].strip()


def _matches(supplied: str, keys: list[str]) -> bool:
    # Compare against every key so timing does not reveal which one matched.
    matched = False
    for key in keys:
        matched |= hmac.compare_digest(supplied.encode(), key.encode())
    return matched


def admin_keys() -> list[str]:
    """Keys allowed on /admin/*: the admin key, or the API key when none is set."""
    key = CFG.admin_key or CFG.api_key
    return [key] if key else []


def auth(authorization: str | None = Header(default=None)):
    """API access (/v1/*). Open when HARK2API_KEY is empty; the admin key also works."""
    if not CFG.api_key:
        return True
    keys = [key for key in (CFG.api_key, CFG.admin_key) if key]
    if not _matches(_bearer(authorization), keys):
        raise HTTPException(401, "invalid API key")
    return True


def admin_auth(authorization: str | None = Header(default=None)):
    """Console access (/admin/*), which can read and export account cookies."""
    keys = admin_keys()
    if not keys:
        return True
    if not _matches(_bearer(authorization), keys):
        raise HTTPException(401, "invalid admin key")
    return True


def base_url(request: Request) -> str:
    return (CFG.public_base.rstrip("/") or str(request.base_url).rstrip("/"))


def own_bases(request: Request) -> list[str]:
    bases = [CFG.public_base.rstrip("/"), str(request.base_url).rstrip("/")]
    return [base for index, base in enumerate(bases) if base and base not in bases[:index]]


def schedule_usage_refresh(result, task_id: str | None = None) -> None:
    account_id = getattr(result, "account_id", None)
    if not account_id:
        return
    client.set_usage_pending(account_id)
    if task_id:
        tasks.update(task_id, usage_status="loading")

    def worker():
        account = client.refresh_usage(
            account_id,
            timeout=min(int(getattr(CFG, "chat_timeout", 120)), 180),
        )
        if task_id:
            usage = account.get("usage")
            tasks.update(
                task_id,
                usage=usage,
                usage_status=(usage or {}).get("status", "error"),
            )

    threading.Thread(
        target=worker,
        daemon=True,
        name=f"hark-usage-{account_id}",
    ).start()
