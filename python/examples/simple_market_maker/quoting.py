"""Pure quoting math: volatility, ladder prices, position limits and the order diff.

Nothing here does I/O, so every rule can be tested without a network. Prices and
sizes are ``Decimal`` all the way; they become strings only when an order is built.
"""

from __future__ import annotations

import itertools
import math
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

BP = Decimal(10_000)

#: Notional below this is rejected by the exchange (exactly 10 USD passes, protocol guide s.6).
MIN_NOTIONAL = Decimal(10)

#: ``("buy" | "sell", level index starting at 0)``
Slot = tuple[str, int]


def decimal_text(value: Decimal) -> str:
    """Plain decimal text without exponent or trailing zeros (``60450.0`` -> ``60450``)."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


# ------------------------------------------------------------------ volatility


class Volatility:
    """Realized volatility: the standard deviation of log returns of sampled mid prices.

    The result is in basis points per sample, so it only means something relative to
    the baseline you configure for the same sampling interval.
    """

    def __init__(self, window: int, min_samples: int = 10) -> None:
        if window < 2:
            raise ValueError("window must be at least 2")
        self._mids: deque[float] = deque(maxlen=window)
        self._min_samples = min(min_samples, window)

    def add(self, mid: Decimal) -> None:
        self._mids.append(float(mid))

    def realized_bp(self) -> Decimal | None:
        """``None`` until enough samples have been seen."""
        if len(self._mids) < self._min_samples:
            return None
        mids = list(self._mids)
        returns = [math.log(b / a) for a, b in itertools.pairwise(mids) if a > 0 and b > 0]
        if len(returns) < 2:
            return None
        mean = sum(returns) / len(returns)
        var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
        return Decimal(str(math.sqrt(var) * 10_000))


def vol_multiplier(realized_bp: Decimal | None, baseline_bp: Decimal, cap: Decimal) -> Decimal:
    """``clamp(realized / baseline, 1, cap)``: never narrower, at most ``cap`` times wider."""
    if realized_bp is None or baseline_bp <= 0:
        return Decimal(1)
    return min(max(Decimal(1), realized_bp / baseline_bp), max(cap, Decimal(1)))


# ------------------------------------------------------------------ rounding


@dataclass(frozen=True)
class MarketRules:
    """What the exchange accepts for one market (protocol guide section 6)."""

    sz_decimals: int
    tick: Decimal | None = None  # None: only the precision rules apply

    def price_step(self, price: Decimal) -> Decimal:
        """The price grid at ``price``.

        At most ``6 - szDecimals`` decimals and five significant digits (integer prices
        are exempt from the digit limit); on top of that, a multiple of ``tick`` if known.
        """
        decimals = min(6 - self.sz_decimals, max(0, 4 - price.adjusted()))
        step = Decimal(1).scaleb(-decimals)
        if self.tick is not None and self.tick >= step and self.tick % step == 0:
            return self.tick
        return step

    def round_price(self, price: Decimal, is_buy: bool) -> Decimal:
        """Round away from the mid: bids down, asks up, so a quote never gets tighter than asked."""
        step = self.price_step(price)
        mode = ROUND_FLOOR if is_buy else ROUND_CEILING
        return (price / step).to_integral_value(rounding=mode) * step

    def round_size(self, size: Decimal) -> Decimal:
        """Round down to ``szDecimals``."""
        step = Decimal(1).scaleb(-self.sz_decimals)
        return (size / step).to_integral_value(rounding=ROUND_FLOOR) * step


def infer_tick(prices: Iterable[Decimal]) -> Decimal | None:
    """The largest grid every given price sits on (their greatest common step).

    Used to guess the tick size from the exchange's own book. Because every resting price
    is a multiple of the true tick, the result is the tick or a multiple of it: quoting
    on it is always accepted, at worst on a coarser grid. ``None`` if there is nothing to
    look at.
    """
    values = [p for p in prices if p > 0]
    if not values:
        return None
    exponent = min(v.normalize().as_tuple().exponent for v in values)
    assert isinstance(exponent, int)  # finite decimals only
    scale = Decimal(1).scaleb(exponent)
    divisor = 0
    for v in values:
        divisor = math.gcd(divisor, int(v / scale))
    return scale * divisor if divisor else None


# ------------------------------------------------------------------ ladder


@dataclass(frozen=True)
class Target:
    """One order the bot wants to have resting."""

    price: Decimal
    size: Decimal
    reduce_only: bool = False


@dataclass(frozen=True)
class LadderParams:
    levels_bp: Sequence[Decimal]
    size_per_level: Decimal
    max_position: Decimal
    rules: MarketRules


def side_capacities(position: Decimal, max_position: Decimal) -> tuple[Decimal, Decimal]:
    """How much more can be bought and sold before ``|position|`` would exceed the limit.

    Both numbers count the size of resting orders: the bids of a ladder never add up to
    more than the buy capacity, so even if every one of them fills, the position stays within
    the limit. A side at or below zero is at its limit.
    """
    return max_position - position, max_position + position


def build_ladder(
    mid: Decimal, position: Decimal, multiplier: Decimal, params: LadderParams
) -> dict[Slot, Target]:
    """The orders to rest for this reference mid, position and volatility multiplier.

    Level ``i`` sits ``levels_bp[i] * multiplier`` basis points below (bids) and above (asks)
    the mid, with the same size on every level. A side that has no capacity left is
    dropped, and the other side then only reduces: its orders are reduce-only and never add
    up to more than the open position.
    """
    rules = params.rules
    size = rules.round_size(params.size_per_level)
    buy_room, sell_room = side_capacities(position, params.max_position)
    reduce_only_side: str | None = None
    if buy_room <= 0 and position > 0:
        reduce_only_side = "sell"
    elif sell_room <= 0 and position < 0:
        reduce_only_side = "buy"

    quotes: dict[Slot, Target] = {}
    for side, room in (("buy", buy_room), ("sell", sell_room)):
        if room <= 0:
            continue
        is_buy = side == "buy"
        if reduce_only_side == side:
            room = min(room, abs(position))
        remaining = room
        for index, offset in enumerate(params.levels_bp):
            shift = offset * multiplier / BP
            raw = mid * (1 - shift if is_buy else 1 + shift)
            price = rules.round_price(raw, is_buy)
            level_size = rules.round_size(min(size, remaining))
            if price <= 0 or level_size <= 0:
                continue
            if price * level_size < MIN_NOTIONAL:
                continue
            remaining -= level_size
            quotes[(side, index)] = Target(price, level_size, reduce_only_side == side)
    return quotes


# ------------------------------------------------------------------ diff


@dataclass(frozen=True)
class Resting:
    """An order of ours that is resting on the exchange."""

    oid: int
    price: Decimal
    size: Decimal  # remaining size
    reduce_only: bool = False


@dataclass(frozen=True)
class Plan:
    """What it takes to turn the resting orders into the wanted ones."""

    place: tuple[Slot, ...] = ()
    modify: tuple[Slot, ...] = ()
    cancel: tuple[Slot, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.place or self.modify or self.cancel)


def plan(
    wanted: Mapping[Slot, Target],
    resting: Mapping[Slot, Resting],
    mid: Decimal,
    threshold_bp: Decimal,
) -> Plan:
    """Change only the difference.

    An order stays as it is when its price is within ``threshold_bp`` of the wanted price
    and its size and reduce-only flag match: no request is sent for it. Anything else
    is modified in place (one ``batchModify`` leg), missing ones are placed, and ones that
    are no longer wanted are canceled.
    """
    place: list[Slot] = []
    modify: list[Slot] = []
    for slot, target in sorted(wanted.items()):
        current = resting.get(slot)
        if current is None:
            place.append(slot)
            continue
        moved = current.price != target.price and (
            abs(target.price - current.price) / mid * BP >= threshold_bp
        )
        if moved or current.size != target.size or current.reduce_only != target.reduce_only:
            modify.append(slot)
    cancel = sorted(slot for slot in resting if slot not in wanted)
    return Plan(tuple(place), tuple(modify), tuple(cancel))
