"""Unit tests for arena.crowd_mood. All API responses are mocked; no key is needed."""

from __future__ import annotations

import sys
import types
from datetime import date, timedelta

import httpx
import pytest

import arena.crowd_mood as crowd_mood
from arena.crowd_mood import _crowd_mood, _slug_for, get_crowd_mood

TODAY = date(2026, 6, 20)
# Seven days ending the day before yesterday, as the API can lag behind.
DAYS = [(TODAY - timedelta(days=n)).isoformat() for n in range(8, 1, -1)]
MENTIONS = [1100, 1200, 1300, 1400, 1500, 1600, 1700]
INDEX = [41, 42, 43, None, 45, 46, None]


@pytest.fixture(autouse=True)
def _empty_cache():
    crowd_mood._cache.clear()
    yield
    crowd_mood._cache.clear()


def _series(kind: str, values: list) -> httpx.Response:
    series = [{"date": d, "value": v} for d, v in zip(DAYS, values)]
    return httpx.Response(200, json={"success": True, "data": {"kind": kind, "series": series}})


def _transport(requests: list, responses: dict | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        kind = request.url.params["kind"]
        if responses and kind in responses:
            return responses[kind]
        return _series(kind, MENTIONS if kind == "mentions" else INDEX)

    return httpx.MockTransport(handler)


async def _call(transport, product_id="BTC-USD", today=TODAY, api_key="test-key"):
    return await _crowd_mood(product_id, api_key, transport=transport, today=today)


@pytest.mark.parametrize(
    "product_id,slug",
    [
        ("BTC-USD", "bitcoin"),
        ("BTCUSDT", "bitcoin"),
        ("sol-usd", "solana"),
        ("FARTCOINUSDT", "fartcoin"),
        ("ETH-USDC", "ethereum"),
        ("NOPE-USD", None),
        ("USDT", None),
    ],
)
def test_product_ids_map_to_coin_slugs(product_id, slug):
    assert _slug_for(product_id) == slug


async def test_requests_seven_days_of_both_series():
    requests: list = []
    await _call(_transport(requests))

    assert [r.url.params["kind"] for r in requests] == ["mentions", "index"]
    for request in requests:
        assert request.url.host == "api.assetfeed.com"
        assert request.url.path == "/api/v2/get_chart_data"
        assert request.url.params["class"] == "crypto"
        assert request.url.params["identifier"] == "bitcoin"
        assert request.url.params["days"] == "7"
        assert request.headers["Authorization"] == "Bearer test-key"


async def test_table_lists_the_seven_days_that_arrived():
    text = await _call(_transport([]))

    assert f"Latest day: {DAYS[-1]}" in text
    assert f"| {DAYS[0]} | 1,100 | 41 |" in text
    assert sum(line.startswith("| 20") for line in text.splitlines()) == 7


async def test_null_sentiment_is_not_shown_as_zero():
    text = await _call(_transport([]))

    assert f"| {DAYS[3]} | 1,400 | n/a |" in text
    assert f"| {DAYS[-1]} | 1,700 | n/a |" in text


async def test_asset_without_index_data_still_shows_mentions():
    no_data = httpx.Response(422, json={"success": False, "error": {"code": "no_data"}})
    text = await _call(_transport([], {"index": no_data}))

    assert f"| {DAYS[0]} | 1,100 | n/a |" in text


async def test_empty_series_say_there_is_no_data():
    empty = {"mentions": _series("mentions", []), "index": _series("index", [])}
    assert "no data" in await _call(_transport([], empty))


async def test_missing_key_makes_no_request():
    requests: list = []
    text = await _call(_transport(requests), api_key="")

    assert "ASSETFEED_API_KEY" in text
    assert requests == []


async def test_unknown_product_makes_no_request():
    requests: list = []
    text = await _call(_transport(requests), product_id="NOPE-USD")

    assert "NOPE-USD" in text
    assert requests == []


async def test_result_is_reused_until_the_utc_day_changes():
    requests: list = []
    transport = _transport(requests)

    first = await _call(transport)
    assert await _call(transport, product_id="BTCUSDT") == first.replace("BTC-USD", "BTCUSDT")
    assert len(requests) == 2

    await _call(transport, today=TODAY + timedelta(days=1))
    assert len(requests) == 4


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(429, json={"success": False, "error": {"code": "too_many_requests"}}),
        httpx.Response(401, json={"success": False, "error": {"code": "unauthorized"}}),
        httpx.Response(500, text="<html>oops</html>"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"success": True, "data": None}),
        httpx.Response(200, json=[]),
    ],
)
async def test_api_failures_become_a_message(response):
    requests: list = []
    transport = _transport(requests, {"mentions": response})

    assert (await _call(transport)).startswith("Crowd mood is unavailable")
    # A failure is remembered for a while, so every tick does not retry.
    assert (await _call(transport)).startswith("Crowd mood is unavailable")
    assert len(requests) == 1


async def test_failure_is_retried_after_the_pause(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(crowd_mood.time, "monotonic", lambda: clock[0])
    requests: list = []
    transport = _transport(requests, {"mentions": httpx.Response(500)})

    await _call(transport)
    clock[0] += crowd_mood.RETRY_AFTER_SECONDS + 1
    await _call(transport)

    assert len(requests) == 2


async def test_network_error_becomes_a_message():
    def handler(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    text = await _call(httpx.MockTransport(handler))
    assert text.startswith("Crowd mood is unavailable")


async def test_tool_reads_the_key_from_the_environment(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    ctx = types.SimpleNamespace(agent_name="tester", tool_call_id="tc-1")

    text = await get_crowd_mood._tool.function(ctx, "BTC-USD")

    assert "ASSETFEED_API_KEY" in text
    assert get_crowd_mood.tool_schema.name == "get_crowd_mood"


@pytest.mark.parametrize("flag,expected", [([], False), (["--crowd-mood"], True)])
async def test_only_a_flagged_agent_gets_the_tool(monkeypatch, flag, expected):
    import deploy.agent as deploy_agent

    built = {}

    class _Worker:
        def __init__(self, *args, **kwargs):
            pass

        async def run(self):
            pass

    monkeypatch.setattr(deploy_agent, "Client", types.SimpleNamespace(connect=lambda url: None))
    monkeypatch.setattr(deploy_agent, "OpenAIModelClient", lambda **kwargs: None)
    monkeypatch.setattr(deploy_agent, "Agent", lambda name, **kwargs: built.update(kwargs))
    monkeypatch.setattr(deploy_agent, "Worker", _Worker)
    argv = ["agent", "--name", "a", "--strategy", "default", "--model-id", "m"]
    argv += ["--api-key", "k", "--bootstrap-servers", "localhost:9092", *flag]
    monkeypatch.setattr(sys, "argv", argv)

    await deploy_agent.main()

    assert (get_crowd_mood in built["tools"]) is expected


@pytest.mark.parametrize(
    "status,message",
    [
        (401, "rejected the key"),
        (402, "request limit of the key is reached"),
        (403, "does not allow 7 days of history"),
        (429, "request limit of the key is reached"),
    ],
)
async def test_key_and_limit_errors_are_explained(status, message):
    refused = httpx.Response(status, json={"success": False})

    text = await _call(_transport([], {"mentions": refused}))

    assert message in text


async def test_days_can_be_raised(monkeypatch):
    monkeypatch.setenv("ASSETFEED_DAYS", "30")
    requests: list = []

    await _call(_transport(requests))

    assert [r.url.params["days"] for r in requests] == ["30", "30"]


async def test_unsupported_days_makes_no_request(monkeypatch):
    monkeypatch.setenv("ASSETFEED_DAYS", "10")
    requests: list = []

    text = await _call(_transport(requests))

    assert "ASSETFEED_DAYS must be one of 3, 7, 14" in text
    assert requests == []
