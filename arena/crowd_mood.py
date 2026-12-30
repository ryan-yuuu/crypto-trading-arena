"""Optional agent tool: how much a coin was talked about, and in what mood.

The numbers come from the AssetFeed market data API and need ASSETFEED_API_KEY
in the environment of the process that hosts the tools. It reads 7 days;
ASSETFEED_DAYS changes that. Docs:
https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=crypto-trading-arena
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date, datetime, timezone

import httpx

from calfkit import ToolContext, agent_tool

log = logging.getLogger(__name__)

CHART_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
DAYS = 7
ALLOWED_DAYS = (3, 7, 14, 30, 90, 180, 365)
RETRY_AFTER_SECONDS = 600

COIN_SLUGS = {"BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "FARTCOIN": "fartcoin"}

# slug -> (UTC day fetched, monotonic expiry or None, ok, body). Agents are invoked
# every tick but the data is daily, so a good answer is kept for the whole day and a
# failed one for a short pause, which keeps the key's request allowance from draining.
_cache: dict[str, tuple[date, float | None, bool, str]] = {}


def _slug_for(product_id: str) -> str | None:
    """Map a Coinbase ("BTC-USD") or Binance ("BTCUSDT") product to a coin slug."""
    symbol = product_id.strip().upper()
    if "-" in symbol:
        symbol = symbol.split("-")[0]
    else:
        for quote in ("USDT", "USDC", "USD"):
            if symbol.endswith(quote):
                symbol = symbol[: -len(quote)]
                break
    return COIN_SLUGS.get(symbol)


def _explain(status: int, days: int) -> str:
    if status == 401:
        return "AssetFeed rejected the key, check ASSETFEED_API_KEY"
    if status == 403:
        return f"the key does not allow {days} days of history, lower ASSETFEED_DAYS"
    if status in (402, 429):
        return "the request limit of the key is reached"
    return f"the API answered HTTP {status}"


async def _fetch_series(
    client: httpx.AsyncClient, slug: str, kind: str, days: int
) -> dict[str, float | None]:
    """Return {date: value} for one daily series; a null value stays None."""
    params = {"class": "crypto", "identifier": slug, "kind": kind, "days": days}
    response = await client.get(CHART_URL, params=params)
    if response.status_code == 422:  # the asset has no data of this kind
        return {}
    response.raise_for_status()
    return {point["date"]: point["value"] for point in response.json()["data"]["series"]}


def _cell(value: float | None) -> str:
    return "n/a" if value is None else f"{value:,.0f}"


async def _fetch_table(
    slug: str, api_key: str, transport: httpx.AsyncBaseTransport | None, days_wanted: int
) -> str:
    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(headers=headers, timeout=10, transport=transport) as client:
        mentions = await _fetch_series(client, slug, "mentions", days_wanted)
        index = await _fetch_series(client, slug, "index", days_wanted)

    days = sorted(mentions.keys() | index.keys())[-days_wanted:]
    if not days:
        return "There is no data for this coin in the last few days."
    lines = [
        f"Latest day: {days[-1]} (UTC, daily values). The data is delayed and does not "
        "describe the current moment.",
        "Sentiment index: 0 is very bearish, 100 is very bullish, n/a is not known.",
        "",
        "| Day | Mentions | Sentiment index |",
        "| --- | --- | --- |",
    ]
    lines += [f"| {d} | {_cell(mentions.get(d))} | {_cell(index.get(d))} |" for d in days]
    lines.append("\nSource: AssetFeed. Context only, not a trading signal.")
    return "\n".join(lines)


async def _crowd_mood(
    product_id: str,
    api_key: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    today: date | None = None,
) -> str:
    slug = _slug_for(product_id)
    if slug is None:
        covered = ", ".join(COIN_SLUGS)
        return f"Crowd mood is not available for {product_id}. Covered coins: {covered}."
    if not api_key:
        return "Crowd mood is unavailable: ASSETFEED_API_KEY is not set for the tools process."

    wanted = os.getenv("ASSETFEED_DAYS") or str(DAYS)
    if wanted not in map(str, ALLOWED_DAYS):
        allowed = ", ".join(map(str, ALLOWED_DAYS))
        return f"Crowd mood is unavailable: ASSETFEED_DAYS must be one of {allowed}."

    today = today or datetime.now(timezone.utc).date()
    cached = _cache.get(slug)
    if cached and cached[0] == today and (cached[1] is None or time.monotonic() < cached[1]):
        ok, body = cached[2], cached[3]
    else:
        try:
            ok, body = True, await _fetch_table(slug, api_key, transport, int(wanted))
        except httpx.HTTPStatusError as e:
            ok, body = False, _explain(e.response.status_code, int(wanted))
        except httpx.HTTPError as e:
            ok, body = False, f"the request failed ({type(e).__name__})"
        except (ValueError, KeyError, TypeError, AttributeError):
            ok, body = False, "the API answer could not be read"
        if not ok:
            log.warning("crowd mood for %s is unavailable: %s", slug, body)
        expires = None if ok else time.monotonic() + RETRY_AFTER_SECONDS
        _cache[slug] = (today, expires, ok, body)

    if not ok:
        return f"Crowd mood is unavailable: {body}."
    return f"Crowd mood for {product_id}\n{body}"


@agent_tool
async def get_crowd_mood(ctx: ToolContext, product_id: str) -> str:
    """See how much a coin was talked about on recent days, and in what mood.

    The values are daily and delayed by a day or more, so they are background for a
    decision, not a picture of the current market.

    Args:
        product_id: Trading pair (e.g., BTC-USD, SOL-USD, BTCUSDT)

    Returns:
        Daily (by default seven days of) mention counts and a 0-100 sentiment index, where
        n/a means the value is not known (it is not zero)
    """
    log.debug(
        "get_crowd_mood: agent=%s product=%s tool_call_id=%s",
        ctx.agent_name, product_id, ctx.tool_call_id,
    )
    return await _crowd_mood(product_id, os.getenv("ASSETFEED_API_KEY", ""))
