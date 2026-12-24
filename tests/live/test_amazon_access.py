"""tests/live/test_amazon_access.py — Opt-in check against the real stores.

Skipped by default and always in CI. It only means something from the server
that runs the bot, through its proxy: elsewhere the stores see another IP.
The bot runs the same check daily (see STORE_CHECK_TIME).
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.getenv("RUN_LIVE") != "1", reason="live network test; set RUN_LIVE=1 to run"
    ),
]


@pytest.mark.parametrize("platform", ["amazon", "mercadolibre"])
async def test_store_returns_priced_products(platform):
    from core_engine import check_store

    healthy, detail = await check_store(platform)
    assert healthy, detail
