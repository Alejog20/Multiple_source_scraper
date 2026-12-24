"""tests/test_fetch_integration.py — The real HTTP clients against a fake store.

The scrapers' network code used to be excluded from coverage and never ran in
CI. Here httpx, curl_cffi and (when installed) Chromium talk to a local server
that misbehaves the way the real stores do. No external traffic.
"""

import asyncio
import gzip
from functools import partial
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import scrape_common
from amazon_scraper import AmazonScraper, detect_amazon_block
from debug_utils import retry_with_backoff
from mercadolibre_scraper import MercadoLibreScraper, detect_mercadolibre_block
from scrape_common import ScrapeFailed

FILLER = "<p>" + "content " * 40 + "</p>"
AMAZON_OK = f"""<html><body>{FILLER}
<div data-component-type="s-search-result" data-asin="B01">
<h2><span>Sony</span></h2><h2><a href="/dp/B01"><span>WH-1000XM5 Headphones</span></a></h2>
<span class="a-price"><span class="a-price-whole">199</span><span class="a-price-fraction">99</span></span>
</div></body></html>"""
CAPTCHA = f'<html><body>{FILLER}<form action="/errors/validateCaptcha"></form></body></html>'
JS_CHALLENGE = f'<html><body>{FILLER}<script>triggerInterstitialChallenge()</script></body></html>'
NO_RESULTS = f"<html><body><h1>No results for zzqq</h1>{FILLER}</body></html>"
ML_OK = f"""<html><body>{FILLER}<ol><li class="ui-search-layout__item">
<h3 class="poly-component__title-wrapper"><a class="poly-component__title"
href="https://articulo.mercadolibre.com.co/MCO-123456789-x">Audifonos</a></h3>
<div class="poly-price"><span class="andes-money-amount__fraction">120.000</span></div>
</li></ol></body></html>"""
ML_DECOY = '<html><body><script src="/suspicious-traffic-frontend/app.js"></script></body></html>'
ML_NO_RESULTS = f"<html><body>{FILLER}No hay publicaciones que coincidan con tu búsqueda</body></html>"


class FakeStore:
    """Answers each request with the next (status, body), repeating the last."""

    def __init__(self):
        self.responses = [(200, "")]
        self.requests: list[dict[str, str]] = []

    async def handle(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            headers = {k.lower(): v for k, _, v in (h.partition(": ") for h in head[1:] if h)}
            if "favicon" not in head[0]:
                self.requests.append(headers)
                status, body = self.responses[0]
                if len(self.responses) > 1:
                    self.responses.pop(0)
            else:
                status, body = 404, ""
            payload = gzip.compress(body.encode())
            writer.write(
                f"HTTP/1.1 {status} X\r\nContent-Type: text/html; charset=utf-8\r\n"
                f"Content-Encoding: gzip\r\nContent-Length: {len(payload)}\r\n"
                "Connection: close\r\n\r\n".encode() + payload
            )
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


@pytest.fixture
async def store(monkeypatch):
    for var in ("HTTPS_PROXY_AMAZON", "HTTPS_PROXY_MERCADOLIBRE", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    for module in ("amazon_scraper", "mercadolibre_scraper"):
        monkeypatch.setattr(f"{module}.retry_with_backoff", partial(retry_with_backoff, base_delay=0))
    fake = FakeStore()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    fake.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/s"
    yield fake
    server.close()


@pytest.fixture
def amazon(store):
    scraper = AmazonScraper()
    scraper._get_url = lambda q, p, is_mobile: f"{store.url}?q={q}&p={p}&m={is_mobile}"
    scraper._fetch_with_playwright = AsyncMock(return_value=None)
    return scraper


@pytest.fixture
def mercadolibre(store):
    scraper = MercadoLibreScraper()
    scraper._get_url = lambda q, p: f"{store.url}?q={q}&p={p}"
    scraper._fetch_with_playwright = AsyncMock(return_value=None)
    return scraper


class TestAmazon:
    async def test_first_method_works_and_title_includes_product_name(self, store, amazon):
        store.responses = [(200, AMAZON_OK)]
        products = await amazon.search_products("sony", 1)
        assert products[0]["title"] == "Sony WH-1000XM5 Headphones"
        assert products[0]["price"] == 199.99
        assert len(store.requests) == 1
        # curl_cffi's own Chrome headers, not a random browser's.
        assert "Chrome/" in store.requests[0]["user-agent"]

    async def test_recovers_after_a_503(self, store, amazon):
        store.responses = [(503, "Sorry"), (200, AMAZON_OK)]
        assert len(await amazon.search_products("sony", 1)) == 1

    @pytest.mark.parametrize(
        "status, body, reason",
        [(503, "Sorry", "http_503"), (404, "", "http_404"), (200, CAPTCHA, "captcha_form"), (200, JS_CHALLENGE, "js_challenge")],
    )
    async def test_block_is_an_error_and_is_never_cached(self, store, amazon, status, body, reason):
        store.responses = [(status, body)]
        with pytest.raises(ScrapeFailed, match=reason):
            await amazon.search_products("sony", 1)
        # The next run must reach the store again instead of replaying the block.
        store.responses = [(200, AMAZON_OK)]
        retry = AmazonScraper()
        retry._get_url = amazon._get_url
        assert len(await retry.search_products("sony", 1)) == 1

    async def test_requests_are_bounded_when_blocked(self, store, amazon):
        store.responses = [(503, "Sorry")]
        with pytest.raises(ScrapeFailed):
            await amazon.search_products("sony", 1)
        assert len(store.requests) <= 7

    async def test_genuine_no_results_is_not_an_error(self, store, amazon):
        store.responses = [(200, NO_RESULTS)]
        assert await amazon.search_products("zzqq", 1) == []
        assert len(store.requests) == 1

    async def test_empty_response_is_reported(self, store, amazon):
        store.responses = [(200, "")]
        with pytest.raises(ScrapeFailed, match="empty response"):
            await amazon.search_products("sony", 1)

    async def test_layout_change_is_reported(self, store, amazon):
        store.responses = [(200, f"<html><body>{FILLER}</body></html>")]
        with pytest.raises(ScrapeFailed, match="no products were recognised"):
            await amazon.search_products("sony", 1)

    async def test_httpx_only_advertises_encodings_it_can_decode(self, store, amazon):
        store.responses = [(200, AMAZON_OK)]
        async with httpx.AsyncClient() as client:
            html = await amazon._fetch_with_httpx(client, "sony", 1, is_mobile=False)
        assert "s-search-result" in html
        offered = {e.strip() for e in store.requests[0]["accept-encoding"].split(",")}
        assert offered <= set(httpx._decoders.SUPPORTED_DECODERS)

    async def test_reading_the_cache_does_not_renew_it(self, store, amazon):
        store.responses = [(200, AMAZON_OK)]
        await amazon.search_products("sony", 1)
        with patch.object(amazon.cache, "set") as cache_set:
            assert len(await amazon.search_products("sony", 1)) == 1
        cache_set.assert_not_called()
        assert len(store.requests) == 1

    async def test_proxy_failure_is_named_without_leaking_the_login(self, store, amazon, monkeypatch):
        monkeypatch.setenv("HTTPS_PROXY_AMAZON", "http://user:secret@127.0.0.1:1")
        with pytest.raises(ScrapeFailed) as exc:
            await amazon.search_products("sony", 1)
        assert "secret" not in str(exc.value)
        assert "curl_cffi" in str(exc.value) and "httpx desktop" in str(exc.value)

    async def test_proxied_httpx_uses_the_proxy(self, store, amazon, monkeypatch):
        store.responses = [(200, AMAZON_OK)]
        monkeypatch.setenv("HTTPS_PROXY_AMAZON", store.url.replace("http://", "http://u:p@").removesuffix("/s"))
        async with httpx.AsyncClient() as client:
            assert await amazon._fetch_with_httpx(client, "sony", 1, is_mobile=False)
        assert "proxy-authorization" in store.requests[0]


class TestMercadoLibre:
    async def test_visible_cards_are_parsed(self, store, mercadolibre):
        store.responses = [(200, ML_OK)]
        products = await mercadolibre.search_products("audifonos", 1)
        assert products[0]["price"] == 120000
        assert await mercadolibre.search_products("audifonos", 1) == products
        assert len(store.requests) == 1  # second search came from the cache

    @pytest.mark.parametrize(
        "status, body, reason", [(200, ML_DECOY, "suspicious_traffic_page"), (403, "", "http_403")]
    )
    async def test_block_is_reported(self, store, mercadolibre, status, body, reason):
        store.responses = [(status, body)]
        with pytest.raises(ScrapeFailed, match=reason):
            await mercadolibre.search_products("audifonos", 1)

    async def test_empty_response_is_reported(self, store, mercadolibre):
        with pytest.raises(ScrapeFailed, match="empty response"):
            await mercadolibre.search_products("audifonos", 1)

    async def test_genuine_no_results_is_not_an_error(self, store, mercadolibre):
        store.responses = [(200, ML_NO_RESULTS)]
        assert await mercadolibre.search_products("zzqq", 1) == []

    async def test_connection_failure_is_reported(self, store, mercadolibre):
        mercadolibre._get_url = lambda q, p: "http://127.0.0.1:1/"
        with pytest.raises(ScrapeFailed, match="curl_cffi"):
            await mercadolibre.search_products("audifonos", 1)

    @pytest.mark.parametrize("data", ['{"changed": true}', '{"query": {"results": [{"metadata": {}}]}}', "{broken"])
    def test_changed_embedded_data_falls_back_to_visible_cards(self, data):
        html = ML_OK.replace("<ol>", f'<script id="___NEXT_DATA__">{data}</script><ol>')
        products, valid = MercadoLibreScraper()._parse_html(html)
        assert valid and len(products) == 1

    def test_special_characters_are_escaped_in_urls(self):
        assert MercadoLibreScraper()._get_url("tv 50% & más", 1).endswith("/tv-50%25-%26-m%C3%A1s")
        assert "k=c%2B%2B+%26+c" in AmazonScraper()._get_url("c++ & c", 1, False)


@pytest.mark.parametrize(
    "html, url, reason",
    [
        ("", "https://www.mercadolibre.com.co/gz/account-verification", "account_verification"),
        ("go to account-verification", "https://x", "account_verification"),
        ("trackPowResult()", "https://x", "js_challenge"),
        ("poly-card verifyChallenge", "https://x", None),
        ("hello", "https://x", None),
    ],
)
def test_detect_mercadolibre_block(html, url, reason):
    assert detect_mercadolibre_block(html, 200, url) == reason


def test_results_page_mentioning_a_challenge_script_is_not_a_block():
    assert detect_amazon_block(AMAZON_OK + "bm-verify=", 200, "https://www.amazon.com/s") is None


def test_describe_error_names_proxy_refusals_only():
    assert "proxy" in scrape_common.describe_error(RuntimeError("CONNECT tunnel failed, response 407"))
    assert scrape_common.describe_error(ValueError("http://u:secret@h")) == "ValueError"


def test_browser_identity_matches_the_running_version():
    options = scrape_common.browser_context_options("142.0.7444.59", "es-CO")
    assert "Chrome/142.0.0.0" in options["user_agent"]
    assert options["locale"] == "es-CO"


async def _chromium_available() -> bool:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        try:
            await (await p.chromium.launch(headless=True)).close()
            return True
        except Exception:
            return False


class TestBrowser:
    """Real Chromium. Skipped where `playwright install chromium` has not run."""

    async def test_loads_results_with_a_consistent_identity(self, store):
        if not await _chromium_available():
            pytest.skip("Chromium is not installed")
        store.responses = [(200, AMAZON_OK)]
        scraper = AmazonScraper()
        scraper._get_url = lambda q, p, is_mobile: store.url
        assert "s-search-result" in await scraper._fetch_with_playwright("sony", 1)
        request = store.requests[0]
        assert "HeadlessChrome" not in request["user-agent"] + request.get("sec-ch-ua", "")
        assert "Chrome/" in request["user-agent"]

        ml = MercadoLibreScraper()
        ml._get_url = lambda q, p: store.url
        store.responses = [(200, ML_OK)]
        assert "poly-component" in await ml._fetch_with_playwright("audifonos", 1)

    async def test_waits_for_a_page_that_reloads_itself(self, store):
        if not await _chromium_available():
            pytest.skip("Chromium is not installed")
        interim = f"<html><body>{FILLER}<script>setTimeout(() => location.reload(), 500)</script></body></html>"
        store.responses = [(200, interim), (200, ML_OK)]
        ml = MercadoLibreScraper()
        ml._get_url = lambda q, p: store.url
        assert "poly-component" in await ml._fetch_with_playwright("audifonos", 1)
