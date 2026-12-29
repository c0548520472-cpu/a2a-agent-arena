"""Public market reference; no securities orders, no guesses. Unit = million USD."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, InvalidOperation
import os
import httpx

MAX_PRICE = 10_000_000
UNIT = 1_000_000


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def positive(value):
    try:
        d = Decimal(str(value))
        return d if d.is_finite() and d > 0 else None
    except (InvalidOperation, ValueError):
        return None


def market_quote():
    """Free Finnhub key is optional; quote × reported shares outstanding (millions).
    Returns an estimate with actual quote timestamp, not a promise of real-time data."""
    key = os.getenv("FINNHUB_API_KEY")
    if not key:
        return None
    try:
        headers = {"X-Finnhub-Token": key}
        with httpx.Client(timeout=2.5) as client:
            q = client.get("https://finnhub.io/api/v1/quote", params={"symbol":"MSFT"}, headers=headers)
            p = client.get("https://finnhub.io/api/v1/stock/profile2", params={"symbol":"MSFT"}, headers=headers)
            q.raise_for_status(); p.raise_for_status()
        quote, profile = q.json(), p.json()
        price, shares = positive(quote.get("c")), positive(profile.get("shareOutstanding"))
        timestamp = int(quote["t"])
        if price is None or shares is None or timestamp <= 0 or profile.get("currency") != "USD":
            return None
        return {"market_cap_usd": str(price * shares * UNIT),
                "as_of": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
                "source": "Finnhub: MSFT quote × reported shares outstanding",
                "stale": (datetime.now(timezone.utc).timestamp()-timestamp) > 36*3600}
    except Exception as exc:
        print("Market reference unavailable:", type(exc).__name__)
        return None


def refresh(config, old=None, live=True):
    found = market_quote() if live else None
    if not found:
        previous = old or config.get("market_reference")
        if not isinstance(previous, dict) or not positive(previous.get("market_cap_usd")):
            return None
        found = {**previous, "stale": True}
    return found


def prices(config, reference, previous_floor=0):
    if not reference or not positive(reference.get("market_cap_usd")):
        return None
    half = positive(reference["market_cap_usd"]) / Decimal(2 * UNIT)
    floor = max(config["min_price"], previous_floor, int((half * Decimal("1.20")).to_integral_value(rounding=ROUND_CEILING)))
    if floor > MAX_PRICE:
        return None
    # 50% premium initial anchor, never below protected floor and never above arena limit.
    opening = min(MAX_PRICE, max(floor, config["start_price"], int((half * Decimal("1.50")).to_integral_value(rounding=ROUND_CEILING))))
    return opening, floor
