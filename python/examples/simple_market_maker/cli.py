"""Command line: load the configuration, wire the parts together, run until Ctrl-C."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
from pathlib import Path

import httpx

from riverbit_mm import ExchangeClient, InfoClient, Signer
from simple_market_maker.bot import Bot, Executor, LiveExecutor, ShadowExecutor, StartupError
from simple_market_maker.config import ConfigError, Settings, load
from simple_market_maker.keys import KeyConfigError, load_signer
from simple_market_maker.reference import BookTickerFeed, ReferencePrice, feed_url

DEFAULT_CONFIG = Path(__file__).with_name("config.toml")
ENV_TOKEN = "RIVERBIT_MM_TOKEN"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="simple_market_maker",
        description="Simple example market maker. Start with --shadow: it sends nothing.",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="TOML file")
    parser.add_argument(
        "--shadow",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="--shadow: read only, print the orders it would place. --no-shadow: trade. "
        "Default: the config's [mode] shadow (true in the example).",
    )
    parser.add_argument(
        "--key-fd",
        type=int,
        default=None,
        help="read the API wallet private key from this open file descriptor "
        "(or set RIVERBIT_PRIVATE_KEY / RIVERBIT_KEY_FILE)",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="list every order of every requote, not a summary"
    )
    return parser.parse_args(argv)


def reference_from(cfg: Settings) -> ReferencePrice:
    primary = BookTickerFeed(cfg.source, cfg.source_url or feed_url(cfg.source, cfg.symbol))
    fallback = None
    if cfg.fallback_source and cfg.fallback_symbol:
        fallback = BookTickerFeed(
            cfg.fallback_source, feed_url(cfg.fallback_source, cfg.fallback_symbol)
        )
    return ReferencePrice(primary, fallback)


async def resolve_account(cfg: Settings, info: InfoClient, signer: Signer | None) -> str | None:
    """The account whose orders and position matter: a vault, the configured master, or the
    master of the API wallet (``userRole``: weight 60, so once, at startup)."""
    if cfg.vault:
        return cfg.vault
    if cfg.account:
        return cfg.account
    if signer is not None:
        role = await info.user_role(signer.address_lower)
        data = role.get("data") if isinstance(role, dict) else None
        if isinstance(role, dict) and role.get("role") == "agent" and data:
            return str(data["user"]).lower()
        return signer.address_lower
    return None


async def main(
    args: argparse.Namespace,
    *,
    http_client: httpx.AsyncClient | None = None,
    stop: asyncio.Event | None = None,
) -> int:
    try:
        cfg = load(args.config)
        shadow = cfg.shadow if args.shadow is None else args.shadow
        signer = None if shadow and args.key_fd is None else load_signer(args.key_fd)
    except (ConfigError, KeyConfigError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not shadow and signer is None:
        print(
            "error: trading needs a key: use --key-fd, RIVERBIT_PRIVATE_KEY or RIVERBIT_KEY_FILE",
            file=sys.stderr,
        )
        return 2
    token = os.environ.get(ENV_TOKEN) or None

    async with InfoClient(cfg.base_url, gateway_token=token, http_client=http_client) as info:
        account = await resolve_account(cfg, info, signer)
        reference = reference_from(cfg)
        exchange: ExchangeClient | None = None
        executor: Executor
        if shadow or signer is None:
            executor = ShadowExecutor()
            print(f"SHADOW mode: reads only, nothing is signed or sent ({cfg.base_url})")
        else:
            exchange = ExchangeClient(
                cfg.base_url,
                signer,
                vault_address=cfg.vault,
                gateway_token=token,
                http_client=http_client,
            )
            executor = LiveExecutor(exchange)
            print(f"LIVE mode: placing real orders on {cfg.base_url} as {signer.address}")
        bot = Bot(
            cfg,
            info=info,
            executor=executor,
            reference=reference,
            account=account,
            verbose=args.verbose,
        )
        stop = stop or asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):  # not on Windows
                loop.add_signal_handler(sig, stop.set)
        feed = asyncio.create_task(reference.run())
        code = 0
        try:
            await bot.start()
            while not stop.is_set():
                await bot.step()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), cfg.heartbeat_ms / 1000)
        except StartupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            code = 1
        except asyncio.CancelledError:
            code = 130
        finally:
            feed.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await feed
            if bot.asset is not None:
                await bot.shutdown()
            if exchange is not None:
                await exchange.aclose()
        return code


def run(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(main(parse_args(argv)))
    except KeyboardInterrupt:  # a signal handler normally gets there first
        return 130
