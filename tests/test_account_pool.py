"""Dispatch, queueing and failover in HarkAccountPool, with a fake Hark client."""
from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from services import account_pool
from services.account_pool import HarkAccountPool, quota_blocked_until
from services.hark import (
    HarkAuthError,
    HarkBusyError,
    HarkError,
    HarkGenerationError,
    HarkNetworkError,
    HarkResult,
)


class FakeClient:
    """Stands in for HarkClient; behaviour is looked up by the account's cookie."""

    behaviours: dict[str, object] = {}
    calls: list[str] = []

    def __init__(self, cfg):
        self.cookie = cfg.cookie_header

    def run(self, prompt, timeout=None, on_text=None, on_status=None, **_):
        FakeClient.calls.append(self.cookie)
        behaviour = FakeClient.behaviours.get(self.cookie)
        if isinstance(behaviour, BaseException):
            raise behaviour
        if callable(behaviour):
            behaviour()
        return HarkResult("conv", "msg", f"reply from {self.cookie}", [])

    def query_usage(self, timeout=None):
        return {}


def sleeper(seconds):
    return lambda: time.sleep(seconds)


def error(exc: HarkError, sent: bool = False) -> HarkError:
    exc.sent = sent
    return exc


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    FakeClient.behaviours = {}
    FakeClient.calls = []
    monkeypatch.setattr(account_pool, "HarkClient", FakeClient)


@pytest.fixture
def make_pool(cfg, monkeypatch):
    def build(*cookies, **overrides):
        pool = HarkAccountPool(replace(cfg, **overrides))
        monkeypatch.setattr(pool, "_start_usage_refresh", lambda account_id: None)
        ids = [pool.store.add(cookie, cookie)["id"] for cookie in cookies]
        return pool, ids
    return build


def run_in_threads(pool, count, stagger=0.0, statuses=None):
    results: list = [None] * count
    errors: list = [None] * count

    def work(index):
        try:
            on_status = (lambda stage: statuses[index].append(stage)) if statuses else None
            results[index] = pool.run("hi", on_status=on_status)
        except Exception as exc:  # recorded for the assertions
            errors[index] = exc

    threads = [threading.Thread(target=work, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
        time.sleep(stagger)
    for thread in threads:
        thread.join(10)
    return results, errors


def test_concurrent_requests_spread_over_idle_accounts(make_pool):
    pool, ids = make_pool("a", "b")
    FakeClient.behaviours = {"a": sleeper(0.3), "b": sleeper(0.3)}

    started = time.monotonic()
    results, errors = run_in_threads(pool, 2)
    elapsed = time.monotonic() - started

    assert errors == [None, None]
    assert {result.account_id for result in results} == set(ids)
    assert elapsed < 0.55, "the two requests should run in parallel"


def test_single_account_queues_second_request(make_pool):
    pool, [account_id] = make_pool("a")
    FakeClient.behaviours = {"a": sleeper(0.3)}
    statuses = [[], []]

    results, errors = run_in_threads(pool, 2, stagger=0.05, statuses=statuses)

    assert errors == [None, None]
    assert all(result.account_id == account_id for result in results)
    assert statuses[0] == []
    assert statuses[1] == ["queued", "waiting"]


def test_account_concurrency_allows_parallel_use_of_one_account(make_pool):
    pool, _ = make_pool("a", account_concurrency=2)
    FakeClient.behaviours = {"a": sleeper(0.3)}

    started = time.monotonic()
    _, errors = run_in_threads(pool, 2)

    assert errors == [None, None]
    assert time.monotonic() - started < 0.55


def test_queue_timeout_raises_busy(make_pool):
    pool, _ = make_pool("a", queue_timeout=0.1)
    FakeClient.behaviours = {"a": sleeper(0.5)}

    _, errors = run_in_threads(pool, 2, stagger=0.05)

    assert errors[0] is None
    assert isinstance(errors[1], HarkBusyError)


def test_fails_over_on_rate_limit_before_send(make_pool):
    pool, [first, second] = make_pool("a", "b")
    FakeClient.behaviours = {"a": error(HarkError("slow down", status=429, retryable=True))}

    result = pool.run("hi")

    assert result.account_id == second
    assert FakeClient.calls == ["a", "b"]
    assert pool.cooldown_until[first] > time.time()
    # The cooled-down account is skipped by the next request.
    FakeClient.calls.clear()
    pool.run("again")
    assert FakeClient.calls == ["b"]


def test_auth_failure_marks_account_and_fails_over(make_pool):
    pool, [first, second] = make_pool("a", "b")
    FakeClient.behaviours = {"a": error(HarkAuthError("expired"))}

    result = pool.run("hi")

    assert result.account_id == second
    assert pool.store.get(first)["ok"] is False
    assert pool.store.get(second)["ok"] is True


def test_no_failover_once_message_was_sent(make_pool):
    pool, _ = make_pool("a", "b")
    FakeClient.behaviours = {"a": error(HarkNetworkError("reset"), sent=True)}

    with pytest.raises(HarkNetworkError):
        pool.run("hi")
    assert FakeClient.calls == ["a"]


def test_non_retryable_error_is_raised_without_failover(make_pool):
    pool, _ = make_pool("a", "b")
    FakeClient.behaviours = {"a": error(HarkGenerationError("no image"))}

    with pytest.raises(HarkGenerationError):
        pool.run("hi")
    assert FakeClient.calls == ["a"]


def test_last_error_raised_when_every_account_fails(make_pool):
    pool, _ = make_pool("a", "b")
    FakeClient.behaviours = {
        "a": error(HarkAuthError("a expired")),
        "b": error(HarkAuthError("b expired")),
    }

    with pytest.raises(HarkAuthError, match="b expired"):
        pool.run("hi")


def test_no_accounts_configured(make_pool):
    pool, _ = make_pool()
    with pytest.raises(HarkAuthError, match="no Hark account"):
        pool.run("hi")


def test_slots_released_after_errors(make_pool):
    pool, [account_id] = make_pool("a")
    FakeClient.behaviours = {"a": error(HarkGenerationError("boom"))}
    with pytest.raises(HarkGenerationError):
        pool.run("hi")
    assert pool.active == {}
    assert pool.stats()["active_requests"] == 0


def _usage(remaining: int, reset: datetime) -> dict:
    meter = {"remaining": remaining, "reset_at": reset.isoformat()}
    return {"status": "ready", "daily": meter, "monthly": {"remaining": 100, "reset_at": reset.isoformat()}}


def test_exhausted_account_is_skipped(make_pool):
    pool, [first, second] = make_pool("a", "b")
    reset = datetime.now(timezone.utc) + timedelta(hours=2)
    pool.store.set_usage(first, _usage(0, reset))

    for _ in range(3):
        assert pool.run("hi").account_id == second
    listed = {account["id"]: account for account in pool.list_accounts()}
    assert listed[first]["available_at"] == pytest.approx(reset.timestamp(), abs=1)
    assert listed[second]["available_at"] is None


def test_exhausted_account_still_tried_when_nothing_else(make_pool):
    pool, [only] = make_pool("a")
    pool.store.set_usage(only, _usage(0, datetime.now(timezone.utc) + timedelta(hours=2)))

    assert pool.run("hi").account_id == only


def test_quota_blocked_until_ignores_past_reset_and_errors():
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    future = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert quota_blocked_until({"usage": _usage(0, past)}) is None
    assert quota_blocked_until({"usage": _usage(5, future)}) is None
    assert quota_blocked_until({"usage": {"status": "error"}}) is None
    assert quota_blocked_until({"usage": _usage(0, future)}) == pytest.approx(future.timestamp())


def test_disabled_account_is_never_used(make_pool):
    pool, [first, second] = make_pool("a", "b")
    pool.store.update(first, enabled=False)
    for _ in range(3):
        assert pool.run("hi").account_id == second


def test_stats_report_busy_accounts(make_pool):
    pool, _ = make_pool("a", "b")
    FakeClient.behaviours = {"a": sleeper(0.3), "b": sleeper(0.3)}
    thread = threading.Thread(target=pool.run, args=("hi",))
    thread.start()
    time.sleep(0.1)
    stats = pool.stats()
    thread.join()
    assert stats["busy"] == 1
    assert stats["active_requests"] == 1
    assert pool.stats()["busy"] == 0


def test_environment_cookie_used_without_persisted_accounts(cfg, monkeypatch):
    pool = HarkAccountPool(replace(cfg, cookie_header="env-cookie"))
    result = pool.run("hi")
    assert result.account_id == "env"
    assert FakeClient.calls == ["env-cookie"]
    assert pool.list_accounts()[0]["ok"] is True
