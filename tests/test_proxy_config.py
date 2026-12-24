"""tests/test_proxy_config.py — Offline tests for per-platform proxy settings."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import proxy_config
from amazon_scraper import AmazonScraper

URL = "http://login__cr.us:p%40ss@gw.dataimpulse.com:823"


@pytest.fixture(autouse=True)
def _no_proxy_env(monkeypatch):
    for var in proxy_config.PROXY_ENV_VARS.values():
        monkeypatch.delenv(var, raising=False)


def test_unset_or_blank_means_direct(monkeypatch):
    assert proxy_config.get_proxy_url("amazon") is None
    monkeypatch.setenv("HTTPS_PROXY_AMAZON", "  ")
    assert proxy_config.get_proxy_url("amazon") is None
    assert proxy_config.to_playwright_proxy(None) is None


def test_dataimpulse_gets_a_new_session_per_call(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY_AMAZON", URL)
    first, second = (
        proxy_config.to_playwright_proxy(proxy_config.get_proxy_url("amazon")) for _ in range(2)
    )
    assert first["server"] == "http://gw.dataimpulse.com:823"
    assert first["username"].startswith("login__cr.us;sessid.")
    assert first["password"] == "p@ss"
    assert first["username"] != second["username"]
    assert proxy_config.get_proxy_url("mercadolibre") is None


@pytest.mark.parametrize(
    "login, expected_prefix",
    [("login", "login__sessid."), ("login__cr.co;sessid.fixed", "login__cr.co;sessid.fixed")],
)
def test_session_suffix(login, expected_prefix):
    assert proxy_config._with_session(login).startswith(expected_prefix)


def test_other_providers_are_left_alone(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY_AMAZON", "http://user:pw@proxy.example:8080")
    assert proxy_config.get_proxy_url("amazon") == "http://user:pw@proxy.example:8080"
    monkeypatch.setenv("HTTPS_PROXY_AMAZON", "http://proxy.example:8080")
    url = proxy_config.get_proxy_url("amazon")
    assert proxy_config.to_playwright_proxy(url) == {"server": "http://proxy.example:8080"}


@pytest.mark.parametrize(
    "bad", ["gw.dataimpulse.com:823", "http://u:secret@host", "http://u:secret@host:bad"]
)
def test_malformed_url_fails_without_leaking_it(monkeypatch, bad):
    monkeypatch.setenv("HTTPS_PROXY_AMAZON", bad)
    with pytest.raises(ValueError, match="HTTPS_PROXY_AMAZON") as exc:
        proxy_config.get_proxy_url("amazon")
    assert "secret" not in str(exc.value)


def test_describe_hides_credentials(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY_AMAZON", URL)
    assert (
        proxy_config.describe_proxies() == "amazon=gw.dataimpulse.com, mercadolibre=direct"
    )


async def test_only_heavy_resources_are_blocked():
    context = MagicMock(route=AsyncMock())
    await proxy_config.block_heavy_resources(context)
    handler = context.route.call_args.args[1]
    for kind, blocked in (("image", True), ("document", False)):
        route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        route.request.resource_type = kind
        await handler(route)
        assert route.abort.await_count == int(blocked)
        assert route.continue_.await_count == int(not blocked)


async def test_captcha_with_status_200_is_not_cached():
    scraper = AmazonScraper()
    client = AsyncMock(spec=httpx.AsyncClient)
    client.get.return_value = httpx.Response(
        200,
        text='<form action="/errors/validateCaptcha"></form>',
        request=httpx.Request("GET", "https://www.amazon.com/s"),
    )
    assert await scraper._fetch_with_httpx(client, "q", 1, is_mobile=False) is None
    assert scraper.cache.get(scraper._get_url("q", 1, False)) is None
