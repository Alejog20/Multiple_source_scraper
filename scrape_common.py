"""scrape_common.py — Pieces shared by both store scrapers."""

from typing import Any


class ScrapeFailed(Exception):
    """Every strategy failed, as opposed to a search that has no results.

    execute_scrape() turns this into a user-visible error, so a blocked store
    is never reported as "0 products found".
    """


class FailureLog:
    """Collects why each strategy failed, for the final error message."""

    def __init__(self) -> None:
        self.reasons: list[str] = []

    def add(self, strategy: str, reason: str) -> None:
        entry = f"{strategy}: {reason}"
        if entry not in self.reasons:
            self.reasons.append(entry)

    def summary(self) -> str:
        return "; ".join(self.reasons)


def browser_context_options(browser_version: str, locale: str) -> dict[str, Any]:
    """Context options whose User-Agent matches the browser actually running.

    A random Firefox or Safari User-Agent on Chromium contradicts everything
    else the browser reports. Accept and Accept-Encoding are left to Chromium
    too: overriding them changes every request, including scripts and XHR.
    """
    major = browser_version.split(".")[0]
    return {
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        ),
        "viewport": {"width": 1366, "height": 768},
        "locale": locale,
        # Overriding the User-Agent alone leaves "HeadlessChrome" in this header.
        "extra_http_headers": {
            "sec-ch-ua": f'"Chromium";v="{major}", "Google Chrome";v="{major}", "Not/A)Brand";v="8"',
        },
    }


def describe_error(exc: Exception) -> str:
    """Short reason for a failed request. Never includes the message itself,
    which can hold a URL."""
    if "407" in str(exc):
        return "proxy refused the login or has no traffic left (407)"
    return type(exc).__name__
