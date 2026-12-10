"""Persistent Hark accounts with concurrent dispatch and failover.

Each account serves at most ``account_concurrency`` requests at a time. A
request takes a free slot on the best account available, waits for one when
every account is busy, and moves to another account when Hark refuses it
before the message was sent (expired cookie, rate limit, quota, outage).
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .hark import QUOTA_STATUSES, HarkAuthError, HarkBusyError, HarkClient, HarkError, HarkResult


log = logging.getLogger("hark2api.pool")


def _cookie_header(account: dict[str, Any]) -> str:
    header = account.get("cookie_header")
    if isinstance(header, str) and header.strip():
        return header.strip()
    cookies = account.get("cookies")
    if isinstance(cookies, dict):
        return "; ".join(f"{name}={value}" for name, value in cookies.items())
    return ""


def _has_credential(account: dict[str, Any]) -> bool:
    return bool(_cookie_header(account) or account.get("cookie_file"))


def quota_blocked_until(account: dict[str, Any], now: float | None = None) -> float | None:
    """Return when an account's exhausted quota resets, or None if it has quota.

    Only trusts usage that was read successfully and whose reset is still
    ahead: once the reset time passes, the stale numbers no longer block.
    """
    usage = account.get("usage")
    if not isinstance(usage, dict) or usage.get("status") != "ready":
        return None
    now = time.time() if now is None else now
    blocked: float | None = None
    for key in ("daily", "monthly"):
        meter = usage.get(key)
        if not isinstance(meter, dict):
            continue
        remaining = meter.get("remaining")
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or remaining > 0:
            continue
        try:
            reset = datetime.fromisoformat(str(meter.get("reset_at"))).timestamp()
        except ValueError:
            continue
        if reset > now:
            blocked = max(blocked or reset, reset)
    return blocked


class AccountStore:
    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.accounts: list[dict[str, Any]] = self._read()

    def _read(self) -> list[dict[str, Any]]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(value, dict):
            value = value.get("accounts", [])
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".accounts.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.accounts, handle, ensure_ascii=False, indent=2)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    @staticmethod
    def _public(account: dict[str, Any]) -> dict[str, Any]:
        result = {key: value for key, value in account.items() if key not in {"cookie_header", "cookie_file", "cookies"}}
        return result

    def has_persisted_accounts(self) -> bool:
        with self.lock:
            return bool(self.accounts)

    def list_public(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self._public(account) for account in self.accounts]

    def list_internal(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(account) for account in self.accounts]

    def get(self, account_id: str) -> dict[str, Any] | None:
        with self.lock:
            for account in self.accounts:
                if str(account.get("id")) == account_id:
                    return dict(account)
        return None

    def add(self, label: str, cookie_header: str) -> dict[str, Any]:
        if not cookie_header.strip():
            raise ValueError("cookie_header must not be empty")
        now = int(time.time())
        account = {
            "id": "acc_" + os.urandom(6).hex(),
            "label": label.strip(),
            "cookie_header": cookie_header.strip(),
            "enabled": True,
            "ok": None,
            "note": "",
            "created_at": now,
            "updated_at": now,
            "last_used": None,
            "use_count": 0,
        }
        with self.lock:
            self.accounts.append(account)
            self._write()
        return self._public(account)

    def update(self, account_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"label", "cookie_header", "enabled"}
        with self.lock:
            for account in self.accounts:
                if str(account.get("id")) != account_id:
                    continue
                for key, value in fields.items():
                    if key in allowed and value is not None:
                        if key == "cookie_header" and not str(value).strip():
                            raise ValueError("cookie_header must not be empty")
                        account[key] = value.strip() if isinstance(value, str) else value
                account["updated_at"] = int(time.time())
                account["ok"] = None if "cookie_header" in fields else account.get("ok")
                self._write()
                return self._public(account)
        return None

    def mark(self, account_id: str, ok: bool, note: str = "") -> None:
        with self.lock:
            for account in self.accounts:
                if str(account.get("id")) == account_id:
                    account["ok"] = ok
                    account["note"] = note[:300]
                    account["checked_at"] = int(time.time())
                    self._write()
                    return

    def used(self, account_id: str) -> None:
        with self.lock:
            for account in self.accounts:
                if str(account.get("id")) == account_id:
                    account["last_used"] = time.time()
                    account["use_count"] = int(account.get("use_count") or 0) + 1
                    self._write()
                    return

    def set_usage(self, account_id: str, usage: dict[str, Any]) -> None:
        with self.lock:
            for account in self.accounts:
                if str(account.get("id")) == account_id:
                    account["usage"] = usage
                    self._write()
                    return

    def set_profile(self, account_id: str, profile: dict[str, Any]) -> None:
        with self.lock:
            for account in self.accounts:
                if str(account.get("id")) == account_id:
                    account["profile"] = profile
                    self._write()
                    return

    def delete(self, account_id: str) -> bool:
        with self.lock:
            original = len(self.accounts)
            self.accounts = [account for account in self.accounts if str(account.get("id")) != account_id]
            if len(self.accounts) == original:
                return False
            self._write()
            return True

    def stats(self) -> dict[str, int]:
        with self.lock:
            enabled = [account for account in self.accounts if account.get("enabled", True)]
            return {
                "total": len(self.accounts),
                "enabled": len(enabled),
                "disabled": len(self.accounts) - len(enabled),
                "healthy": sum(account.get("ok") is True for account in enabled),
                "error": sum(account.get("ok") is False for account in enabled),
            }


class HarkAccountPool:
    def __init__(self, cfg):
        self.cfg = cfg
        self.store = AccountStore(cfg.accounts_file)
        self.lock = threading.RLock()
        self.clients: dict[str, HarkClient] = {}
        self.slots = threading.Condition(self.lock)
        self.active: dict[str, int] = {}
        self.dispatched_at: dict[str, float] = {}
        self.cooldown_until: dict[str, float] = {}
        self.waiting = 0
        self.virtual_status: dict[str, Any] = {
            "ok": None,
            "note": "",
            "use_count": 0,
            "last_used": None,
            "usage": None,
        }

    def _records(self) -> list[dict[str, Any]]:
        persisted = self.store.list_internal()
        if persisted:
            return persisted
        if self.cfg.cookie_header or self.cfg.cookie_file:
            return [{
                "id": "env",
                "label": "environment cookie",
                "cookie_header": self.cfg.cookie_header,
                "cookie_file": self.cfg.cookie_file,
                "enabled": True,
                **self.virtual_status,
            }]
        return []

    def _client(self, account: dict[str, Any]) -> HarkClient:
        account_id = str(account["id"])
        with self.lock:
            client = self.clients.get(account_id)
            if client is None:
                account_cfg = replace(
                    self.cfg,
                    cookie_header=_cookie_header(account),
                    cookie_file=str(account.get("cookie_file") or ""),
                )
                client = HarkClient(account_cfg)
                self.clients[account_id] = client
            return client

    def _available_at(self, account: dict[str, Any], now: float) -> float | None:
        """When a quota block or cooldown on the account ends, if one is active."""
        until = quota_blocked_until(account, now)
        cooldown = self.cooldown_until.get(str(account["id"]))
        if cooldown and cooldown > now:
            until = max(until or cooldown, cooldown)
        return until

    def _tier(self, exclude: set[str]) -> list[dict[str, Any]]:
        """Return the best group of accounts a request should use.

        Healthy accounts first, then ones whose last check failed, and only
        when nothing else is left, accounts that are out of quota or cooling
        down (their numbers may be stale, so they are tried, not refused).
        """
        now = time.time()
        records = [
            record for record in self._records()
            if record.get("enabled", True)
            and _has_credential(record)
            and str(record["id"]) not in exclude
        ]
        ready = [record for record in records if self._available_at(record, now) is None]
        healthy = [record for record in ready if record.get("ok") is not False]
        if healthy:
            return healthy
        if ready:
            return ready
        return sorted(records, key=lambda record: self._available_at(record, now) or 0)

    def _try_acquire(self, exclude: set[str]) -> tuple[dict[str, Any] | None, bool]:
        """Take a free slot. Returns (account, any candidate exists)."""
        with self.lock:
            tier = self._tier(exclude)
            limit = max(1, int(self.cfg.account_concurrency))
            free = [record for record in tier if self.active.get(str(record["id"]), 0) < limit]
            if not free:
                return None, bool(tier)
            account = min(free, key=lambda record: (
                self.active.get(str(record["id"]), 0),
                self.dispatched_at.get(str(record["id"]), 0.0),
                record.get("last_used") or 0,
                record.get("use_count") or 0,
            ))
            account_id = str(account["id"])
            self.active[account_id] = self.active.get(account_id, 0) + 1
            self.dispatched_at[account_id] = time.monotonic()
            return account, True

    def _acquire(
        self,
        exclude: set[str],
        on_status: Callable[[str], None] | None = None,
    ) -> dict[str, Any] | None:
        account, exists = self._try_acquire(exclude)
        if account is not None or not exists:
            return account
        if on_status:
            on_status("queued")
        log.info("all usable accounts are busy; waiting for a free slot")
        waited_from = time.monotonic()
        deadline = waited_from + max(0.0, float(self.cfg.queue_timeout))
        with self.slots:
            self.waiting += 1
            try:
                while True:
                    account, exists = self._try_acquire(exclude)
                    if account is not None or not exists:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        log.warning("gave up after waiting %.0fs for a free account", time.monotonic() - waited_from)
                        raise HarkBusyError("all Hark accounts are busy; try again later")
                    # Wake up periodically too: accounts can be added or re-enabled.
                    self.slots.wait(min(remaining, 1.0))
            finally:
                self.waiting -= 1
        if account is not None:
            log.info("account %s free after waiting %.1fs", account["id"], time.monotonic() - waited_from)
            if on_status:
                on_status("waiting")
        return account

    def _release(self, account_id: str) -> None:
        with self.slots:
            count = self.active.get(account_id, 0) - 1
            if count > 0:
                self.active[account_id] = count
            else:
                self.active.pop(account_id, None)
            self.slots.notify_all()

    def run(
        self,
        prompt: str,
        timeout: int | None = None,
        on_text: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        require_attachment: bool = False,
        input_attachment: tuple[str, str, bytes] | None = None,
        input_attachments: list[tuple[str, str, bytes]] | None = None,
    ) -> HarkResult:
        tried: set[str] = set()
        last_error: HarkError | None = None
        while True:
            account = self._acquire(tried, on_status)
            if account is None:
                break
            account_id = str(account["id"])
            tried.add(account_id)
            started = time.monotonic()
            log.debug("dispatching to account %s", account_id)
            try:
                result = self._client(account).run(
                    prompt,
                    timeout=timeout,
                    on_text=on_text,
                    on_status=on_status,
                    require_attachment=require_attachment,
                    input_attachment=input_attachment,
                    input_attachments=input_attachments,
                )
            except HarkError as exc:
                self._record_failure(account, exc)
                if exc.retryable and not exc.sent:
                    log.warning("account %s failed before sending (%s: %s); trying another account",
                                account_id, type(exc).__name__, exc)
                    last_error = exc
                    continue
                log.warning("account %s failed after %.1fs (%s: %s)",
                            account_id, time.monotonic() - started, type(exc).__name__, exc)
                raise
            finally:
                self._release(account_id)
            result.account_id = account_id
            self._mark_success(account)
            log.info("account %s answered in %.1fs", account_id, time.monotonic() - started)
            return result
        if last_error is not None:
            raise last_error
        raise HarkAuthError("no Hark account is configured")

    def _record_failure(self, account: dict[str, Any], exc: HarkError) -> None:
        account_id = str(account["id"])
        if isinstance(exc, HarkAuthError):
            log.warning("account %s failed authentication; marked unhealthy", account_id)
            self._mark_failure(account, str(exc))
        elif exc.status in QUOTA_STATUSES:
            log.warning("account %s is rate limited or out of quota (HTTP %s); paused for %.0fs",
                        account_id, exc.status, self.cfg.quota_cooldown)
            self.cooldown_until[account_id] = time.time() + float(self.cfg.quota_cooldown)
            self._start_usage_refresh(account_id)
        elif exc.retryable and not exc.sent:
            self.cooldown_until[account_id] = time.time() + float(self.cfg.error_cooldown)

    def _mark_success(self, account: dict[str, Any]) -> None:
        account_id = str(account["id"])
        self.cooldown_until.pop(account_id, None)
        if account_id == "env":
            self.virtual_status.update(ok=True, note="", last_used=time.time(), use_count=self.virtual_status["use_count"] + 1)
        else:
            self.store.mark(account_id, True)
            self.store.used(account_id)

    def _mark_failure(self, account: dict[str, Any], note: str) -> None:
        account_id = str(account["id"])
        if account_id == "env":
            self.virtual_status.update(ok=False, note=note[:300])
        else:
            self.store.mark(account_id, False, note)

    def cookie_count(self) -> int:
        count = 0
        for account in self._records():
            try:
                count += self._client(account).cookie_count()
            except HarkError:
                continue
        return count

    def _with_runtime(self, account: dict[str, Any]) -> dict[str, Any]:
        account_id = str(account.get("id"))
        record = dict(account)
        record["active_requests"] = self.active.get(account_id, 0)
        record["available_at"] = self._available_at(account, time.time()) if account_id else None
        return record

    def list_accounts(self) -> list[dict[str, Any]]:
        return [self._with_runtime(account) for account in self._list_accounts()]

    def _list_accounts(self) -> list[dict[str, Any]]:
        persisted = self.store.list_public()
        if persisted:
            return persisted
        records = self._records()
        return [{
            "id": "env",
            "label": "environment cookie",
            "enabled": True,
            "ok": self.virtual_status["ok"],
            "note": self.virtual_status["note"],
            "use_count": self.virtual_status["use_count"],
            "last_used": self.virtual_status["last_used"],
            "usage": self.virtual_status["usage"],
            "persistent": False,
        }] if records else []

    def export_accounts(self, account_ids: set[str] | None = None) -> dict[str, Any]:
        records = self.store.list_internal() or self._records()
        exported: list[dict[str, Any]] = []
        for account in records:
            account_id = str(account.get("id") or "")
            if account_ids is not None and account_id not in account_ids:
                continue
            cookie_header = _cookie_header(account)
            if not cookie_header and account.get("cookie_file"):
                try:
                    cookie_header = Path(str(account["cookie_file"])).read_text(encoding="utf-8").strip()
                except OSError:
                    cookie_header = ""
            if not cookie_header:
                continue
            exported.append({
                "label": str(account.get("label") or ""),
                "cookie_header": cookie_header,
                "enabled": bool(account.get("enabled", True)),
            })
        return {"version": 1, "accounts": exported}

    def stats(self) -> dict[str, Any]:
        stats = self.store.stats()
        if not self.store.has_persisted_accounts():
            stats = {
                "total": 1 if self._records() else 0,
                "enabled": 1 if self._records() else 0,
                "disabled": 0,
                "healthy": int(self.virtual_status["ok"] is True),
                "error": int(self.virtual_status["ok"] is False),
            }
        stats["busy"] = sum(1 for count in self.active.values() if count > 0)
        stats["active_requests"] = sum(self.active.values())
        stats["waiting"] = self.waiting
        return stats

    def add_account(self, label: str, cookie_header: str) -> dict[str, Any]:
        account = self.store.add(label, cookie_header)
        account_id = str(account["id"])
        record = next(item for item in self._records() if str(item.get("id")) == account_id)
        try:
            profile = self._client(record).get_profile()
        except HarkError as exc:
            self.clients.pop(account_id, None)
            self.store.delete(account_id)
            raise HarkAuthError(f"账号验证失败，未添加：{exc}") from None

        self.store.set_profile(account_id, profile)
        self.store.mark(account_id, True)
        self._start_usage_refresh(account_id)
        return next(
            item for item in self.list_accounts()
            if str(item.get("id")) == account_id
        )

    def update_account(self, account_id: str, **fields: Any) -> dict[str, Any] | None:
        if "cookie_header" in fields:
            current = self.store.get(account_id)
            if current is None:
                return None
            candidate = dict(current)
            candidate["cookie_header"] = str(fields["cookie_header"] or "").strip()
            self.clients.pop(account_id, None)
            try:
                profile = self._client(candidate).get_profile()
            except HarkError as exc:
                self.clients.pop(account_id, None)
                raise HarkAuthError(f"Cookie 验证失败，未更新：{exc}") from None
            result = self.store.update(account_id, **fields)
            self.store.set_profile(account_id, profile)
            self.store.mark(account_id, True)
            self._start_usage_refresh(account_id)
            return next(
                item for item in self.list_accounts()
                if str(item.get("id")) == account_id
            )
        result = self.store.update(account_id, **fields)
        if result and ("cookie_header" in fields or "enabled" in fields):
            self.clients.pop(account_id, None)
        return result

    def delete_account(self, account_id: str) -> bool:
        self.clients.pop(account_id, None)
        return self.store.delete(account_id)

    def test_account(self, account_id: str) -> dict[str, Any]:
        account = next((item for item in self._records() if str(item.get("id")) == account_id), None)
        if account is None:
            raise KeyError(account_id)
        try:
            profile = self._client(account).get_profile()
            self.store.set_profile(account_id, profile)
            self._mark_success(account)
            return {"ok": True, "account_id": account_id, "profile": profile}
        except HarkError as exc:
            self._mark_failure(account, str(exc))
            return {"ok": False, "account_id": account_id, "error": str(exc)}

    def set_usage_pending(self, account_id: str) -> None:
        self._set_usage(account_id, {
            "status": "loading",
            "updated_at": int(time.time()),
        })

    def _start_usage_refresh(self, account_id: str) -> None:
        self.set_usage_pending(account_id)
        threading.Thread(
            target=self.refresh_usage,
            args=(account_id,),
            daemon=True,
            name=f"hark-account-usage-{account_id}",
        ).start()

    def refresh_usage(self, account_id: str, timeout: int | None = None) -> dict[str, Any]:
        account = next((item for item in self._records() if str(item.get("id")) == account_id), None)
        if account is None:
            raise KeyError(account_id)
        try:
            usage = self._client(account).query_usage(timeout=timeout)
            record = {"status": "ready", **usage, "updated_at": int(time.time())}
            self._set_usage(account_id, record)
            if account_id == "env":
                self.virtual_status.update(ok=True, note="")
            else:
                self.store.mark(account_id, True)
        except HarkAuthError as exc:
            self._mark_failure(account, str(exc))
            self._set_usage(account_id, {
                "status": "error",
                "error": str(exc),
                "updated_at": int(time.time()),
            })
        except HarkError as exc:
            self._set_usage(account_id, {
                "status": "error",
                "error": str(exc),
                "updated_at": int(time.time()),
            })
        current = next((item for item in self.list_accounts() if str(item.get("id")) == account_id), None)
        return current or {}

    def _set_usage(self, account_id: str, usage: dict[str, Any]) -> None:
        if account_id == "env":
            self.virtual_status["usage"] = usage
        else:
            self.store.set_usage(account_id, usage)

    @staticmethod
    def attachment_markdown(attachments: list[dict[str, Any]], base_url: str) -> str:
        return HarkClient.attachment_markdown(attachments, base_url)
