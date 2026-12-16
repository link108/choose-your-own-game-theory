"""Spending caps on model calls, and rate limits on sign-in."""

import json

import pytest
from pydantic import BaseModel
from starlette.requests import Request

from app.config import get_settings
from app.services import limits, llm
from tests.conftest import draft_json

CREDS = {"email": "player@example.com", "password": "password-123"}


class Echo(BaseModel):
    message: str


def request_with(headers: dict[str, str], peer: str = "10.0.0.1") -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "headers": raw, "client": (peer, 1234)})


def test_client_key_ignores_the_spoofable_header():
    assert limits.client_key(request_with({"X-Forwarded-For": "1.2.3.4"})) == "10.0.0.1"
    key = limits.client_key(
        request_with({"X-Forwarded-For": "1.2.3.4", "CF-Connecting-IP": "203.0.113.7"})
    )
    assert key == "203.0.113.7"


def test_client_key_groups_an_ipv6_network():
    a = limits.client_key(request_with({"CF-Connecting-IP": "2001:db8:1:2::1"}))
    b = limits.client_key(request_with({"CF-Connecting-IP": "2001:db8:1:2:ffff::9"}))
    c = limits.client_key(request_with({"CF-Connecting-IP": "2001:db8:1:3::1"}))
    assert a == b != c


def test_window_refills_as_hits_expire(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(limits.time, "monotonic", lambda: now[0])
    window = limits.SlidingWindow()
    assert [window.allow("k", 2, 60) for _ in range(3)] == [True, True, False]
    assert window.allow("other", 2, 60)
    now[0] += 60
    assert window.allow("k", 2, 60)


async def test_daily_budget_counts_retries_and_stops_calling_the_model(db, fake_chat, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_calls_per_day", 4)
    fake = fake_chat("not json")

    with pytest.raises(llm.LLMError):  # three attempts, all invalid, all paid for
        await llm.generate(db, "echo", "sys", "one", Echo)
    with pytest.raises(limits.LLMBudgetExceeded):
        await llm.generate(db, "echo", "sys", "two", Echo)

    assert len(fake.calls) == 4


async def test_cached_answers_do_not_spend_budget(db, fake_chat, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_calls_per_day", 1)
    fake_chat(json.dumps({"message": "hi"}))
    await llm.generate(db, "echo", "sys", "user", Echo)
    assert (await llm.generate(db, "echo", "sys", "user", Echo)).message == "hi"


async def test_exhausted_budget_is_a_readable_429(client, fake_chat, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_calls_per_day", 0)
    fake = fake_chat(draft_json())
    res = await client.post("/api/scenarios/draft", json={"concept": "a heist"})
    assert res.status_code == 429
    assert "limit for today" in res.json()["detail"]
    assert fake.calls == []


async def test_new_guest_sessions_do_not_reset_the_ai_limit(client, fake_chat, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_requests_per_client_hour", 2)
    fake_chat(draft_json())
    codes = []
    for i in range(3):
        client.cookies.clear()
        res = await client.post("/api/scenarios/draft", json={"concept": f"idea {i}"})
        codes.append(res.status_code)
    assert codes == [200, 200, 429]


async def test_every_route_that_reaches_the_model_is_limited(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_requests_per_client_hour", 0)
    an_id = "00000000-0000-0000-0000-000000000000"
    for path in [
        "/api/scenarios/draft",
        f"/api/scenarios/{an_id}/context-intake",
        f"/api/scenarios/{an_id}/playthroughs",
        f"/api/scenarios/{an_id}/insight",
        f"/api/playthroughs/{an_id}/choice",
        f"/api/playthroughs/{an_id}/suggest-action",
        f"/api/playthroughs/{an_id}/regenerate",
        f"/api/playthroughs/{an_id}/analysis",
    ]:
        assert (await client.post(path, json={})).status_code == 429, path


async def test_password_guessing_is_cut_off(client, auth_settings, outbox):
    assert (await client.post("/api/auth/register", json=CREDS)).status_code == 201
    wrong = {**CREDS, "password": "wrong-password"}
    codes = [
        (await client.post("/api/auth/login", json=wrong)).status_code
        for _ in range(limits.LOGIN_PER_CLIENT + 1)
    ]
    assert codes == [401] * limits.LOGIN_PER_CLIENT + [429]
    # the owner, elsewhere, is not locked out
    res = await client.post(
        "/api/auth/login", json=CREDS, headers={"CF-Connecting-IP": "203.0.113.7"}
    )
    assert res.status_code == 200


async def test_guessing_one_account_from_many_addresses_is_capped(client, auth_settings):
    codes = []
    for i in range(limits.LOGIN_PER_EMAIL + 1):
        res = await client.post(
            "/api/auth/login", json=CREDS, headers={"CF-Connecting-IP": f"203.0.113.{i}"}
        )
        codes.append(res.status_code)
    assert codes[-2:] == [401, 429]
