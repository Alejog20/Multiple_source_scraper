import asyncio
import logging
import random
import re
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import quote_plus, urljoin

import httpx
from curl_cffi.requests import AsyncSession as CurlSession
from selectolax.parser import HTMLParser, Node
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

try:
    from playwright_stealth import Stealth

    _stealth = Stealth()
except ImportError:
    _stealth = None

from debug_utils import (
    FileCache,
    get_realistic_headers,
    retry_with_backoff,
    validate_product_data,
    is_retryable_error,
    log_html_snippet,
    save_debug_html,
    console,
)
from proxy_config import block_heavy_resources, get_proxy_url, to_playwright_proxy
from scrape_common import FailureLog, ScrapeFailed, browser_context_options, describe_error

logger = logging.getLogger(__name__)

if _stealth is not None:
    logger.info("[Amazon] playwright-stealth is ACTIVE for the Playwright fallback.")
else:  # pragma: no cover — playwright-stealth is a pinned dependency; see pyproject.toml
    logger.warning(
        "[Amazon] playwright-stealth is NOT installed — falling back to the "
        "minimal inline stealth script. CAPTCHA/bot-detection risk is higher."
    )


_RESULT_MARKER = 'data-component-type="s-search-result"'
_CHALLENGE_MARKERS = (
    "bm-verify=",
    "triggerinterstitialchallenge",
    'id="checkpointform"',
    'action="/checkpoint/validate"',
)


def detect_amazon_block(html: str, status: int, final_url: str) -> Optional[str]:
    """Pure, offline-testable check for Amazon's anti-bot responses.

    Shared by the scraper and scripts/probe_amazon.py, so /diag and real
    searches agree on what counts as blocked.

    Args:
        html: Raw response body.
        status: HTTP status code (ignored for Playwright-sourced HTML, which
            has no meaningful status beyond navigation success).
        final_url: URL after following redirects.

    Returns:
        A short machine-readable reason string if the response looks like a
        block/CAPTCHA/robot-check page, or ``None`` if it looks like a
        normal result page.
    """
    if "/errors/validateCaptcha" in final_url:
        return "captcha_redirect"
    if status in (503, 429):
        return f"http_{status}"

    lowered = html.lower()
    if 'action="/errors/validatecaptcha"' in lowered:
        return "captcha_form"
    if "robot check" in lowered:
        return "robot_check_text"
    if "enter the characters you see below" in lowered:
        return "captcha_prompt_text"
    if "api-services-support@amazon.com" in lowered:
        return "captcha_support_email"
    if _RESULT_MARKER not in lowered and any(m in lowered for m in _CHALLENGE_MARKERS):
        return "js_challenge"
    return None


class AmazonScraper:
    def __init__(self) -> None:
        self.base_url = "https://www.amazon.com"
        self.cache = FileCache()
        self.failures = FailureLog()
        self.no_results = False

    async def search_products(self, query: str, max_pages: int) -> List[Dict[str, Any]]:
        logger.info(f"--- Starting Amazon Search for '{query}' ---")
        async with httpx.AsyncClient(
            http2=True, timeout=30.0, follow_redirects=True
        ) as client:
            all_products = []
            for page_num in range(1, max_pages + 1):
                console.log(f"[Amazon] Scraping page {page_num}/{max_pages} for '{query}'...")
                products = await self._execute_strategy_funnel(client, query, page_num)
                if products is None:
                    logger.warning(
                        f"[Amazon] Page {page_num}: Critical failure. Stopping search."
                    )
                    break
                all_products.extend(products)
                if not products:
                    if page_num == 1:
                        if self.failures.reasons and not self.no_results:
                            raise ScrapeFailed(self.failures.summary())
                        logger.warning("[Amazon] Page 1: No products found after all strategies. Stopping search.")
                    else:
                        logger.info(f"[Amazon] Page {page_num}: No more products. Search complete.")
                    break

        final_products = self._deduplicate(all_products)
        logger.info(f"--- Amazon Search Finished. Found {len(final_products)} total products. ---")
        return final_products

    async def _execute_strategy_funnel(
        self, client: httpx.AsyncClient, query: str, page_num: int
    ) -> Optional[List[Dict[str, Any]]]:
        logger.info(f"[Amazon] Page {page_num}: Executing Strategy Funnel...")

        # Cheapest first. curl_cffi leads because its TLS and HTTP/2 handshake
        # match the Chrome it claims to be; httpx's never can.
        strategies = [
            ("curl_cffi", False, lambda: self._fetch_with_curl(query, page_num)),
            ("httpx desktop", False, lambda: self._fetch_with_httpx(client, query, page_num, is_mobile=False)),
            ("httpx mobile", True, lambda: self._fetch_with_httpx(client, query, page_num, is_mobile=True)),
            ("browser", False, lambda: self._fetch_with_playwright(query, page_num)),
        ]
        for name, is_mobile, fetch in strategies:
            logger.info(f"[Amazon] Page {page_num}: -> [ATTEMPT] {name}")
            html = await fetch()
            if not html:
                if html == "":
                    self.failures.add(name, "empty response")
                continue
            products, is_valid = self._parse_html(html, is_mobile=is_mobile)
            if is_valid and products:
                logger.info(f"[Amazon] Page {page_num}:    -> [SUCCESS] {name} found {len(products)} products.")
                # Cache only pages that yielded products. Caching a block page
                # would replay the failure for the cache's whole lifetime.
                # Skip if it came from the cache: rewriting would renew its age.
                url = self._get_url(query, page_num, is_mobile)
                if self.cache.get(url) is None:
                    self.cache.set(url, html)
                return products
            if self.no_results:
                return []
            self.failures.add(name, "page loaded but no products were recognised")
            logger.warning(f"[Amazon] Page {page_num}:    -> [RESULT] {name} FAILED. No products recognised.")

        logger.error(f"[Amazon] Page {page_num}: All strategies FAILED.")
        return []

    async def _fetch_with_curl(self, query: str, page_num: int) -> Optional[str]:
        url = self._get_url(query, page_num, is_mobile=False)
        if (html := self.cache.get(url)) is not None:
            return html

        async def make_request() -> str:
            # New session per attempt: a retry leaves from another proxy IP.
            # No custom headers: curl_cffi sends the ones its Chrome would.
            try:
                async with CurlSession(impersonate="chrome", proxy=get_proxy_url("amazon")) as session:
                    response = await session.get(url, timeout=30)
            except Exception as exc:
                self.failures.add("curl_cffi", describe_error(exc))
                raise
            logger.info(f"HTTP Request: GET {url} \"{response.status_code}\"")
            reason = detect_amazon_block(response.text, response.status_code, str(response.url))
            if reason is None and response.status_code != 200:
                reason = f"http_{response.status_code}"
            if reason:
                self.failures.add("curl_cffi", reason)
                raise RuntimeError(f"Blocked: {reason}")
            return response.text

        return await retry_with_backoff(make_request, max_retries=2)

    async def _fetch_with_httpx(
        self, client: httpx.AsyncClient, query: str, page_num: int, is_mobile: bool
    ) -> Optional[str]:
        url = self._get_url(query, page_num, is_mobile)
        if (html := self.cache.get(url)) is not None:
            return html

        strategy = "httpx mobile" if is_mobile else "httpx desktop"
        headers = get_realistic_headers(is_mobile)
        # Let httpx advertise only what it can decode. The realistic list has
        # br and zstd, whose decoders are not installed: such a response would
        # come back as binary garbage.
        headers.pop("Accept-Encoding", None)

        async def make_request() -> Optional[str]:
            proxy_url = get_proxy_url("amazon")
            try:
                if proxy_url:
                    # A fresh connection and session per attempt, so a retry
                    # after a block goes out from a different residential IP.
                    async with httpx.AsyncClient(
                        http2=True, timeout=30.0, follow_redirects=True, proxy=proxy_url
                    ) as proxied_client:
                        response = await proxied_client.get(url, headers=headers)
                else:
                    response = await client.get(url, headers=headers)
            except Exception as exc:
                self.failures.add(strategy, describe_error(exc))
                raise
            logger.info(f"HTTP Request: GET {url} \"{response.status_code} {response.reason_phrase}\"")

            reason = detect_amazon_block(response.text, response.status_code, str(response.url))
            if reason is None and response.status_code != 200:
                reason = f"http_{response.status_code}"
            if reason is None:
                return response.text
            self.failures.add(strategy, reason)
            if proxy_url or is_retryable_error(response.status_code):
                raise RuntimeError(f"Blocked: {reason}")
            return None

        return await retry_with_backoff(make_request, max_retries=1)

    async def _fetch_with_playwright(  # pragma: no cover — real Playwright browser I/O
        self, query: str, page_num: int
    ) -> Optional[str]:
        url = self._get_url(query, page_num, is_mobile=False)
        logger.info(f"[Amazon] Playwright navigating to: {url}")

        async def playwright_request() -> str:
            # New exit IP per attempt, same IP for everything the page loads.
            proxy = to_playwright_proxy(get_proxy_url("amazon"))
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=True,
                    proxy=proxy,
                    args=[
                        '--no-sandbox',
                        '--disable-setuid-sandbox',
                        '--disable-dev-shm-usage',
                        '--disable-accelerated-2d-canvas',
                        '--no-first-run',
                        '--no-zygote',
                        '--disable-gpu',
                        '--disable-blink-features=AutomationControlled'
                    ]
                )

                context = await browser.new_context(
                    **browser_context_options(browser.version, "en-US")
                )

                if proxy:
                    await block_heavy_resources(context)

                pw_page = await context.new_page()

                if _stealth:
                    await _stealth.apply_stealth_async(pw_page)
                else:
                    await pw_page.add_init_script("""
                        Object.defineProperty(navigator, 'webdriver', {
                            get: () => undefined,
                        });
                        window.chrome = { runtime: {} };
                    """)

                await pw_page.goto(url, timeout=45000, wait_until="domcontentloaded")
                # One wait covering every known results container. It also gives
                # a JavaScript interstitial time to finish and reload the page.
                try:
                    await pw_page.wait_for_selector(
                        'div[data-component-type="s-search-result"], .s-main-slot', timeout=25000
                    )
                except PlaywrightTimeoutError:
                    html = await pw_page.content()
                    save_debug_html(html, "amazon_no_results")
                    reason = detect_amazon_block(html, 200, pw_page.url) or "no results appeared in 25s"
                    self.failures.add("browser", reason)
                    raise RuntimeError(reason) from None

                await asyncio.sleep(random.uniform(1, 2))
                return await pw_page.content()

        html = await retry_with_backoff(playwright_request, max_retries=1)
        if html is None and not any(r.startswith("browser") for r in self.failures.reasons):
            self.failures.add("browser", "could not load the page")
        return html

    def _parse_html(self, html: str, is_mobile: bool) -> Tuple[List[Dict[str, Any]], bool]:
        tree = HTMLParser(html)
        if not self._is_valid_page(tree):
            save_debug_html(html, "amazon_invalid_page")
            return [], False

        selectors = [
            'div[data-component-type="s-search-result"]',
            'div.s-result-item[data-asin]',
        ]
        container = next((tree.css(s) for s in selectors if tree.css(s)), [])

        products = []
        for item in container:
            product = self._extract_product_info(item)
            if product:
                products.append(product)
        return products, True

    def _is_valid_page(self, tree: HTMLParser) -> bool:
        logger.info("[Amazon] Page Analysis: Validating page content...")
        if tree.css_first('form[action="/errors/validateCaptcha"]'):
            logger.warning("[Amazon] Page Analysis: CAPTCHA detected.")
            return False
        no_results_node = tree.css_first("h1, .a-row")
        if no_results_node and "No results for" in no_results_node.text():
            logger.warning("[Amazon] Page Analysis: 'No results' page detected.")
            self.no_results = True
            return False

        body_text = tree.body.text() if tree.body else ""
        if len(body_text.strip()) < 100:
            logger.warning("[Amazon] Page Analysis: Page has minimal content, likely invalid.")
            return False

        logger.info("[Amazon] Page Analysis: Page appears valid.")
        return True

    def _extract_product_info(self, item: Node) -> Optional[Dict[str, Any]]:
        asin = item.attributes.get("data-asin")
        if not asin:
            return None

        def get_text(selector: str, default: Any = None) -> Optional[str]:
            node = item.css_first(selector)
            return node.text(strip=True) if node else default

        # Some cards put the brand in one <h2> and the product name in another.
        # The first match alone would be just the brand.
        headings = [h.text(strip=True) for h in item.css("h2")]
        if len(headings) > 1:
            headings = [" ".join(h for h in headings if h)]

        title_selectors = [
            'h2 a span',
            'h2 span',
            'h2 a',
            '.a-link-normal span',
            '[data-cy="title-recipe-title"]'
        ]
        title = headings[0] if len(item.css("h2")) > 1 else None
        for selector in title_selectors:
            if title:
                break
            title = get_text(selector)

        if not title:
            log_html_snippet(logger, "Amazon", "title", item.html)
            return None

        price_selectors = [
            ('span.a-price-whole', 'span.a-price-fraction'),
            ('span.a-price .a-offscreen', None),
            ('.a-price-range .a-offscreen', None)
        ]

        price = None
        for whole_sel, frac_sel in price_selectors:
            if frac_sel:
                price_whole = get_text(whole_sel)
                price_fraction = get_text(frac_sel)
                if price_whole and price_fraction:
                    try:
                        price = float(f"{price_whole.replace(',', '')}.{price_fraction}")
                        break
                    except ValueError:
                        continue
            else:
                price_text = get_text(whole_sel)
                if price_text:
                    try:
                        price_match = re.search(r'[\d,]+\.?\d*', price_text.replace(',', ''))
                        if price_match:
                            price = float(price_match.group())
                            break
                    except ValueError:  # pragma: no cover — regex only matches digits/one dot, always float-parseable
                        continue

        if price is None:
            log_html_snippet(logger, "Amazon", "price", item.html)

        rating_selectors = [
            "span.a-icon-alt",
            "[aria-label*='out of']",
            "[data-cy*='rating']"
        ]
        rating = None
        for selector in rating_selectors:
            rating_text = get_text(selector)
            if rating_text:
                try:
                    rating_match = re.search(r'(\d+\.?\d*)\s*out of', rating_text)
                    if rating_match:
                        rating = float(rating_match.group(1))
                        break
                    rating_match = re.search(r'(\d+\.?\d*)', rating_text)
                    if rating_match:
                        rating = float(rating_match.group(1))
                        break
                except (ValueError, IndexError):  # pragma: no cover — capture group is always a valid float literal
                    continue

        review_selectors = [
            'span.a-size-base[dir="auto"]',
            'a[href*="#reviews"] span',
            '[data-cy*="reviews"]'
        ]
        review_count = None
        for selector in review_selectors:
            review_text = get_text(selector)
            if review_text:
                try:
                    review_match = re.search(r'([\d,]+)', review_text.replace('(', '').replace(')', ''))
                    if review_match:
                        review_count = int(review_match.group(1).replace(',', ''))
                        break
                except ValueError:
                    continue

        url_selectors = [
            "a.a-link-normal.s-no-outline",
            "a.a-link-normal",
            "h2 a",
            "a[href*='/dp/']"
        ]
        url = None
        for selector in url_selectors:
            url_node = item.css_first(selector)
            if url_node and url_node.attributes.get("href"):
                url = urljoin(self.base_url, url_node.attributes["href"])
                break

        if not url:
            url = f"{self.base_url}/dp/{asin}"

        is_ad = bool(
            item.css_first('.puis-sponsored-label-info-icon') or
            item.css_first('.s-sponsored-label-info-icon') or
            item.css_first('[aria-label="Sponsored"]') or
            item.css_first('[aria-label="Patrocinado"]')
        )

        raw_product = {
            "id": asin,
            "source": "Amazon",
            "title": title,
            "url": url,
            "price": price,
            "currency": get_text("span.a-price-symbol", default="$"),
            "rating": rating,
            "review_count": review_count,
            "is_ad": is_ad,
        }

        validated_product = validate_product_data(raw_product)
        return validated_product

    def _get_url(self, query: str, page_num: int, is_mobile: bool) -> str:
        q = quote_plus(query)
        if is_mobile:
            return f"https://www.amazon.com/gp/aw/s?k={q}&page={page_num}"
        return f"https://www.amazon.com/s?k={q}&page={page_num}"

    def _get_headers(self, is_mobile: bool) -> Dict[str, str]:
        return get_realistic_headers(is_mobile)

    def _deduplicate(self, products: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return list({p["id"]: p for p in products}.values())