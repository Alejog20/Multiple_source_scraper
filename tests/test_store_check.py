"""tests/test_store_check.py — Failure reporting, the daily canary and /diag."""

from datetime import time
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from telegram.error import BadRequest, NetworkError

import bot as bot_module
import core_engine
from scrape_common import ScrapeFailed


def _products(count, price=10.0, title="Headphones"):
    return [
        {"id": str(i), "title": title, "price": price, "source": "Amazon", "url": "https://x"}
        for i in range(count)
    ]


def _platform(**kwargs):
    return patch.object(core_engine, "_scrape_platform", AsyncMock(**kwargs))


async def test_blocked_store_is_reported_not_shown_as_zero():
    with _platform(side_effect=ScrapeFailed("curl_cffi: http_503")):
        result = await core_engine.execute_scrape("sony", ["amazon"], 1)
    assert result["errors"] == ["Amazon scrape failed: curl_cffi: http_503"]


async def test_user_is_told_when_the_title_filter_removed_everything():
    with _platform(return_value=_products(3)):
        result = await core_engine.execute_scrape("sony camera", ["amazon"], 1)
    assert result["total_found"] == 0
    assert "3 products were found" in result["errors"][0]


@pytest.mark.parametrize(
    "outcome, healthy",
    [
        ({"return_value": _products(5)}, True),
        ({"return_value": _products(4)}, False),
        ({"return_value": _products(20, price=None)}, False),
        ({"side_effect": ScrapeFailed("blocked")}, False),
    ],
)
async def test_check_store(outcome, healthy):
    with _platform(**outcome):
        assert (await core_engine.check_store("amazon"))[0] is healthy


class TestDailyCheck:
    async def _run(self, context, amazon_ok):
        async def fake(platform):
            return (amazon_ok if platform == "amazon" else True), "detail"

        with patch.object(bot_module, "check_store", fake), patch.object(bot_module, "ADMIN_USER_ID", 9):
            await bot_module._store_check_task(context)

    async def test_alerts_on_failure_and_once_on_recovery(self):
        context = MagicMock(bot_data={})
        context.bot.send_message = AsyncMock()
        for ok in (True, False, True, True):
            await self._run(context, ok)
        texts = [c.kwargs["text"] for c in context.bot.send_message.call_args_list]
        assert len(texts) == 2
        assert "amazon check failed" in texts[0]
        assert "amazon is working again" in texts[1]

    async def test_send_failure_does_not_raise(self):
        context = MagicMock(bot_data={})
        context.bot.send_message = AsyncMock(side_effect=RuntimeError("down"))
        await self._run(context, False)

    @pytest.mark.parametrize("setting, scheduled", [("06:30", True), ("off", False)])
    async def test_scheduling(self, setting, scheduled):
        app = MagicMock()
        app.bot.set_my_commands = AsyncMock()
        with (
            patch.object(bot_module, "init_db", AsyncMock()),
            patch.object(bot_module, "_restore_jobs_from_db", AsyncMock()),
            patch.object(bot_module, "ADMIN_USER_ID", 9),
            patch.object(bot_module, "STORE_CHECK_TIME", setting),
        ):
            await bot_module.post_init(app)
        assert app.job_queue.run_daily.called is scheduled
        if scheduled:
            assert app.job_queue.run_daily.call_args.kwargs["time"] == time(
                6, 30, tzinfo=ZoneInfo(bot_module.BOT_TIMEZONE)
            )


@pytest.mark.parametrize(
    "error, alerts", [(NetworkError("httpx.ReadError"), False), (BadRequest("bad"), True), (ValueError("x"), True)]
)
async def test_dropped_telegram_connections_do_not_alert(error, alerts):
    context = MagicMock(error=error, job=None)
    context.bot.send_message = AsyncMock()
    with patch.object(bot_module, "ADMIN_USER_ID", 9):
        await bot_module.error_handler(None, context)
    assert context.bot.send_message.called is alerts


async def test_diag_reports_both_stores_and_flags_empty_pages():
    context = MagicMock()
    context.bot.send_message = AsyncMock()

    async def fake_check(platform):
        return platform == "amazon", f"{platform} detail"

    empty = MagicMock(error=None, block_reason=None, products_found=0)
    with (
        patch.object(bot_module, "check_store", fake_check),
        patch("scripts.probe_amazon.get_public_ip", AsyncMock(return_value="1.2.3.4")),
        patch("scripts.probe_amazon.run_attempt", AsyncMock(return_value=empty)),
    ):
        await bot_module._run_diag_and_report(context, 1)
    text = context.bot.send_message.call_args.kwargs["text"]
    assert "✅ amazon: amazon detail" in text
    assert "❌ mercadolibre: mercadolibre detail" in text
    assert "⚠️ httpx_desktop: page loaded, but no products" in text
