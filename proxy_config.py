"""proxy_config.py — Per-platform outbound proxy settings.

Each platform has its own environment variable, so traffic (billed per GB)
only goes through the proxy where it is needed. An empty variable means a
direct connection. Telegram and the heartbeat never use these proxies.

Values are read on every call rather than at import time because bot.py
runs load_dotenv() after importing the scrapers. Error and log messages
never include the URL: it contains the proxy password.
"""

import os
import secrets
from typing import Optional
from urllib.parse import quote, unquote, urlsplit

PROXY_ENV_VARS: dict[str, str] = {
    "amazon": "HTTPS_PROXY_AMAZON",
    "mercadolibre": "HTTPS_PROXY_MERCADOLIBRE",
}

DATAIMPULSE_HOST = "gw.dataimpulse.com"
BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})


def _with_session(username: str) -> str:
    """Add a random DataImpulse session id, so all connections made with this
    username share one exit IP. Kept as-is if the user pinned a session."""
    if "sessid." in username:
        return username
    separator = ";" if "__" in username else "__"
    return f"{username}{separator}sessid.{secrets.token_hex(6)}"


def get_proxy_url(platform: str) -> Optional[str]:
    """Return the proxy URL for *platform*, or None for a direct connection.

    For DataImpulse, every call returns a new session (a new exit IP); reuse
    the returned value to keep the same IP.

    Raises:
        ValueError: the variable is set but is not a usable proxy URL. Failing
            beats silently scraping from the server's own IP.
    """
    env_var = PROXY_ENV_VARS[platform]
    raw = os.getenv(env_var, "").strip()
    if not raw:
        return None

    try:
        parts = urlsplit(raw)
        host, port = parts.hostname, parts.port
    except ValueError:
        host = port = None
    if not host or not port or parts.scheme != "http":
        raise ValueError(
            f"{env_var} must look like http://user:password@host:port "
            "(percent-encode special characters in the password)"
        )
    if not parts.username:
        return f"http://{host}:{port}"

    username = unquote(parts.username)
    if host == DATAIMPULSE_HOST:
        username = _with_session(username)
    password = unquote(parts.password or "")
    return f"http://{quote(username, safe='')}:{quote(password, safe='')}@{host}:{port}"


def to_playwright_proxy(proxy_url: Optional[str]) -> Optional[dict[str, str]]:
    """Convert a proxy URL to Playwright's format (it ignores inline credentials)."""
    if proxy_url is None:
        return None
    parts = urlsplit(proxy_url)
    proxy = {"server": f"http://{parts.hostname}:{parts.port}"}
    if parts.username:
        proxy["username"] = unquote(parts.username)
        proxy["password"] = unquote(parts.password or "")
    return proxy


def describe_proxies() -> str:
    """Credential-free summary for logs. Raises ValueError on a bad setting."""
    summary = []
    for platform in PROXY_ENV_VARS:
        url = get_proxy_url(platform)
        summary.append(f"{platform}={urlsplit(url).hostname if url else 'direct'}")
    return ", ".join(summary)


async def block_heavy_resources(context) -> None:
    """Skip images, media and fonts in a Playwright context to save paid traffic."""

    async def handle(route) -> None:
        if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
            await route.abort()
        else:
            await route.continue_()

    await context.route("**/*", handle)
