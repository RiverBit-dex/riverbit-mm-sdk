"""Where the API wallet's private key comes from.

Never from the configuration file and never from the command line (both end up in
shell history, process listings and version control). In order of preference:

* ``--key-fd N``: a file descriptor that is already open, for example
  ``python -m simple_market_maker --no-shadow --key-fd 3 3< ./api-wallet.key``;
* ``RIVERBIT_PRIVATE_KEY``: an environment variable;
* ``RIVERBIT_KEY_FILE``: the path of a file that holds one line (keep it out of git).
"""

from __future__ import annotations

import os
from pathlib import Path

from riverbit_mm import Signer

ENV_KEY = "RIVERBIT_PRIVATE_KEY"
ENV_KEY_FILE = "RIVERBIT_KEY_FILE"


class KeyConfigError(ValueError):
    """No usable key; the message never contains key material."""


def read_key(fd: int | None = None, environ: dict[str, str] | None = None) -> str | None:
    """Return the key text, or ``None`` when no source is set."""
    env = os.environ if environ is None else environ
    if fd is not None:
        with os.fdopen(os.dup(fd), encoding="utf-8", closefd=True) as handle:
            return handle.read().strip() or None
    if env.get(ENV_KEY):
        return env[ENV_KEY].strip()
    if env.get(ENV_KEY_FILE):
        return Path(env[ENV_KEY_FILE]).read_text(encoding="utf-8").strip() or None
    return None


def load_signer(fd: int | None = None, environ: dict[str, str] | None = None) -> Signer | None:
    key = read_key(fd, environ)
    if key is None:
        return None
    try:
        return Signer(key)
    except Exception:
        # Not chained on purpose: the original message could echo part of the value.
        raise KeyConfigError(
            "the private key is not valid (expected 0x-prefixed 32-byte hex)"
        ) from None
