"""Configuration: a TOML file, validated into immutable settings.

Secrets never live here: the private key comes from the environment or a file
descriptor (see ``keys.py``).
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on Python 3.10 only
    import tomli as tomllib

SOURCES = ("binance_futures", "binance_spot")
_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


class ConfigError(ValueError):
    """The configuration file is not usable; the message names the setting."""


@dataclass(frozen=True)
class Settings:
    coin: str
    base_url: str
    account: str | None
    vault: str | None
    source: str
    symbol: str
    source_url: str | None
    fallback_source: str | None
    fallback_symbol: str | None
    max_ref_age_ms: int
    levels_bp: tuple[Decimal, ...]
    size_per_level: Decimal
    heartbeat_ms: int
    requote_threshold_bp: Decimal
    sync_interval_s: int
    baseline_bp: Decimal
    max_multiplier: Decimal
    vol_window: int
    vol_sample_interval_ms: int
    max_position: Decimal
    max_deviation_pct: Decimal
    min_requests_remaining: int
    price_tick: Decimal | None
    shadow: bool


def _decimal(name: str, value: Any, *, positive: bool = True) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ConfigError(f"{name}: expected a number or a decimal string")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ConfigError(f"{name}: not a number: {value!r}") from exc
    if not number.is_finite() or number < 0 or (positive and number == 0):
        raise ConfigError(f"{name}: must be {'greater than' if positive else 'at least'} zero")
    return number


def _int(name: str, value: Any, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{name}: expected an integer >= {minimum}")
    return value


def _text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name}: expected a non-empty string")
    return value.strip()


def _address(name: str, value: Any) -> str | None:
    if value is None or value == "":
        return None
    text = _text(name, value)
    if not _ADDRESS.match(text):
        raise ConfigError(f"{name}: expected a 0x-prefixed 20-byte address")
    return text.lower()


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table")
    return value


def parse(raw: dict[str, Any]) -> Settings:
    """Validate a decoded TOML document. Unknown keys are errors, so typos do not pass."""
    known = {
        "market": {"coin"},
        "exchange": {"base_url", "account", "vault"},
        "reference": {
            "source",
            "symbol",
            "url",
            "fallback_source",
            "fallback_symbol",
            "max_age_ms",
        },
        "quoting": {
            "levels_bp",
            "size_per_level",
            "heartbeat_ms",
            "requote_threshold_bp",
            "sync_interval_s",
        },
        "volatility": {"baseline_bp", "max_multiplier", "window", "sample_interval_ms"},
        "risk": {
            "max_position",
            "max_exchange_deviation_pct",
            "min_requests_remaining",
            "price_tick",
        },
        "mode": {"shadow"},
    }
    for section in raw:
        if section not in known:
            raise ConfigError(f"unknown section [{section}]")
        extra = set(_section(raw, section)) - known[section]
        if extra:
            raise ConfigError(f"[{section}]: unknown setting(s) {sorted(extra)}")

    market, exchange = _section(raw, "market"), _section(raw, "exchange")
    ref, quoting = _section(raw, "reference"), _section(raw, "quoting")
    vol, risk, mode = _section(raw, "volatility"), _section(raw, "risk"), _section(raw, "mode")

    source = _text("reference.source", ref.get("source", "binance_futures"))
    fallback = ref.get("fallback_source")
    for name, value in (("reference.source", source), ("reference.fallback_source", fallback)):
        if value is not None and value not in SOURCES:
            raise ConfigError(f"{name}: must be one of {SOURCES}")
    symbol = _text("reference.symbol", ref.get("symbol"))
    levels = quoting.get("levels_bp")
    if not isinstance(levels, list) or not levels:
        raise ConfigError("quoting.levels_bp: expected a non-empty list of numbers")
    levels_bp = tuple(_decimal("quoting.levels_bp", v) for v in levels)
    if list(levels_bp) != sorted(levels_bp):
        raise ConfigError("quoting.levels_bp: must be in increasing order")
    shadow = mode.get("shadow", True)
    if not isinstance(shadow, bool):
        raise ConfigError("mode.shadow: expected true or false")
    tick = risk.get("price_tick")
    base_url = _text("exchange.base_url", exchange.get("base_url"))
    if not base_url.startswith(("https://", "http://")):
        raise ConfigError("exchange.base_url: expected an http(s) URL")
    return Settings(
        coin=_text("market.coin", market.get("coin")),
        base_url=base_url.rstrip("/"),
        account=_address("exchange.account", exchange.get("account")),
        vault=_address("exchange.vault", exchange.get("vault")),
        source=source,
        symbol=symbol,
        source_url=ref.get("url"),
        fallback_source=fallback,
        fallback_symbol=_text("reference.fallback_symbol", ref.get("fallback_symbol", symbol))
        if fallback
        else None,
        max_ref_age_ms=_int("reference.max_age_ms", ref.get("max_age_ms", 3000)),
        levels_bp=levels_bp,
        size_per_level=_decimal("quoting.size_per_level", quoting.get("size_per_level")),
        heartbeat_ms=_int("quoting.heartbeat_ms", quoting.get("heartbeat_ms", 1000)),
        requote_threshold_bp=_decimal(
            "quoting.requote_threshold_bp", quoting.get("requote_threshold_bp", 0), positive=False
        ),
        sync_interval_s=_int("quoting.sync_interval_s", quoting.get("sync_interval_s", 15)),
        baseline_bp=_decimal("volatility.baseline_bp", vol.get("baseline_bp", 1)),
        max_multiplier=_decimal("volatility.max_multiplier", vol.get("max_multiplier", 3)),
        vol_window=_int("volatility.window", vol.get("window", 300), minimum=2),
        vol_sample_interval_ms=_int(
            "volatility.sample_interval_ms", vol.get("sample_interval_ms", 1000)
        ),
        max_position=_decimal("risk.max_position", risk.get("max_position")),
        max_deviation_pct=_decimal(
            "risk.max_exchange_deviation_pct", risk.get("max_exchange_deviation_pct", 5)
        ),
        min_requests_remaining=_int(
            "risk.min_requests_remaining", risk.get("min_requests_remaining", 1000), minimum=0
        ),
        price_tick=_decimal("risk.price_tick", tick) if tick is not None else None,
        shadow=shadow,
    )


def load(path: Path) -> Settings:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    return parse(raw)
