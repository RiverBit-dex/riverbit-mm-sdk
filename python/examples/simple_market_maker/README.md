# Simple market maker (example)

A small market maker you can read in one sitting, built on the [`riverbit_mm`](../../) SDK. It keeps a ladder of post-only bids and asks around a reference price taken from a public Binance stream, widens the ladder when the market gets volatile, and cancels everything when something looks wrong.

> **This is an example, not a product.** It is a starting point for your own strategy. The numbers in `config.example.toml` are example values, not a recommendation. Start on the test (PRE) environment with a test account, use small sizes, and read the code before you trade. You trade at your own risk; nothing here is financial advice and there is no warranty (see the [license](../../../LICENSE)).

> **Never commit a private key.** The key is read only from a file descriptor or an environment variable, never from the configuration file or the command line. `config.toml` and key files are in `.gitignore`; keep it that way.

## Quick start

You need Python 3.10 or newer. All commands run in `python/examples` of a checkout.

```sh
git clone https://github.com/RiverBit-dex/riverbit-mm-sdk.git
cd riverbit-mm-sdk/python
python -m venv .venv && . .venv/bin/activate
pip install -e .            # on Python 3.10 also: pip install tomli
cd examples

# 1. Configure: copy the example and edit your copy (coin, reference symbol, sizes, limits).
cp simple_market_maker/config.example.toml simple_market_maker/config.toml

# 2. Shadow mode first: read only, prints the orders it would place. Nothing is signed or sent,
#    and no key is needed (put your master account address in [exchange] account to also read
#    your position and request quota).
python -m simple_market_maker --shadow

# 3. When the output looks right, trade on the test environment with a test account.
#    Set `shadow = false` in the config or pass --no-shadow, and give the API wallet key
#    through a file descriptor ...
python -m simple_market_maker --no-shadow --key-fd 3 3< ./api-wallet.key
#    ... or an environment variable.
RIVERBIT_PRIVATE_KEY=0x... python -m simple_market_maker --no-shadow
```

Press Ctrl-C to stop: the bot cancels its orders, reads the account back to check, and tells you if anything may still be live.

The API wallet must first be authorized by the master account (see the [protocol guide](../../../docs/api-guide.md)). Shadow output looks like this:

```text
SHADOW mode: reads only, nothing is signed or sent (https://pre-api.riverbit.io)
market BTC: asset index 1, size decimals 5, price tick 1, order size 0.001
[shadow] would place  buy  L1 0.001 @ 60432 (-2.1bp)
[shadow] would place  buy  L2 0.001 @ 60414 (-5.0bp)
...
[shadow] would place  sell L1 0.001 @ 60457 (+2.1bp)
...
[shadow] would modify buy  L1 0.001 @ 60428 (-2.0bp) (was 60432)
[shadow] would modify 15 more order(s) (--verbose lists them)
```

## How it works

```text
 Binance bookTicker                       RiverBit REST (/info, /exchange)
 (public websocket)                              ^            |
        |                                        |            | reads every sync_interval_s:
        v                                        |            | orders, position, quota, book
  reference mid ---> volatility ---> ladder ---> diff ---> requests
                     (widen x1..N)   (levels,    (what     batchModify  moved orders, same cloid
                                      position    differs)  order        missing orders
                                      limit)                cancelByCloid  everything else

   asks   mid + 25bp x m  ----- L8                 m = clamp(realized vol / baseline, 1, max)
          mid +  5bp x m  ----- L2
          mid +  2bp x m  ----- L1   (tightest)
   ======================= reference mid
          mid -  2bp x m  ----- L1
          mid -  5bp x m  ----- L2
   bids   mid - 25bp x m  ----- L8                 every level has the same size
```

Once per `heartbeat_ms` the bot:

1. **Reads the reference.** The mid of the Binance best bid and ask. If the stream is older than `max_age_ms` (or the optional fallback source is also stale) the reference is stale.
2. **Stands down when it must.** It cancels every order, and sends nothing new, while the reference is stale, the position cannot be read, the reference is more than `max_exchange_deviation_pct` away from the exchange mid, or the account's request quota is below `min_requests_remaining`. It says why, and starts quoting again when the condition clears.
3. **Builds the ladder.** Level `i` is `levels_bp[i] x multiplier` basis points from the mid on each side, rounded away from the mid (bids down, asks up) to the market's price rules. All levels have `size_per_level`. Levels worth less than the 10 USD minimum notional are skipped.
4. **Applies the position limit.** The bids of the ladder never add up to more than `max_position - position`, and the asks never to more than `max_position + position`, so even if every order fills the position stays inside the limit. A side with no room left is dropped, and the other side then only reduces: its orders are reduce-only and never exceed the open position.
5. **Sends only the difference.** An order whose price is within `requote_threshold_bp` of its target, with the right size, is left alone: **no request**. Moved orders go in one `batchModify` that keeps each order's cloid, missing ones in one `order`, unwanted ones in one `cancelByCloid`. Nothing differs, nothing is sent.

Realized volatility is the standard deviation of the log returns of the reference mid, sampled every `sample_interval_ms` over the last `window` samples, in basis points per sample. Compare it with a baseline measured at the same sampling interval for your market: `baseline_bp` is just a number to start from.

### What it does when a request goes wrong

- **Unknown outcome** (timeout, HTTP 5xx, duplicate nonce, malformed reply): the bot never re-signs it. It keeps the request pending, holds new orders, and every heartbeat reads the order status of every cloid the request names (`reconcile_unknown`). Orders of a lost placement that turn out to exist are adopted into their slots. A cancel request counts as settled once its targets are terminal; the bot never reuses a cloid, so a late cancel cannot hit a new order.
- **Rejected leg or request:** counted, logged, and the bot waits a few seconds and re-reads the account before it changes anything. A request-quota rejection waits ten seconds (one request per ten seconds is still accepted over the cap).
- **Leftovers:** every cloid the bot makes starts with the same four tag bytes. At start it cancels orders carrying the tag that it does not know (from a crashed run) and nothing else; your other orders are never touched.
- **Ctrl-C / SIGTERM:** cancel by cloid, read the orders back, report. If the cancel or the read fails it says that orders may still be live and what to check.

### Request quota

Every order, modify and cancel leg costs one request of the account's [request quota](../../../docs/api-guide.md) (10 000 plus one per USD traded). A ladder of 16 orders that is requoted every heartbeat costs up to 16 requests per second. Raise `requote_threshold_bp` and `heartbeat_ms`, use fewer levels, or buy requests when the numbers say you need to; the bot reads the quota on every sync, prints it in its status line, and stops quoting below `min_requests_remaining`. It never buys requests by itself.

## Configuration

All settings are in the TOML file; unknown keys are errors. See [`config.example.toml`](config.example.toml).

| Section | Setting | Meaning |
|---|---|---|
| `[market]` | `coin` | Exchange coin name, for example `BTC` |
| `[exchange]` | `base_url` | REST endpoint (PRE by default) |
| | `account` | Master account address; optional with a key (found from the API wallet), needed to read the position in shadow mode without a key |
| | `vault` | Trade for this vault instead (the API wallet must be authorized for it) |
| `[reference]` | `source`, `symbol` | `binance_futures` (USD-M) or `binance_spot`, and the Binance symbol |
| | `fallback_source`, `fallback_symbol` | Optional second public source, used only while the first is stale |
| | `max_age_ms` | Older than this is stale |
| | `url` | Optional: replace the stream URL |
| `[quoting]` | `levels_bp` | Offsets of the levels from the mid in bp, increasing; one bid and one ask each |
| | `size_per_level` | Size of every order, in base units, as a decimal string |
| | `heartbeat_ms` | How often quotes are compared with the reference |
| | `requote_threshold_bp` | Leave an order alone while it is this close to its target |
| | `sync_interval_s` | How often orders, position, quota and the exchange book are read back |
| `[volatility]` | `baseline_bp`, `max_multiplier` | `multiplier = clamp(realized / baseline, 1, max_multiplier)` |
| | `window`, `sample_interval_ms` | Samples used and how often they are taken |
| `[risk]` | `max_position` | Position limit per side, in base units |
| | `max_exchange_deviation_pct` | Stop quoting if the reference is this far from the exchange mid |
| | `min_requests_remaining` | Stop quoting below this quota |
| | `price_tick` | Optional price tick; by default the largest grid the exchange's own book prices sit on |
| `[mode]` | `shadow` | `true`: read only. Overridden by `--shadow` / `--no-shadow` |

Environment: `RIVERBIT_PRIVATE_KEY` (the key), `RIVERBIT_KEY_FILE` (path of a file with the key), `RIVERBIT_MM_TOKEN` (optional gateway credential). Options: `--config PATH`, `--shadow` / `--no-shadow`, `--key-fd N`, `--verbose`.

## Safety notes

- **Use the test environment first**, with a test account and a key that holds nothing else.
- **Start small.** `size_per_level` and `max_position` are your first line of risk control; the position check runs every `sync_interval_s`, so fills between two reads are only bounded by the resting sizes.
- Orders are post-only (`Alo`): an order that would cross is rejected, never executed as a taker.
- The reference is a public feed from another venue. If it is wrong, late or far from this market, you quote wrong prices. The staleness and deviation guards are simple safety nets, not a risk system.
- Run **one** instance per signer (nonces cannot be coordinated across processes). The bot keeps no journal on disk; after a crash it cancels its leftover orders at the next start.
- Not included on purpose: inventory skew, fill-aware cooldowns, a durable request journal, bin-ws event streams, multiple markets, hedging. They are where your own edge goes.

## Code map

| File | What |
|---|---|
| [`quoting.py`](quoting.py) | Pure maths: volatility, ladder, price rounding, position limit, the diff. No I/O |
| [`bot.py`](bot.py) | The loop, account reads, requests, unknown-outcome handling, shutdown; `ShadowExecutor` and `LiveExecutor` |
| [`reference.py`](reference.py) | The Binance `bookTicker` feed, staleness, fallback |
| [`config.py`](config.py), [`keys.py`](keys.py), [`cli.py`](cli.py) | Settings, key loading, command line |

The tests (`python/tests/test_market_maker_example.py`) run the whole bot against an in-process fake exchange.
