import asyncio
import logging
import random
import re
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import quote
import hashlib
import json # Added: Required for JSON parsing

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
    log_html_snippet,
    save_debug_html,
    console,
)
from proxy_config import block_heavy_resources, get_proxy_url, to_playwright_proxy
from scrape_common import FailureLog, ScrapeFailed, browser_context_options, describe_error

logger = logging.getLogger(__name__)

if _stealth is not None:
    logger.info("[MercadoLibre] playwright-stealth is ACTIVE for the Playwright fallback.")
else:  # pragma: no cover — playwright-stealth is a pinned dependency; see pyproject.toml
    logger.warning(
        "[MercadoLibre] playwright-stealth is NOT installed — falling back to "
        "the minimal inline stealth script. CAPTCHA/bot-detection risk is higher."
    )


_RESULT_MARKERS = ("ui-search-layout__item", "poly-card")


def detect_mercadolibre_block(html: str, status: int, final_url: str) -> Optional[str]:
    """Return why a response is not a real results page, or None if it looks fine.

    MercadoLibre often answers a blocked request with status 200, so the body
    has to be checked.
    """
    if "account-verification" in final_url:
        return "account_verification"
    if status != 200:
        return f"http_{status}"
    if any(marker in html for marker in _RESULT_MARKERS):
        return None
    if "suspicious-traffic" in html:
        return "suspicious_traffic_page"
    if "account-verification" in html:
        return "account_verification"
    if any(m in html for m in ("verifyChallenge", "trackPowResult", "snoopy-script")):
        return "js_challenge"
    return None


class MercadoLibreScraper:
    def __init__(self, country_code: str = "co") -> None:
        self.base_url = f"https://www.mercadolibre.com.{country_code}"
        self.cache = FileCache()
        self.failures = FailureLog()
        self.no_results = False

    async def search_products(self, query: str, max_pages: int) -> List[Dict[str, Any]]:
        logger.info(f"--- Starting MercadoLibre Search for '{query}' ---")
        all_products = []
        for page_num in range(1, max_pages + 1):
            console.log(f"[MercadoLibre] Scraping page {page_num}/{max_pages} for '{query}'...")
            products = await self._execute_strategy_funnel(query, page_num)
            if products is None:
                logger.warning(f"[MercadoLibre] Page {page_num}: Critical failure. Stopping search.")
                break
            all_products.extend(products)
            if not products:
                if page_num == 1:
                    if self.failures.reasons and not self.no_results:
                        raise ScrapeFailed(self.failures.summary())
                    logger.warning("[MercadoLibre] Page 1: No products found. Stopping search.")
                else:
                    logger.info(f"[MercadoLibre] Page {page_num}: No more products. Search complete.")
                break
            if page_num < max_pages:
                await asyncio.sleep(random.uniform(1.0, 2.5))

        final_products = self._deduplicate(all_products)
        logger.info(f"--- MercadoLibre Search Finished. Found {len(final_products)} total products. ---")
        return final_products

    async def _execute_strategy_funnel(
        self, query: str, page_num: int
    ) -> Optional[List[Dict[str, Any]]]:
        logger.info(f"[MercadoLibre] Page {page_num}: Executing Strategy Funnel...")

        # The public search API (api.mercadolibre.com/sites/MCO/search) is not
        # tried: MercadoLibre closed it, and it now always answers 403.
        strategies = [
            ("curl_cffi", self._fetch_with_curl),
            ("browser", self._fetch_with_playwright),
        ]
        for name, fetch in strategies:
            logger.info(f"[MercadoLibre] Page {page_num}: -> [ATTEMPT] {name}")
            html = await fetch(query, page_num)
            if not html:
                if html == "":
                    self.failures.add(name, "empty response")
                continue
            products, is_valid = self._parse_html(html)
            if is_valid and products:
                logger.info(f"[MercadoLibre] Page {page_num}:    -> [SUCCESS] {name} found {len(products)} products.")
                # Only pages with products are cached, and a page that came
                # from the cache is not rewritten: that would renew its age.
                url = self._get_url(query, page_num)
                if self.cache.get(url) is None:
                    self.cache.set(url, html)
                return products
            if self.no_results:
                return []
            self.failures.add(name, "page loaded but no products were recognised")
            logger.warning(f"[MercadoLibre] Page {page_num}:    -> [RESULT] {name} FAILED. No products recognised.")

        logger.error(f"[MercadoLibre] Page {page_num}: All strategies FAILED.")
        return []

    async def _fetch_with_curl(self, query: str, page_num: int) -> Optional[str]:
        url = self._get_url(query, page_num)
        if (cached := self.cache.get(url)) is not None:
            return cached

        async def make_request() -> str:
            proxy_url = get_proxy_url("mercadolibre")
            try:
                # Only the language is overridden: other custom headers would
                # contradict the Chrome that curl_cffi is imitating.
                # Always verify TLS through a proxy: a third party carries it.
                async with CurlSession(
                    impersonate="chrome", verify=bool(proxy_url), proxy=proxy_url
                ) as session:
                    response = await session.get(
                        url, headers={"Accept-Language": "es-CO,es;q=0.9,en;q=0.8"}, timeout=30
                    )
            except Exception as exc:
                self.failures.add("curl_cffi", describe_error(exc))
                raise
            logger.info(f"HTTP Request: GET {url} \"{response.status_code}\"")
            reason = detect_mercadolibre_block(response.text, response.status_code, str(response.url))
            if reason:
                self.failures.add("curl_cffi", reason)
                raise RuntimeError(f"Blocked: {reason}")
            return response.text

        return await retry_with_backoff(make_request, max_retries=1)

    async def _fetch_with_playwright(  # pragma: no cover — real Playwright browser I/O
        self, query: str, page_num: int
    ) -> Optional[str]:
        url = self._get_url(query, page_num)
        logger.info(f"[MercadoLibre] Playwright navigating to: {url}")

        async def playwright_request() -> str:
            # New exit IP per attempt, same IP for everything the page loads.
            proxy = to_playwright_proxy(get_proxy_url("mercadolibre"))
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
                    **browser_context_options(browser.version, "es-CO")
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

                await pw_page.goto(url, timeout=60000, wait_until="domcontentloaded")
                # One long wait instead of networkidle plus fixed sleeps: the
                # page may reload itself before the results appear.
                try:
                    await pw_page.wait_for_selector(
                        "li.ui-search-layout__item, .poly-card", timeout=45000
                    )
                except PlaywrightTimeoutError:
                    html = await pw_page.content()
                    save_debug_html(html, "mercadolibre_playwright_no_results")
                    if self._shows_no_results(html):
                        return html
                    reason = detect_mercadolibre_block(html, 200, pw_page.url) or "no results appeared in 45s"
                    self.failures.add("browser", reason)
                    raise RuntimeError(reason) from None

                await asyncio.sleep(random.uniform(1, 2))
                return await pw_page.content()

        html = await retry_with_backoff(playwright_request, max_retries=1)
        if html is None and not any(r.startswith("browser") for r in self.failures.reasons):
            self.failures.add("browser", "could not load the page")
        return html

    @staticmethod
    def _shows_no_results(html: str) -> bool:
        return "No hay publicaciones que coincidan con tu búsqueda" in html

    def _parse_html(self, html: str) -> Tuple[List[Dict[str, Any]], bool]:
        tree = HTMLParser(html)
        script_tag = tree.css_first('script#___NEXT_DATA__') or tree.css_first('script#__NORDIC_RENDERING_CTX__')

        if script_tag and script_tag.text():
            try:
                # Extract the JSON string. For __NORDIC_RENDERING_CTX__, it's within _n.ctx.r = {...}
                # For ___NEXT_DATA__, it's directly JSON
                json_data_str = script_tag.text()
                if script_tag.tag == 'script' and script_tag.attributes.get('id') == '__NORDIC_RENDERING_CTX__':
                    # The script content is like '_n.ctx.r={...};_n.ctx.r.assets.manifest=new Map([...])'
                    # We only want the first JSON object after the assignment.
                    assignment_prefix = '_n.ctx.r='
                    start_idx_prefix = json_data_str.find(assignment_prefix)
                    if start_idx_prefix != -1:
                        json_data_str = json_data_str[start_idx_prefix + len(assignment_prefix):].strip()
                    else:
                        logger.error("[MercadoLibre] __NORDIC_RENDERING_CTX__ script content does not start with expected assignment.")

                # Use raw_decode so trailing JS (e.g. ';_n.ctx.r.assets.manifest=new Map(...)') is ignored.
                data, _ = json.JSONDecoder().raw_decode(json_data_str)
                
                # Navigate through the JSON structure to find the product results
                products_data_raw = []
                if 'appProps' in data and 'pageProps' in data['appProps'] and \
                   'initialState' in data['appProps']['pageProps'] and \
                   'results' in data['appProps']['pageProps']['initialState']:
                    products_data_raw = data['appProps']['pageProps']['initialState']['results']
                # Add other potential paths if necessary, e.g., for ___NEXT_DATA__
                elif 'props' in data and 'pageProps' in data['props'] and \
                     'initialState' in data['props']['pageProps'] and \
                     'results' in data['props']['pageProps']['initialState']:
                    products_data_raw = data['props']['pageProps']['initialState']['results']
                elif 'query' in data and 'results' in data['query']:
                    products_data_raw = data['query']['results']


                if not products_data_raw:
                    logger.warning("[MercadoLibre] PARSE: Could not find product data within JSON structure.")
                    save_debug_html(html, "mercadolibre_no_json_products")

                products = []
                for item_data in products_data_raw:
                    product_data_to_extract = item_data
                    if item_data.get('id') == 'POLYCARD' and 'polycard' in item_data:
                        product_data_to_extract = item_data['polycard']
                    
                    product = self._extract_product_from_json_data_item(product_data_to_extract)
                    if product:
                        products.append(product)

                logger.info(f"[MercadoLibre] PARSE: Successfully extracted {len(products)} products from JSON.")
                if products:
                    return products, True

            except json.JSONDecodeError as e:
                logger.error(f"[MercadoLibre] JSON Decode Error: {e}")
                save_debug_html(html, "mercadolibre_json_decode_error")

        # The embedded JSON is missing or changed shape: read the visible cards.
        if not self._is_valid_page(tree):
            save_debug_html(html, "mercadolibre_invalid_page")
            return [], False

        selectors = [
            "li.ui-search-layout__item",
            "div.ui-search-result__wrapper",
            ".poly-card",
            ".ui-search-results__item",
            "div.ui-search-layout__item",
            "article.ui-search-result",
            "div[data-item-id]",
            "div[id*='searchResults'] .ui-search-result"
        ]
        container = []
        for s in selectors:
            found = tree.css(s)
            if found:
                container.extend(found)
                break # Take the first successful selector's results

        if not container:
            logger.warning("[MercadoLibre] PARSE: Could not find product containers with any selector.")
            save_debug_html(html, "mercadolibre_no_containers")
            return [], False

        logger.info(f"[MercadoLibre] PARSE: Found {len(container)} product containers.")
        products = []
        for item in container:
            product = self._extract_product_info_from_html(item)
            if product:
                products.append(product)

        logger.info(f"[MercadoLibre] PARSE: Successfully extracted {len(products)} products.")
        return products, True

    def _is_valid_page(self, tree: HTMLParser) -> bool:
        logger.info("[MercadoLibre] Page Analysis: Validating page content...")

        # Check for JavaScript challenge page (bot protection)
        html_text = tree.html or ""
        body_text = tree.body.text() if tree.body else ""
        
        # DEBUG PRINTS
        # print(f"DEBUG: body_text.strip() length: {len(body_text.strip())}")
        # print(f"DEBUG: body_text.strip() content: {body_text.strip()[:200]}...") # Print first 200 chars
        
        if "verifyChallenge" in html_text or '<div class="spinner">' in html_text:
            logger.warning("[MercadoLibre] Page Analysis: JavaScript challenge page detected.")
            return False

        # Check for "no results" message, specifically for Playwright to avoid false positives with challenge pages
        if self._shows_no_results(html_text) and not any(m in html_text for m in _RESULT_MARKERS):
            self.no_results = True
            logger.warning("[MercadoLibre] Page Analysis: 'No results' page detected (specific check).")
            return False

        # Check if page has minimal content (likely a challenge or error page)
        if len(body_text.strip()) < 100:
            logger.warning("[MercadoLibre] Page Analysis: Page has minimal content, likely invalid.")
            return False

        logger.info("[MercadoLibre] Page Analysis: Page appears valid.")
        return True

    def _extract_product_info_from_html(self, item: Node) -> Optional[Dict[str, Any]]:
        title = None
        title_selectors = [
            "h3.poly-component__title-wrapper > a.poly-component__title",
            "img[title]", # Added to capture titles from img tags
            "h2.ui-search-item__title > a", # Added for legacy title structure
            "div.ui-search-item__title > a", # More general title link
        ]

        for selector in title_selectors:
            if "img[title]" in selector: # Check for img[title] specific processing
                img_node = item.css_first(selector)
                if img_node and img_node.attributes.get("title"):
                    title = img_node.attributes["title"].strip()
                    break
            else:
                title_node = item.css_first(selector)
                if title_node and title_node.text(strip=True):
                    title = title_node.text(strip=True)
                    break

        if not title:
            log_html_snippet(logger, "MercadoLibre", "title", item.html)
            return None

        url = None
        url_selectors = [
            "h3.poly-component__title-wrapper > a.poly-component__title",
            "a.ui-search-link", # Added for poly-card structure
            "h2.ui-search-item__title > a", # Added for legacy title structure
            "li > div > a", # More general link within a list item for simpler cases
        ]

        for selector in url_selectors:
            url_node = item.css_first(selector)
            if url_node and url_node.attributes.get("href"):
                url = url_node.attributes["href"]
                break

        price = None
        price_selectors = [
            "div.poly-component__price div.poly-price__current span.andes-money-amount__fraction",
            "div.poly-price span.andes-money-amount__fraction", # Added for poly-card price structure
            "div.ui-search-price span.andes-money-amount__fraction", # Added for legacy price structure
            "span.price-tag-fraction", # Added for a different legacy price structure
            "div.price", # General selector for div with class price
        ]

        for selector in price_selectors:
            price_node = item.css_first(selector)
            if price_node and price_node.text(strip=True):
                try:
                    price_text = price_node.text(strip=True).replace('.', '') # Clean up for Colombian pesos
                    # Remove currency symbols before converting to float
                    price_text = price_text.replace('$', '').replace('COP', '').strip()
                    price = float(price_text)
                    break
                except (ValueError, TypeError):
                    continue

        if price is None:
            log_html_snippet(logger, "MercadoLibre", "price", item.html)

        product_id = None
        if url:
            try:
                # Prioritize 'id' from the URL path if available
                id_match_path = re.search(r'(MCO-\d+)', url)
                if id_match_path:
                    product_id = id_match_path.group(1)
                else:
                    # Fallback to older ID extraction logic for other patterns
                    id_match = re.search(r'(MLA|MCO)([0-9]+)', url)
                    if id_match:
                        product_id = id_match.group(0)
                    else:
                        # Attempt to extract ID from URL parts if no specific pattern found
                        url_parts = url.split('/')
                        # Look for a part that looks like an ID (e.g., "MCO123456789" or "123456789")
                        # This is a heuristic and might need refinement
                        for part in reversed(url_parts): # Check from the end of the URL
                            if re.match(r'^(MLA|MCO)?\d{9,}$', part): # At least 9 digits, optionally prefixed
                                product_id = part
                                break
                            elif re.match(r'^[A-Z]{3}\d+$', part): # e.g. MCO123
                                product_id = part
                                break
            except (IndexError, AttributeError):  # pragma: no cover — url is always a str here; str.split/re never raise these
                log_html_snippet(logger, "MercadoLibre", "product_id", item.html)
        
        # If product_id is still None, try to get from the parent item's attributes
        if not product_id:
            data_id = item.attributes.get("data-item-id")
            if data_id:
                product_id = data_id
            
            # As a last resort, if title is available, generate a hash or use a placeholder
            if not product_id and title:
                # Not hash(): it changes on every restart.
                product_id = f"ML_GEN_{hashlib.sha1(title.encode()).hexdigest()[:16]}"


        currency = "$"
        currency_selectors = [
            "span.andes-money-amount__currency-symbol",
            ".andes-money-amount__currency-symbol",
            ".price-tag-symbol",
            ".poly-price__symbol",
            "div.price" # Added to capture currency symbol from text content if present
        ]

        for selector in currency_selectors:
            currency_node = item.css_first(selector)
            if currency_node and currency_node.text(strip=True):
                currency_text = currency_node.text(strip=True)
                if '$' in currency_text: # Simple check for common currency symbol
                    currency = '$'
                elif 'COP' in currency_text:
                    currency = 'COP'
                break

        is_ad = (
            "click1.mercadolibre" in (url or "") or
            "is-advertising" in (item.attributes.get("class") or "")
        )

        raw_product = {
            "id": product_id,
            "source": "MercadoLibre",
            "title": title,
            "url": url,
            "price": price,
            "currency": currency,
            "rating": None,
            "review_count": None,
            "is_ad": is_ad,
        }

        validated_product = validate_product_data(raw_product)
        return validated_product

    def _extract_product_from_json_data_item(self, item_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        product_id = None
        title = None
        url = None
        price = None
        currency = None

        # Expecting item_data to be the unwrapped 'polycard' content
        # It should contain 'metadata' and 'components' at its top level
        metadata = item_data.get('metadata', {})
        components = item_data.get('components', [])

        # Extract product_id and url from metadata
        product_id = metadata.get('id')
        url = metadata.get('url')

        # Extract title, price, and currency from components
        for component in components:
            component_type = component.get('type')
            if component_type == 'title':
                title_data = component.get('title', {})
                title = title_data.get('text')
            elif component_type == 'price':
                price_data = component.get('price', {})
                current_price_data = price_data.get('current_price', {})
                price_value = current_price_data.get('value')
                currency = current_price_data.get('currency')
                if price_value is not None:
                    try:
                        price = float(price_value)
                    except ValueError:
                        price = None
        
        # Check if the URL is relative and prepend base_url if necessary
        if url and url.startswith('/'):
            url = f"{self.base_url}{url}"
        elif url and not url.startswith(('http://', 'https://')):
            url = f"https://{url}"

        is_ad = "click1.mercadolibre" in (url or "")

        raw_product = {
            "id": product_id,
            "source": "MercadoLibre",
            "title": title,
            "url": url,
            "price": price,
            "currency": currency,
            "rating": None,
            "review_count": None,
            "is_ad": is_ad,
        }

        validated_product = validate_product_data(raw_product)
        return validated_product

    def _get_url(self, query: str, page_num: int) -> str:
        q = quote("-".join(query.split()), safe="-")
        if page_num == 1:
            return f"https://listado.mercadolibre.com.co/{q}"
        else:
            offset = (page_num - 1) * 50
            return f"https://listado.mercadolibre.com.co/{q}_Desde_{offset+1}"

    def _get_headers(self, is_mobile: bool = False) -> Dict[str, str]:
        return get_realistic_headers(is_mobile)

    def _deduplicate(self, products: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return list({p["id"]: p for p in products}.values())
