"""The market maker: keep a ladder of post-only orders around a reference price.

One loop, one execution owner (the SDK says to run exactly one per signer). Every
heartbeat it

1. reads the account back now and then (orders, position, quota, exchange mid),
2. stands down (cancels everything) if the reference is stale, the position is unknown,
   the reference disagrees with the exchange or the request quota is low,
3. builds the wanted ladder (``quoting.build_ladder``) and changes only the difference:
   ``batchModify`` for moved orders, ``order`` for missing ones, ``cancelByCloid`` for
   the rest. If nothing differs it sends nothing.

A request whose outcome is unknown is kept pending and reconciled by reading the orders;
it is never re-signed. New orders always get fresh cloids, so a pending request never
collides with a later one.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

import httpx

from riverbit_mm import (
    ActionRejected,
    Asset,
    BatchModify,
    CancelByCloid,
    CancelByCloidItem,
    Cloid,
    ExchangeClient,
    InfoClient,
    ModifyItem,
    Order,
    Place,
    RiverBitError,
    UnknownOutcome,
    reconcile_unknown,
)
from simple_market_maker.config import Settings
from simple_market_maker.quoting import (
    BP,
    LadderParams,
    MarketRules,
    Resting,
    Slot,
    Target,
    Volatility,
    build_ladder,
    decimal_text,
    infer_tick,
    plan,
    vol_multiplier,
)
from simple_market_maker.reference import ReferencePrice

#: Every cloid this bot makes starts with these four bytes: the bot recognizes (and only ever
#: cancels) its own orders. Byte 4 is the side (0 buy, 1 sell), byte 5 the level.
CLOID_TAG = b"SMM1"
ERROR_BACKOFF_S = 3.0
QUOTA_BACKOFF_S = 10.0  # one request per 10 seconds is still accepted over the cap
CANCEL_CHUNK = 40
STATUS_EVERY_S = 60.0

Log = Callable[[str], None]
Clock = Callable[[], float]


def make_cloid(slot: Slot) -> Cloid:
    side, level = slot
    return Cloid(
        CLOID_TAG + bytes([0 if side == "buy" else 1, min(level, 255)]) + secrets.token_bytes(10)
    )


def is_ours(cloid: object) -> bool:
    return isinstance(cloid, str) and cloid.startswith("0x" + CLOID_TAG.hex())


# ------------------------------------------------------------------ executors


@dataclass(frozen=True)
class LegResult:
    ok: bool
    oid: int | None = None
    error: str | None = None
    quota_exhausted: bool = False


class Executor(Protocol):
    """The only way the bot writes. ``ShadowExecutor`` never touches the network."""

    shadow: bool

    async def place(self, orders: Sequence[Order]) -> list[LegResult]: ...
    async def modify(self, items: Sequence[ModifyItem]) -> list[LegResult]: ...
    async def cancel(self, items: Sequence[CancelByCloidItem]) -> list[LegResult]: ...


class ShadowExecutor:
    """Accepts everything and sends nothing: no signing, no request."""

    shadow = True

    def __init__(self) -> None:
        self._oids = iter(range(1, 1 << 62))

    async def place(self, orders: Sequence[Order]) -> list[LegResult]:
        return [LegResult(True, next(self._oids)) for _ in orders]

    async def modify(self, items: Sequence[ModifyItem]) -> list[LegResult]:
        return [LegResult(True, next(self._oids)) for _ in items]

    async def cancel(self, items: Sequence[CancelByCloidItem]) -> list[LegResult]:
        return [LegResult(True) for _ in items]


class LiveExecutor:
    """Signs and sends with the SDK's ``ExchangeClient``."""

    shadow = False

    def __init__(self, exchange: ExchangeClient) -> None:
        self._exchange = exchange

    @staticmethod
    def _legs(receipt: Any, count: int) -> list[LegResult]:
        if not receipt.complete:
            # e.g. the single PrecisionExceeded status: no leg has an order. Say so; the bot
            # reads the orders back before it decides anything else.
            error = receipt.legs[0].error if receipt.legs else "incomplete receipt"
            return [LegResult(False, error=error) for _ in range(count)]
        return [LegResult(leg.ok, leg.oid, leg.error, leg.quota_exhausted) for leg in receipt.legs]

    async def place(self, orders: Sequence[Order]) -> list[LegResult]:
        return self._legs(await self._exchange.post(Place(list(orders))), len(orders))

    async def modify(self, items: Sequence[ModifyItem]) -> list[LegResult]:
        return self._legs(await self._exchange.post(BatchModify(list(items))), len(items))

    async def cancel(self, items: Sequence[CancelByCloidItem]) -> list[LegResult]:
        return self._legs(await self._exchange.post(CancelByCloid(list(items))), len(items))


# ------------------------------------------------------------------ state


@dataclass
class LiveOrder:
    cloid: Cloid
    oid: int
    price: Decimal
    size: Decimal
    reduce_only: bool
    touched: float  # clock time of the last request that changed it

    def resting(self) -> Resting:
        return Resting(self.oid, self.price, self.size, self.reduce_only)


@dataclass
class Pending:
    """A request whose outcome is unknown. Never re-signed; reconciled by reading orders."""

    outcome: UnknownOutcome
    kind: str  # "place" | "modify" | "cancel"
    #: For a placement: cloid -> (slot, reduce-only), so orders that did get placed are adopted
    #: into their slots instead of being canceled as leftovers.
    placed: dict[str, tuple[Slot, bool]] = field(default_factory=dict)


@dataclass
class Stats:
    placed: int = 0
    modified: int = 0
    canceled: int = 0
    requests: int = 0
    rejected_legs: int = 0
    unknown: int = 0
    sync_failures: int = 0


class StartupError(RuntimeError):
    """The bot cannot start (unknown or paused market, no tradable price grid)."""


class Bot:
    def __init__(
        self,
        cfg: Settings,
        *,
        info: InfoClient,
        executor: Executor,
        reference: ReferencePrice,
        account: str | None,
        log: Log = print,
        clock: Clock = time.monotonic,
        rng: Callable[[Slot], Cloid] = make_cloid,
        verbose: bool = False,
    ) -> None:
        self.cfg = cfg
        self.info = info
        self.executor = executor
        self.reference = reference
        self.account = account
        self.log = log
        self.clock = clock
        self._make_cloid = rng
        self.verbose = verbose
        self.shadow = executor.shadow
        self.asset: Asset | None = None
        self.rules: MarketRules | None = None
        self.live: dict[Slot, LiveOrder] = {}
        self.orphans: list[str] = []
        self.pending: list[Pending] = []
        self.position: Decimal | None = None
        self.position_at: float | None = None
        self.exchange_mid: Decimal | None = None
        self.quota_remaining: int | None = None
        self.stats = Stats()
        self.volatility = Volatility(cfg.vol_window)
        self._last_vol_sample = float("-inf")
        self._last_sync = float("-inf")
        self._dirty = False
        self._backoff_until = float("-inf")
        self._reason: str | None = None
        self._last_status = float("-inf")
        self._reported_orphans: set[str] = set()

    # -------------------------------------------------------------- output

    @property
    def _tag(self) -> str:
        return "[shadow] would " if self.shadow else "[live] "

    def _say(self, message: str) -> None:
        self.log(message)

    # -------------------------------------------------------------- startup

    async def start(self) -> None:
        cfg = self.cfg
        assets = await self.info.assets()
        asset = assets.get(cfg.coin)
        if asset is None:
            raise StartupError(f"{cfg.coin} is not a market on {cfg.base_url}")
        status = asset.raw.get("status")
        if status not in (None, "active"):
            raise StartupError(f"{cfg.coin} is not trading (status: {status})")
        self.asset = asset
        book = await self.info.l2_book(cfg.coin)
        prices = [Decimal(level["px"]) for side in book.get("levels", []) for level in side]
        tick = cfg.price_tick or infer_tick(prices)
        self.rules = MarketRules(asset.sz_decimals, tick)
        size = self.rules.round_size(cfg.size_per_level)
        if size <= 0:
            raise StartupError(
                f"size_per_level {cfg.size_per_level} rounds to zero "
                f"at {asset.sz_decimals} decimals"
            )
        self._say(
            f"market {cfg.coin}: asset index {asset.index}, size decimals {asset.sz_decimals}, "
            f"price tick {tick if tick is not None else 'precision rules only'}, "
            f"order size {decimal_text(size)}"
        )
        if self.account is None:
            self._say("no account address: the position is assumed flat and orders are not read")
            self.position, self.position_at = Decimal(0), None
        await self.sync()
        if self.position is None:
            raise StartupError("cannot read the account position; check base_url and the account")
        await self._cancel_orphans()

    # -------------------------------------------------------------- reading the account

    async def sync(self, *, grace: float | None = None) -> None:
        """Read orders, position, quota and the exchange mid. Failures are counted, not fatal:
        a position that stays unknown makes the bot stand down."""
        self._last_sync = self.clock()
        self._dirty = False
        assert self.asset is not None
        try:
            book = await self.info.l2_book(self.cfg.coin)
            self.exchange_mid = _book_mid(book)
            if self.account is None:
                return
            state = await self.info.clearinghouse_state(self.account)
            self.position = _position(state, self.cfg.coin)
            self.position_at = self.clock()
            orders = await self.info.frontend_open_orders(self.account)
            self._adopt(orders, ERROR_BACKOFF_S + 2 if grace is None else grace)
            await self._read_quota()
        except (
            RiverBitError,
            httpx.HTTPError,
            KeyError,
            ValueError,
            TypeError,
            InvalidOperation,
        ) as exc:
            self.stats.sync_failures += 1
            self._say(f"warning: could not read the account ({type(exc).__name__}: {exc})")

    async def _read_quota(self) -> None:
        assert self.account is not None
        try:
            self.quota_remaining = (await self.info.user_rate_limit(self.account)).remaining
        except RiverBitError:
            self.quota_remaining = None  # a node that cannot answer: no quota guard

    def _adopt(self, orders: Any, grace: float) -> None:
        """Rebuild ``live`` from the exchange; our orders that are not in ``live`` are orphans."""
        mine = {
            o["cloid"]: o
            for o in orders
            if o.get("coin") == self.cfg.coin and is_ours(o.get("cloid"))
        }
        if self.shadow:
            # Shadow orders do not exist on the exchange: only report real leftovers.
            self.orphans = [str(c) for c in mine]
            return
        now = self.clock()
        kept: dict[Slot, LiveOrder] = {}
        for slot, live in self.live.items():
            found = mine.pop(str(live.cloid), None)
            if found is not None:
                live.oid = int(found["oid"])
                live.price = Decimal(found["limitPx"])
                live.size = Decimal(found["sz"])
                kept[slot] = live
            elif now - live.touched < grace:
                kept[slot] = live  # just sent: the read may not show it yet
            # else it filled or was canceled: forget it
        # Orders of a placement whose reply was lost: adopt them into the slot they were for.
        known = {c: entry for p in self.pending for c, entry in p.placed.items()}
        for cloid in [c for c in mine if c in known]:
            slot, reduce_only = known[cloid]
            if slot not in kept:
                o = mine.pop(cloid)
                kept[slot] = LiveOrder(
                    Cloid.from_hex(cloid),
                    int(o["oid"]),
                    Decimal(o["limitPx"]),
                    Decimal(o["sz"]),
                    reduce_only,
                    now,
                )
        self.live = kept
        self.orphans = list(mine)

    async def _cancel_orphans(self) -> None:
        if self.shadow:
            fresh = [c for c in self.orphans if c not in self._reported_orphans]
            self._reported_orphans.update(fresh)
            if fresh:
                self._say(f"{self._tag}cancel {len(fresh)} leftover order(s) of an earlier run")
            return
        if not self.orphans:
            return
        self._say(f"cancel {len(self.orphans)} leftover order(s) of an earlier run")
        await self._cancel_cloids([Cloid.from_hex(str(c)) for c in self.orphans])
        self.orphans = []

    # -------------------------------------------------------------- the loop

    async def step(self) -> None:
        """One heartbeat."""
        now = self.clock()
        if self._dirty or now - self._last_sync >= self.cfg.sync_interval_s:
            await self.sync()
            await self._cancel_orphans()
        await self._settle_pending()

        mid, reason = self._inputs(now)
        self._announce(reason)
        if mid is None:
            await self._stand_down()
            return
        if now - self._last_vol_sample >= self.cfg.vol_sample_interval_ms / 1000:
            self.volatility.add(mid)
            self._last_vol_sample = now
        if self.pending or now < self._backoff_until:
            return  # writes are on hold; cancels above are not
        assert self.rules is not None and self.asset is not None and self.position is not None
        mult = vol_multiplier(
            self.volatility.realized_bp(), self.cfg.baseline_bp, self.cfg.max_multiplier
        )
        wanted = build_ladder(
            mid,
            self.position,
            mult,
            LadderParams(
                self.cfg.levels_bp, self.cfg.size_per_level, self.cfg.max_position, self.rules
            ),
        )
        changes = plan(
            wanted,
            {slot: order.resting() for slot, order in self.live.items()},
            mid,
            self.cfg.requote_threshold_bp,
        )
        if now - self._last_status >= STATUS_EVERY_S:
            self._last_status = now
            self._say(
                f"status: mid {decimal_text(mid.quantize(Decimal('0.0001')))} "
                f"vol x{mult:.2f} position {decimal_text(self.position)} "
                f"orders {len(self.live)} quota {self.quota_remaining}"
            )
        if changes.empty:
            return
        if changes.cancel and not await self._cancel_slots(changes.cancel):
            return
        if changes.modify and not await self._modify(changes.modify, wanted, mid):
            return
        if changes.place:
            await self._place(changes.place, wanted, mid)

    def _inputs(self, now: float) -> tuple[Decimal | None, str | None]:
        """The reference mid, or why the bot must not quote right now."""
        ref = self.reference.current(self.cfg.max_ref_age_ms / 1000)
        if ref is None:
            return None, "reference price is stale or missing"
        mid, _source = ref
        if self.position is None:
            return None, "position unknown"
        if self.position_at is not None and now - self.position_at > 3 * self.cfg.sync_interval_s:
            return None, "position is out of date (account reads keep failing)"
        if self.exchange_mid is not None:
            deviation = abs(mid - self.exchange_mid) / self.exchange_mid * 100
            if deviation > self.cfg.max_deviation_pct:
                return None, (
                    f"reference {decimal_text(mid.quantize(Decimal('0.01')))} is {deviation:.1f}% "
                    f"away from the exchange mid {decimal_text(self.exchange_mid)}"
                )
        if (
            self.quota_remaining is not None
            and self.quota_remaining < self.cfg.min_requests_remaining
        ):
            return None, f"request quota low ({self.quota_remaining} left)"
        return mid, None

    def _announce(self, reason: str | None) -> None:
        if reason != self._reason:
            if reason is not None:
                self._say(f"not quoting: {reason}")
            elif self._reason is not None:
                self._say("quoting again")
            self._reason = reason

    async def _stand_down(self) -> None:
        if self.live and self.clock() >= self._backoff_until:
            await self._cancel_slots(sorted(self.live))

    # -------------------------------------------------------------- writes

    def _order(self, slot: Slot, target: Target, cloid: Cloid) -> Order:
        assert self.asset is not None
        return Order(
            self.asset.index,
            slot[0] == "buy",
            decimal_text(target.price),
            decimal_text(target.size),
            reduce_only=target.reduce_only,
            tif="Alo",
            cloid=cloid,
        )

    def _line(
        self, verb: str, slot: Slot, target: Target, mid: Decimal, old: LiveOrder | None = None
    ) -> None:
        bp = (target.price - mid) / mid * BP
        move = f" (was {decimal_text(old.price)})" if old is not None else ""
        ro = " reduce-only" if target.reduce_only else ""
        self._say(
            f"{self._tag}{verb:<6} {slot[0]:<4} L{slot[1] + 1} {decimal_text(target.size)} "
            f"@ {decimal_text(target.price)} ({bp:+.1f}bp){ro}{move}"
        )

    async def _submit(
        self,
        kind: str,
        call: Awaitable[list[LegResult]],
        placed: dict[str, tuple[Slot, bool]] | None = None,
    ) -> list[LegResult] | None:
        """Send one request. ``None`` means "do not go on this heartbeat"."""
        self.stats.requests += 1
        try:
            return await call
        except UnknownOutcome as exc:
            # May have executed. Never re-sign it: keep it pending and reconcile.
            self.stats.unknown += 1
            self.pending.append(Pending(exc, kind, placed or {}))
            self._backoff_until = self.clock() + ERROR_BACKOFF_S
            self._dirty = True
            self._say(
                f"{kind} outcome unknown (nonce {exc.nonce}): holding new orders and reading "
                "the account; the request is never re-signed"
            )
        except ActionRejected as exc:
            self._backoff_until = self.clock() + (
                QUOTA_BACKOFF_S if exc.quota_exhausted else ERROR_BACKOFF_S
            )
            self._dirty = True
            self._say(f"{kind} rejected (code {exc.code}): {exc}")
        return None

    def _check_legs(self, kind: str, results: list[LegResult]) -> None:
        for result in results:
            if not result.ok:
                self.stats.rejected_legs += 1
                self._dirty = True
                backoff = QUOTA_BACKOFF_S if result.quota_exhausted else ERROR_BACKOFF_S
                self._backoff_until = max(self._backoff_until, self.clock() + backoff)
                self._say(f"{kind} leg rejected: {result.error}")

    async def _place(self, slots: Sequence[Slot], wanted: dict[Slot, Target], mid: Decimal) -> bool:
        cloids = {slot: self._make_cloid(slot) for slot in slots}
        orders = [self._order(slot, wanted[slot], cloids[slot]) for slot in slots]
        for slot in slots:
            self._line("place", slot, wanted[slot], mid)
        placed = {str(cloids[s]): (s, wanted[s].reduce_only) for s in slots}
        results = await self._submit("place", self.executor.place(orders), placed)
        if results is None:
            return False
        for slot, result in zip(slots, results, strict=True):
            if result.ok and result.oid:
                t = wanted[slot]
                self.live[slot] = LiveOrder(
                    cloids[slot], result.oid, t.price, t.size, t.reduce_only, self.clock()
                )
                self.stats.placed += 1
        self._check_legs("place", results)
        return True

    async def _modify(
        self, slots: Sequence[Slot], wanted: dict[Slot, Target], mid: Decimal
    ) -> bool:
        items = [
            # The replacement keeps the cloid, so one cloid always names one slot.
            ModifyItem(self.live[slot].oid, self._order(slot, wanted[slot], self.live[slot].cloid))
            for slot in slots
        ]
        shown = slots if self.verbose else slots[:1]  # a requote moves every level: say it once
        for slot in shown:
            self._line("modify", slot, wanted[slot], mid, self.live[slot])
        if len(shown) < len(slots):
            self._say(
                f"{self._tag}modify {len(slots) - len(shown)} more order(s) (--verbose lists them)"
            )
        results = await self._submit("modify", self.executor.modify(items))
        if results is None:
            return False
        for slot, result in zip(slots, results, strict=True):
            if result.ok and result.oid:
                t, live = wanted[slot], self.live[slot]
                live.oid, live.price, live.size = result.oid, t.price, t.size
                live.reduce_only, live.touched = t.reduce_only, self.clock()
                self.stats.modified += 1
        self._check_legs("modify", results)
        return True

    async def _cancel_slots(self, slots: Sequence[Slot]) -> bool:
        assert self.asset is not None
        for slot in slots:
            order = self.live[slot]
            self._say(
                f"{self._tag}cancel {slot[0]:<4} L{slot[1] + 1} @ {decimal_text(order.price)}"
            )
        ok = await self._cancel_cloids([self.live[s].cloid for s in slots])
        done = {str(c) for c in ok}
        for slot in slots:
            if str(self.live[slot].cloid) in done:
                del self.live[slot]
        return len(done) == len(slots)

    async def _cancel_cloids(self, cloids: Sequence[Cloid]) -> list[Cloid]:
        """Cancel by cloid, in chunks. Returns the cloids whose cancel leg succeeded."""
        assert self.asset is not None
        canceled: list[Cloid] = []
        for i in range(0, len(cloids), CANCEL_CHUNK):
            chunk = list(cloids[i : i + CANCEL_CHUNK])
            items = [CancelByCloidItem(self.asset.index, c) for c in chunk]
            results = await self._submit("cancel", self.executor.cancel(items))
            if results is None:
                break
            for cloid, result in zip(chunk, results, strict=True):
                if result.ok:
                    canceled.append(cloid)
                    self.stats.canceled += 1
            self._check_legs("cancel", results)
        return canceled

    # -------------------------------------------------------------- unknown outcomes

    async def _settle_pending(self) -> None:
        """Read what the unknown requests did. Order state is evidence; time is not."""
        if not self.pending or self.account is None:
            return
        for item in list(self.pending):
            try:
                result = await reconcile_unknown(self.info, self.account, item.outcome)
            except (RiverBitError, httpx.HTTPError) as exc:
                self._say(f"cannot reconcile nonce {item.outcome.nonce} yet: {exc}")
                continue
            # A cancel is never final by order state alone; the bot only needs its targets
            # to be settled, because it never reuses a cloid.
            if result.resolved or (item.kind == "cancel" and result.targets_settled):
                self._say(f"{item.kind} nonce {item.outcome.nonce} reconciled")
                self.pending.remove(item)
                self._dirty = True
            else:
                self._say(
                    f"{item.kind} nonce {item.outcome.nonce} still unresolved: "
                    f"{'; '.join(result.unresolved)}"
                )

    # -------------------------------------------------------------- shutting down

    async def shutdown(self) -> None:
        """Cancel every order this bot may have resting, then read back and report."""
        self._say("stopping: canceling our orders")
        if self.shadow:
            self._say("[shadow] nothing was sent, nothing to cancel")
            return
        if self.account is not None:
            await self.sync(grace=0)
        cloids = [o.cloid for o in self.live.values()]
        cloids += [Cloid.from_hex(str(c)) for c in self.orphans]
        if cloids:
            await self._cancel_cloids(cloids)
        if self.account is not None:
            await self.sync(grace=0)  # verify against the exchange alone
        left = len(self.live) + len(self.orphans)
        if left or self.pending:
            self._say(
                f"WARNING: {left} order(s) may still be live and {len(self.pending)} request(s) "
                "are unresolved. Check the account and cancel them by hand."
            )
        else:
            self._say("all our orders are canceled")
        s = self.stats
        self._say(
            f"done: {s.requests} requests, {s.placed} placed, {s.modified} modified, "
            f"{s.canceled} canceled, {s.rejected_legs} rejected legs, {s.unknown} unknown"
        )


# ------------------------------------------------------------------ parsing of /info answers


def _book_mid(book: Any) -> Decimal | None:
    bids, asks = book["levels"]
    if not bids or not asks:
        return None
    return (Decimal(bids[0]["px"]) + Decimal(asks[0]["px"])) / 2


def _position(state: Any, coin: str) -> Decimal:
    """Signed position size of ``coin`` from a ``clearinghouseState`` answer (0 if flat)."""
    for entry in state.get("assetPositions", []):
        position = entry["position"]
        if position["coin"] == coin:
            return Decimal(position["szi"])
    return Decimal(0)
