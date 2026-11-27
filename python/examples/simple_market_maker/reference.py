"""Reference price: a public Binance ``bookTicker`` stream (no API key needed).

The stream pushes the best bid and ask whenever either changes. The reference is their
mid. A feed is *fresh* only while its last message is younger than ``max_age``; the bot
quotes nothing off a stale reference. An optional second feed is used only while the
first one is stale.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from websockets.asyncio.client import connect

URLS = {
    "binance_futures": "wss://fstream.binance.com/ws/{symbol}@bookTicker",
    "binance_spot": "wss://stream.binance.com:9443/ws/{symbol}@bookTicker",
}

Clock = Callable[[], float]


def feed_url(source: str, symbol: str) -> str:
    return URLS[source].format(symbol=symbol.lower())


def parse_book_ticker(raw: str | bytes) -> tuple[Decimal, Decimal] | None:
    """``(best bid, best ask)`` of a ``bookTicker`` message, or ``None`` if it is not one."""
    try:
        msg = json.loads(raw)
        bid, ask = Decimal(msg["b"]), Decimal(msg["a"])
    except (ValueError, KeyError, TypeError, InvalidOperation):
        return None
    if not (bid.is_finite() and ask.is_finite()) or bid <= 0 or ask <= 0 or bid > ask:
        return None  # a crossed or empty quote is not a price
    return bid, ask


@dataclass(frozen=True)
class Tick:
    bid: Decimal
    ask: Decimal
    received_at: float  # monotonic seconds

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2


class BookTickerFeed:
    """One stream. ``run()`` keeps it connected until cancelled; ``latest`` is the last tick."""

    def __init__(self, name: str, url: str, clock: Clock = time.monotonic) -> None:
        self.name = name
        self.url = url
        self.latest: Tick | None = None
        self.connected = False
        self._clock = clock

    def on_message(self, raw: str | bytes) -> None:
        parsed = parse_book_ticker(raw)
        if parsed is not None:
            self.latest = Tick(parsed[0], parsed[1], self._clock())

    def fresh(self, max_age: float) -> Tick | None:
        tick = self.latest
        if tick is None or self._clock() - tick.received_at > max_age:
            return None
        return tick

    async def run(self) -> None:
        delay = 1.0
        while True:
            try:
                async with connect(self.url, open_timeout=10) as ws:
                    self.connected = True
                    delay = 1.0
                    async for raw in ws:
                        self.on_message(raw)
            except asyncio.CancelledError:
                raise
            except Exception:  # any failure means "reconnect"; the staleness check guards the rest
                pass
            finally:
                self.connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15.0)


class ReferencePrice:
    """The primary feed, with an optional fallback used only while the primary is stale."""

    def __init__(self, primary: BookTickerFeed, fallback: BookTickerFeed | None = None) -> None:
        self.primary = primary
        self.fallback = fallback

    def current(self, max_age: float) -> tuple[Decimal, str] | None:
        """``(mid, source name)`` from the first fresh feed, or ``None`` if all are stale."""
        for feed in (self.primary, self.fallback):
            if feed is None:
                continue
            tick = feed.fresh(max_age)
            if tick is not None:
                return tick.mid, feed.name
        return None

    async def run(self) -> None:
        tasks = [asyncio.create_task(f.run()) for f in (self.primary, self.fallback) if f]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
