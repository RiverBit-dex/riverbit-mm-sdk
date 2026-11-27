"""The simple market maker example runs end to end against fakes.

No network: the exchange is an in-process fake behind ``httpx.MockTransport`` and the
reference feed is fed by hand or by a local WebSocket server.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import sys
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from websockets.asyncio.server import ServerConnection, serve

from riverbit_mm import ExchangeClient, InfoClient, Signer

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
if str(EXAMPLES) not in sys.path:
    sys.path.insert(0, str(EXAMPLES))

from simple_market_maker import cli, keys, quoting  # noqa: E402
from simple_market_maker.bot import (  # noqa: E402
    Bot,
    LiveExecutor,
    ShadowExecutor,
    make_cloid,
)
from simple_market_maker.config import ConfigError, Settings, parse  # noqa: E402
from simple_market_maker.config import load as load_config  # noqa: E402
from simple_market_maker.reference import (  # noqa: E402
    BookTickerFeed,
    ReferencePrice,
    feed_url,
    parse_book_ticker,
)

MASTER = "0x" + "22" * 20
D = Decimal

RAW: dict[str, Any] = {
    "market": {"coin": "BTC"},
    "exchange": {"base_url": "https://api.example.test", "account": MASTER},
    "reference": {"source": "binance_futures", "symbol": "BTCUSDT", "max_age_ms": 3000},
    "quoting": {"levels_bp": [2, 5, 10], "size_per_level": "0.001", "requote_threshold_bp": 0.5},
    "volatility": {"baseline_bp": 1, "max_multiplier": 3},
    "risk": {"max_position": "0.01"},
    "mode": {"shadow": False},
}


def settings(**changes: Any) -> Settings:
    return dataclasses.replace(parse(RAW), **changes)


# ------------------------------------------------------------------ a fake exchange


class Venue:
    """Answers ``/info`` and ``/exchange`` like a tiny exchange for one market."""

    def __init__(self) -> None:
        self.orders: dict[int, dict[str, Any]] = {}
        self.exchange_requests: list[dict[str, Any]] = []
        self.info_types: list[str] = []
        self.canceled: dict[str, dict[str, Any]] = {}
        self.position = "0"
        self.requests_used = 0
        self.fail_next_exchange = False  # answer 500 (after executing if execute_on_failure)
        self.execute_on_failure = False
        self._oids = iter(range(1000, 100000))

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def actions(self) -> list[str]:
        return [r["action"]["type"] for r in self.exchange_requests]

    def cloids(self) -> set[str]:
        return {o["cloid"] for o in self.orders.values()}

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/info":
            return self.info(body)
        self.exchange_requests.append(body)
        action = body["action"]
        statuses: list[Any] = []
        if action["type"] == "order":
            for o in action["orders"]:
                oid = next(self._oids)
                self.orders[oid] = {
                    "coin": "BTC",
                    "side": "B" if o["b"] else "A",
                    "limitPx": o["p"],
                    "sz": o["s"],
                    "oid": oid,
                    "cloid": o["c"],
                    "reduceOnly": o["r"],
                }
                statuses.append({"resting": {"oid": oid}})
        elif action["type"] == "batchModify":
            for m in action["modifies"]:
                old = self.orders.pop(m["oid"])
                oid = next(self._oids)
                o = m["order"]
                self.orders[oid] = {
                    **old,
                    "oid": oid,
                    "limitPx": o["p"],
                    "sz": o["s"],
                    "reduceOnly": o["r"],
                }
                statuses.append({"resting": {"oid": oid}})
        elif action["type"] == "cancelByCloid":
            for c in action["cancels"]:
                found = [k for k, v in self.orders.items() if v["cloid"] == c["cloid"]]
                for k in found:
                    self.canceled[c["cloid"]] = self.orders.pop(k)
                statuses.append("success" if found else {"error": "never placed"})
        if self.fail_next_exchange:
            self.fail_next_exchange = False
            if not self.execute_on_failure:
                for k in list(self.orders):  # undo: the request never ran
                    if self.orders[k]["cloid"] in {o.get("c") for o in action.get("orders", [])}:
                        del self.orders[k]
            return httpx.Response(500, text="boom")
        return httpx.Response(
            200, json={"status": "ok", "response": {"data": {"statuses": statuses}}}
        )

    def info(self, body: dict[str, Any]) -> httpx.Response:
        kind = body["type"]
        self.info_types.append(kind)
        answers: dict[str, Any] = {
            "chainIdentity": {"nextAgentChainId": 12589},
            "metaAndAssetCtxs": [
                {"universe": [{"name": "BTC", "szDecimals": 5, "status": "active"}]},
                [],
            ],
            "l2Book": {
                "coin": "BTC",
                "time": 1,
                "levels": [
                    [{"px": "59999.0", "sz": "1", "n": 1}, {"px": "59990.0", "sz": "1", "n": 1}],
                    [{"px": "60001.0", "sz": "1", "n": 1}, {"px": "60010.0", "sz": "1", "n": 1}],
                ],
            },
            "userRole": {"role": "agent", "data": {"user": MASTER}},
            "clearinghouseState": {
                "assetPositions": (
                    [{"type": "oneWay", "position": {"coin": "BTC", "szi": self.position}}]
                    if D(self.position)
                    else []
                )
            },
            "frontendOpenOrders": list(self.orders.values()),
            "userRateLimit": {
                "cumVlm": "0",
                "nRequestsCap": 10000,
                "nRequestsUsed": self.requests_used,
                "nRequestsSurplus": 0,
            },
        }
        if kind == "orderStatus":
            key = body["oid"]
            for order in self.orders.values():
                if key in (order["oid"], order["cloid"]):
                    reply = {"status": "open", "order": {"oid": order["oid"]}}
                    return httpx.Response(
                        200, json={"status": "order", "height": 5, "order": reply}
                    )
            gone = self.canceled.get(key)
            if gone is not None:
                reply = {"status": "canceled", "order": {"oid": gone["oid"]}}
                return httpx.Response(200, json={"status": "order", "height": 5, "order": reply})
            return httpx.Response(200, json={"status": "unknownOid", "height": 5})
        return httpx.Response(200, json=answers[kind])


class Rig:
    """A bot wired to a fake venue, a hand-fed reference and a fake clock."""

    def __init__(
        self, venue: Venue, cfg: Settings, *, shadow: bool = False, verbose: bool = False
    ) -> None:
        self.venue = venue
        self.now = 1000.0
        self.out: list[str] = []
        self.mid = "60000"
        self.feed = BookTickerFeed("binance_futures", "ws://unused", clock=lambda: self.now)
        self.http = venue.client()
        self.info = InfoClient("https://api.example.test", http_client=self.http)
        self.exchange = ExchangeClient(
            "https://api.example.test", Signer("0x" + "01" * 32), http_client=self.http
        )
        self.bot = Bot(
            cfg,
            info=self.info,
            executor=ShadowExecutor() if shadow else LiveExecutor(self.exchange),
            reference=ReferencePrice(self.feed),
            account=MASTER,
            log=self.out.append,
            clock=lambda: self.now,
            verbose=verbose,
        )

    def tick(self, mid: str, spread: str = "1") -> None:
        self.mid = mid
        half = D(spread) / 2
        bid, ask = D(mid) - half, D(mid) + half
        self.feed.on_message(json.dumps({"e": "bookTicker", "b": str(bid), "a": str(ask)}))

    async def step(self, seconds: float = 1.0, *, fresh: bool = True) -> None:
        """Advance the clock, then (unless ``fresh=False``) deliver the last reference again."""
        self.now += seconds
        if fresh:
            self.tick(self.mid)
        await self.bot.step()

    async def close(self) -> None:
        await self.http.aclose()


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    r = Rig(Venue(), settings())
    r.tick("60000")
    await r.bot.start()
    yield r
    await r.close()


# ------------------------------------------------------------------ quoting maths


RULES = quoting.MarketRules(5, D(1))


def ladder(
    mid: str = "60000",
    position: str = "0",
    mult: str = "1",
    levels: tuple[int, ...] = (2, 5, 10),
    size: str = "0.001",
    max_position: str = "0.01",
    rules: quoting.MarketRules = RULES,
) -> dict[quoting.Slot, quoting.Target]:
    params = quoting.LadderParams(tuple(D(x) for x in levels), D(size), D(max_position), rules)
    return quoting.build_ladder(D(mid), D(position), D(mult), params)


def test_ladder_has_equal_sizes_around_the_mid() -> None:
    quotes = ladder()
    assert {s: (t.price, t.size) for s, t in quotes.items()} == {
        ("buy", 0): (D(59988), D("0.001")),
        ("buy", 1): (D(59970), D("0.001")),
        ("buy", 2): (D(59940), D("0.001")),
        ("sell", 0): (D(60012), D("0.001")),
        ("sell", 1): (D(60030), D("0.001")),
        ("sell", 2): (D(60060), D("0.001")),
    }
    assert not any(t.reduce_only for t in quotes.values())


def test_volatility_widens_the_offsets_and_is_capped() -> None:
    cap = D(3)
    assert quoting.vol_multiplier(None, D(1), cap) == 1  # not enough samples yet
    assert quoting.vol_multiplier(D("0.4"), D(1), cap) == 1  # calm: never narrower
    assert quoting.vol_multiplier(D("2.5"), D(1), cap) == D("2.5")
    assert quoting.vol_multiplier(D(50), D(1), cap) == cap  # truncated at the limit
    wide = ladder(mult="2.5")
    assert wide[("buy", 0)].price == D(59970)  # 2bp x 2.5 = 5bp
    assert wide[("sell", 2)].price == D(60150)  # 10bp x 2.5 = 25bp


def test_realized_volatility_needs_samples_and_grows_with_moves() -> None:
    calm, wild = quoting.Volatility(50), quoting.Volatility(50)
    assert calm.realized_bp() is None
    for i in range(30):
        calm.add(D(60000) + (i % 2))
        wild.add(D(60000) + (i % 2) * 60)
    calm_bp, wild_bp = calm.realized_bp(), wild.realized_bp()
    assert calm_bp is not None and wild_bp is not None and wild_bp > 10 * calm_bp


def test_rounding_keeps_quotes_passive_and_on_the_grid() -> None:
    rules = quoting.MarketRules(5, None)  # one decimal at most, five significant digits
    assert rules.round_price(D("5998.37"), is_buy=True) == D("5998.3")
    assert rules.round_price(D("5998.31"), is_buy=False) == D("5998.4")
    assert rules.round_price(D("59988.37"), is_buy=True) == D("59988")  # integers: no more digits
    assert rules.round_price(D("59988.37"), is_buy=False) == D("59989")
    five_digits = quoting.MarketRules(2, None)  # 4 decimals allowed, but 5 significant digits
    assert five_digits.round_price(D("12.34567"), is_buy=True) == D("12.345")
    assert quoting.MarketRules(5, D("0.5")).round_price(D("5998.6"), is_buy=True) == D("5998.5")
    assert quoting.infer_tick([D("59999.0"), D("60001.0"), D("59990.0")]) == D(1)
    assert quoting.infer_tick([D("100.5"), D("101.0")]) == D("0.5")
    assert quoting.decimal_text(D("60450.0")) == "60450"
    assert quoting.decimal_text(D("0.0010")) == "0.001"


def test_levels_below_the_minimum_notional_are_dropped() -> None:
    assert ladder(size="0.00016") == {}  # 0.00016 x 60000 = 9.6 USD
    assert ("buy", 0) in ladder(size="0.00017")  # 10.2 USD


def test_position_limit_leaves_only_the_reducing_side() -> None:
    long = ladder(position="0.01")  # at the limit: buying more is not allowed
    assert {side for side, _ in long} == {"sell"}
    assert all(t.reduce_only for t in long.values())
    assert sum(t.size for t in long.values()) <= D("0.01")
    short = ladder(position="-0.01")
    assert {side for side, _ in short} == {"buy"} and all(t.reduce_only for t in short.values())
    over = ladder(position="0.02")  # already past the limit: still only sells
    assert {side for side, _ in over} == {"sell"}


def test_reduce_only_orders_never_exceed_the_position() -> None:
    quotes = ladder(position="0.0025", max_position="0.0025")
    sells = [quotes[("sell", i)].size for i in range(3)]
    assert sells == [D("0.001"), D("0.001"), D("0.0005")]  # 0.0025 in total, last one truncated
    assert all(t.reduce_only for s, t in quotes.items() if s[0] == "sell")


def test_room_left_truncates_the_bids_so_the_limit_holds_even_if_all_fill() -> None:
    quotes = ladder(position="0.0085", max_position="0.01")  # room to buy 0.0015
    bids = {s: t.size for s, t in quotes.items() if s[0] == "buy"}
    assert bids == {("buy", 0): D("0.001"), ("buy", 1): D("0.0005")}
    assert not any(t.reduce_only for t in quotes.values())
    assert sum(t.size for s, t in quotes.items() if s[0] == "sell") == D("0.003")


def test_plan_changes_only_the_difference() -> None:
    wanted = ladder()
    resting = {
        slot: quoting.Resting(i, t.price, t.size, t.reduce_only)
        for i, (slot, t) in enumerate(wanted.items())
    }
    mid = D(60000)
    assert quoting.plan(wanted, resting, mid, D("0.5")).empty
    # 0.2bp off is inside the threshold: leave it alone
    near = {**resting, ("buy", 0): quoting.Resting(1, D(59988) - D("0.1"), D("0.001"))}
    assert quoting.plan(wanted, near, mid, D("0.5")).empty
    far = {**resting, ("buy", 0): quoting.Resting(1, D(59980), D("0.001"))}
    assert quoting.plan(wanted, far, mid, D("0.5")).modify == (("buy", 0),)
    partly_filled = {**resting, ("sell", 1): quoting.Resting(2, D(60030), D("0.0004"))}
    assert quoting.plan(wanted, partly_filled, mid, D("0.5")).modify == (("sell", 1),)
    missing = {s: r for s, r in resting.items() if s != ("sell", 2)}
    assert quoting.plan(wanted, missing, mid, D("0.5")).place == (("sell", 2),)
    extra = {**resting, ("buy", 5): quoting.Resting(9, D(1), D(1))}
    assert quoting.plan(wanted, extra, mid, D("0.5")).cancel == (("buy", 5),)


# ------------------------------------------------------------------ the bot with a live executor


async def test_first_step_places_the_ladder_in_one_request(rig: Rig) -> None:
    await rig.step()
    assert rig.venue.actions() == ["order"]
    orders = rig.venue.exchange_requests[0]["action"]["orders"]
    assert len(orders) == 6
    assert {o["t"]["limit"]["tif"] for o in orders} == {"Alo"}
    assert all(o["c"].startswith("0x534d4d31") for o in orders)  # our tag: "SMM1"
    prices = {(o["b"], o["p"]) for o in orders}
    assert (True, "59988") in prices and (False, "60012") in prices


async def test_nothing_is_sent_when_the_quotes_are_already_right(rig: Rig) -> None:
    await rig.step()
    sent = len(rig.venue.exchange_requests)
    for _ in range(5):
        await rig.step()  # same reference price
    assert len(rig.venue.exchange_requests) == sent
    rig.tick("60000.1")  # a move far below the 0.5bp threshold: still nothing
    await rig.step()
    assert len(rig.venue.exchange_requests) == sent
    await rig.step(20)  # a sync in between reads the account back; it changes nothing
    assert len(rig.venue.exchange_requests) == sent
    assert "frontendOpenOrders" in rig.venue.info_types


async def test_a_price_move_is_one_batch_modify_that_keeps_the_cloids(rig: Rig) -> None:
    await rig.step()
    before = rig.venue.cloids()
    rig.tick("60030")
    await rig.step()
    assert rig.venue.actions() == ["order", "batchModify"]
    modifies = rig.venue.exchange_requests[1]["action"]["modifies"]
    assert len(modifies) == 6
    assert {m["order"]["c"] for m in modifies} == before
    assert rig.venue.cloids() == before  # same orders, new prices
    prices = {o["limitPx"] for o in rig.venue.orders.values()}
    assert "60043" in prices and "60017" in prices  # asks round up, bids down
    rig.tick("60030")
    await rig.step()
    assert rig.venue.actions() == ["order", "batchModify"]


async def test_stale_reference_cancels_everything_and_quotes_again_when_fresh(rig: Rig) -> None:
    await rig.step()
    first = rig.venue.cloids()
    await rig.step(5, fresh=False)  # no tick for more than max_age_ms
    assert rig.venue.actions() == ["order", "cancelByCloid"]
    assert rig.venue.orders == {} and any("stale" in line for line in rig.out)
    await rig.step(fresh=False)
    assert rig.venue.actions() == ["order", "cancelByCloid"]  # still nothing while stale
    await rig.step()
    assert rig.venue.actions() == ["order", "cancelByCloid", "order"]
    assert len(rig.venue.orders) == 6 and not (rig.venue.cloids() & first)  # fresh cloids


async def test_a_reference_far_from_the_exchange_is_not_quoted(rig: Rig) -> None:
    rig.tick("66000")  # 10% above the exchange mid; the limit is 5%
    await rig.step()
    assert rig.venue.exchange_requests == []
    assert any("away from the exchange mid" in line for line in rig.out)


async def test_a_low_request_quota_stops_quoting() -> None:
    venue = Venue()
    venue.requests_used = 9500  # 500 left, below the 1000 floor
    r = Rig(venue, settings(min_requests_remaining=1000))
    r.tick("60000")
    await r.bot.start()
    await r.step()
    assert venue.exchange_requests == [] and any("quota low" in line for line in r.out)
    await r.close()


async def test_a_position_at_the_limit_quotes_only_the_reducing_side() -> None:
    venue = Venue()
    venue.position = "0.01"
    r = Rig(venue, settings())
    r.tick("60000")
    await r.bot.start()
    await r.step()
    orders = venue.exchange_requests[0]["action"]["orders"]
    assert {o["b"] for o in orders} == {False}  # sells only
    assert all(o["r"] for o in orders)  # and reduce-only
    await r.close()


async def test_a_fill_that_moves_the_position_changes_the_quotes() -> None:
    venue = Venue()
    r = Rig(venue, settings())
    r.tick("60000")
    await r.bot.start()
    await r.step()
    assert len(venue.orders) == 6
    venue.position = "0.01"  # the bids filled, the position is at the limit
    for oid in [k for k, o in venue.orders.items() if o["side"] == "B"]:
        del venue.orders[oid]
    await r.step(20)  # next sync notices
    assert venue.actions()[-1] == "batchModify"
    assert {o["side"] for o in venue.orders.values()} == {"A"}
    assert all(o["reduceOnly"] for o in venue.orders.values())
    await r.close()


async def test_an_unknown_outcome_is_reconciled_never_resent() -> None:
    venue = Venue()
    venue.fail_next_exchange = True  # the request is lost: HTTP 500, nothing executed
    r = Rig(venue, settings())
    r.tick("60000")
    await r.bot.start()
    await r.step()
    assert venue.actions() == ["order"] and len(r.bot.pending) == 1
    nonce = r.bot.pending[0].outcome.nonce
    for _ in range(3):
        r.tick("60000")
        await r.step()
    # Held: the reads cannot prove what happened, so no new signature and no resend.
    assert venue.actions() == ["order"] and len(r.bot.pending) == 1
    assert venue.exchange_requests[0]["nonce"] == nonce
    await r.close()


async def test_an_unknown_outcome_that_did_execute_is_adopted() -> None:
    venue = Venue()
    venue.fail_next_exchange, venue.execute_on_failure = True, True  # ran, but the reply was lost
    r = Rig(venue, settings())
    r.tick("60000")
    await r.bot.start()
    await r.step()
    assert len(venue.orders) == 6 and len(r.bot.pending) == 1
    r.tick("60000")
    await r.step()  # reconciles by cloid, finds every order, releases the hold
    assert r.bot.pending == []
    r.tick("60000")
    await r.step()
    assert venue.actions() == ["order"]  # the orders are adopted: nothing is placed again
    assert len(venue.orders) == 6
    await r.close()


async def test_orders_left_by_an_earlier_run_are_canceled_at_start() -> None:
    venue = Venue()
    venue.orders[7] = {
        "coin": "BTC",
        "side": "B",
        "limitPx": "50000",
        "sz": "0.001",
        "oid": 7,
        "cloid": str(make_cloid(("buy", 0))),
    }
    venue.orders[8] = {**venue.orders[7], "oid": 8, "cloid": "0x" + "ab" * 16}  # not ours
    r = Rig(venue, settings())
    r.tick("60000")
    await r.bot.start()
    assert venue.actions() == ["cancelByCloid"]
    assert set(venue.orders) == {8}  # the order of someone else is left alone
    await r.close()


async def test_shutdown_cancels_our_orders_and_reads_back(rig: Rig) -> None:
    await rig.step()
    assert len(rig.venue.orders) == 6
    await rig.bot.shutdown()
    assert rig.venue.orders == {}
    assert any("all our orders are canceled" in line for line in rig.out)


# ------------------------------------------------------------------ shadow mode


async def test_shadow_prints_the_orders_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*_: object, **__: object) -> None:
        raise AssertionError("shadow mode must not sign or send")

    monkeypatch.setattr(Signer, "sign_action", forbidden)
    monkeypatch.setattr(ExchangeClient, "post", forbidden)
    monkeypatch.setattr(ExchangeClient, "submit", forbidden)
    venue = Venue()
    r = Rig(venue, settings(shadow=True), shadow=True, verbose=True)
    r.tick("60000")
    await r.bot.start()
    await r.step()
    placed = [line for line in r.out if "[shadow] would place" in line]
    assert len(placed) == 6 and "@ 59988" in "".join(placed)
    r.out.clear()
    await r.step()
    assert r.out == []  # the simulated quotes are in place: nothing more to say
    r.tick("60030")
    await r.step()
    assert len([line for line in r.out if "would modify" in line]) == 6
    await r.step(5, fresh=False)  # stale
    assert len([line for line in r.out if "would cancel" in line]) >= 6
    await r.bot.shutdown()
    assert venue.exchange_requests == []  # nothing was ever sent
    assert set(venue.info_types) <= {
        "metaAndAssetCtxs",
        "l2Book",
        "clearinghouseState",
        "frontendOpenOrders",
        "userRateLimit",
    }
    await r.close()


# ------------------------------------------------------------------ reference feed


def test_book_ticker_messages() -> None:
    assert parse_book_ticker('{"e":"bookTicker","b":"59999.5","a":"60000.5"}') == (
        D("59999.5"),
        D("60000.5"),
    )
    assert parse_book_ticker('{"u":1,"s":"BTCUSDT","b":"1.5","B":"3","a":"1.6","A":"2"}')
    for bad in ('{"b":"2","a":"1"}', '{"b":"0","a":"1"}', "[]", "nope", '{"result":null}'):
        assert parse_book_ticker(bad) is None
    assert (
        feed_url("binance_futures", "BTCUSDT") == "wss://fstream.binance.com/ws/btcusdt@bookTicker"
    )
    assert feed_url("binance_spot", "BTCUSDT").endswith("/ws/btcusdt@bookTicker")


def test_the_fallback_feed_is_used_only_while_the_primary_is_stale() -> None:
    now = [100.0]
    primary = BookTickerFeed("binance_futures", "x", clock=lambda: now[0])
    fallback = BookTickerFeed("binance_spot", "y", clock=lambda: now[0])
    ref = ReferencePrice(primary, fallback)
    assert ref.current(3) is None
    primary.on_message('{"b":"100","a":"102"}')
    fallback.on_message('{"b":"200","a":"202"}')
    assert ref.current(3) == (D(101), "binance_futures")
    now[0] += 2
    fallback.on_message('{"b":"200","a":"202"}')
    now[0] += 2  # the primary is 4s old, the fallback 2s
    assert ref.current(3) == (D(201), "binance_spot")
    now[0] += 2
    assert ref.current(3) is None


async def test_the_feed_reads_a_websocket_and_goes_stale_when_it_stops() -> None:
    async def push(ws: ServerConnection) -> None:
        await ws.send('{"e":"bookTicker","b":"100.0","a":"101.0"}')
        await ws.wait_closed()

    async with serve(push, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        feed = BookTickerFeed("binance_futures", f"ws://127.0.0.1:{port}")
        task = asyncio.create_task(feed.run())
        for _ in range(100):
            if feed.latest is not None:
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert feed.latest is not None and feed.latest.mid == D("100.5")
    assert feed.fresh(5) is not None and feed.fresh(-1) is None


# ------------------------------------------------------------------ configuration and keys


def test_the_shipped_example_config_is_valid_and_starts_in_shadow_mode() -> None:
    cfg = load_config(EXAMPLES / "simple_market_maker" / "config.example.toml")
    assert cfg.shadow is True
    assert cfg.levels_bp[:4] == (D(2), D(5), D(7), D(10))
    assert cfg.account is None and cfg.fallback_source is None


@pytest.mark.parametrize(
    ("section", "key", "value", "message"),
    [
        ("quoting", "levels_bp", [5, 2], "increasing"),
        ("quoting", "levels_bp", [], "non-empty"),
        ("quoting", "size_per_level", "0", "greater than zero"),
        ("risk", "max_position", "abc", "not a number"),
        ("reference", "source", "kraken", "one of"),
        ("quoting", "typo", 1, "unknown setting"),
        ("mode", "shadow", "yes", "true or false"),
        ("exchange", "account", "0x1234", "address"),
    ],
)
def test_bad_configuration_is_named(section: str, key: str, value: Any, message: str) -> None:
    raw = json.loads(json.dumps(RAW))
    raw[section][key] = value
    with pytest.raises(ConfigError, match=message):
        parse(raw)


def test_the_key_comes_from_the_environment_or_a_descriptor_never_the_config(
    tmp_path: Path,
) -> None:
    key = "0x" + "01" * 32
    assert keys.read_key(environ={}) is None
    assert keys.read_key(environ={keys.ENV_KEY: key}) == key
    path = tmp_path / "k"
    path.write_text(key + "\n")
    assert keys.read_key(environ={keys.ENV_KEY_FILE: str(path)}) == key
    r, w = os.pipe()
    os.write(w, (key + "\n").encode())
    os.close(w)
    assert keys.read_key(fd=r, environ={}) == key
    os.close(r)
    signer = keys.load_signer(environ={keys.ENV_KEY: key})
    assert signer is not None and signer.address_lower == Signer(key).address_lower
    with pytest.raises(keys.KeyConfigError) as err:
        keys.load_signer(environ={keys.ENV_KEY: "0xdeadbeef"})
    assert "deadbeef" not in str(err.value)
    assert "key" not in {f for f in Settings.__dataclass_fields__ if "key" in f.lower()}


# ------------------------------------------------------------------ the command line, end to end


@contextlib.asynccontextmanager
async def local_feed(mids: Callable[[], str]) -> AsyncIterator[int]:
    async def push(ws: ServerConnection) -> None:
        while True:
            mid = D(mids())
            await ws.send(
                json.dumps({"e": "bookTicker", "b": str(mid - D("0.5")), "a": str(mid + D("0.5"))})
            )
            await asyncio.sleep(0.02)

    async with serve(push, "127.0.0.1", 0) as server:
        yield server.sockets[0].getsockname()[1]


def write_config(tmp_path: Path, port: int, *, shadow: bool) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f"""
[market]
coin = "BTC"
[exchange]
base_url = "https://api.example.test"
account = "{MASTER}"
[reference]
symbol = "BTCUSDT"
url = "ws://127.0.0.1:{port}"
[quoting]
levels_bp = [2, 5, 10]
size_per_level = "0.001"
heartbeat_ms = 50
sync_interval_s = 15
[risk]
max_position = "0.01"
[mode]
shadow = {str(shadow).lower()}
"""
    )
    return path


async def wait_for(condition: Callable[[], bool], seconds: float = 8) -> None:
    for _ in range(int(seconds / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


async def test_cli_shadow_runs_without_a_key_and_sends_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (keys.ENV_KEY, keys.ENV_KEY_FILE):
        monkeypatch.delenv(name, raising=False)
    venue = Venue()
    stop = asyncio.Event()
    async with local_feed(lambda: "60000") as port:
        args = cli.parse_args(["--config", str(write_config(tmp_path, port, shadow=True))])
        task = asyncio.create_task(cli.main(args, http_client=venue.client(), stop=stop))
        seen = ""

        def printed() -> bool:
            nonlocal seen
            seen += capsys.readouterr().out
            return seen.count("would place") >= 6

        await wait_for(printed)
        stop.set()
        assert await asyncio.wait_for(task, 5) == 0
    seen += capsys.readouterr().out
    assert "SHADOW mode" in seen and "[shadow] would place  buy  L1 0.001 @ 59988 (-2.0bp)" in seen
    assert venue.exchange_requests == []
    assert "chainIdentity" not in venue.info_types  # nothing needed for signing was fetched


async def test_cli_live_stops_on_the_signal_by_canceling_its_orders(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(keys.ENV_KEY, "0x" + "01" * 32)
    venue = Venue()
    stop = asyncio.Event()
    async with local_feed(lambda: "60000") as port:
        args = cli.parse_args(["--config", str(write_config(tmp_path, port, shadow=False))])
        task = asyncio.create_task(cli.main(args, http_client=venue.client(), stop=stop))
        await wait_for(lambda: len(venue.orders) == 6)
        stop.set()  # what Ctrl-C does
        assert await asyncio.wait_for(task, 5) == 0
    out = capsys.readouterr().out
    assert venue.orders == {}
    assert venue.actions()[0] == "order" and venue.actions()[-1] == "cancelByCloid"
    assert "LIVE mode" in out and "all our orders are canceled" in out


async def test_cli_refuses_to_trade_without_a_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (keys.ENV_KEY, keys.ENV_KEY_FILE):
        monkeypatch.delenv(name, raising=False)
    args = cli.parse_args(["--config", str(write_config(tmp_path, 1, shadow=False))])
    assert await cli.main(args) == 2
    assert "trading needs a key" in capsys.readouterr().err
