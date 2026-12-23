"""Abstract base scraper — shared retry logic, logging, and interface contract.

VISA and Mastercard scrapers inherit from this class,
ensuring consistent behavior for retry, backoff, browser profiles, and logging.
"""

from __future__ import annotations

import logging
import random
import time
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Any

from curl_cffi import requests as cf_requests

from ..config import settings
from ..models.rate import CurrencyRate
from .retry import (
    PermanentHTTPError,
    RateLimitError,
    check_http_status,
    retry_after_seconds,
    retry_delay,
)

logger = logging.getLogger(__name__)

# Rotate across engines/versions — CF bot detection is fingerprint-aware.
# From CI runners, VISA blocked chrome124 (0/4) and firefox135 (0/7) in every run between
# 2026-12-04 and 12-23, and safari17_0 since 12-21. The unversioned aliases follow curl_cffi's
# newest fingerprints, so upgrading the package refreshes them.
_IMPERSONATE_TARGETS = [
    "chrome136",
    "safari18_0",
    "chrome",
    "safari",
]


class CloudflareBlockedError(RateLimitError):
    """Raised when a Cloudflare challenge/block is detected."""


def _check_cloudflare(resp: Any) -> None:
    """Raise CloudflareBlockedError if the response looks like a CF block."""
    if resp.status_code not in (403, 429, 503):
        return
    # cf-ray alone also appears on ordinary origin errors and rate limits.
    is_cf = (
        resp.headers.get("cf-mitigated") == "challenge"
        or "just a moment" in resp.text.lower()
        or "cf-chl-" in resp.text.lower()
        or (
            resp.status_code == 403
            and ("cf-ray" in resp.headers or "cloudflare" in resp.text.lower())
        )
    )
    if is_cf:
        raise CloudflareBlockedError(
            f"Cloudflare block: HTTP {resp.status_code} "
            f"(cf-ray: {resp.headers.get('cf-ray', 'n/a')})",
            retry_after_seconds=retry_after_seconds(resp),
        )


class BatchFetchError(RuntimeError):
    """A failed batch with validated rates that can still be saved."""

    def __init__(self, cause: Exception, rates: dict[str, dict[str, float]]) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.rates = rates


class BaseScraper(ABC):
    """Base class for FX rate scrapers."""

    source_name: str  # "VISA", "Mastercard", "JCB"
    base_url: str
    referer: str

    def __init__(self) -> None:
        self._session: cf_requests.Session | None = None
        self._targets = random.sample(_IMPERSONATE_TARGETS, k=len(_IMPERSONATE_TARGETS))

    def _next_target(self) -> bool:
        """Drop the blocked fingerprint; False when no other one is left."""
        if len(self._targets) == 1:
            return False
        self._targets.pop(0)
        if self._session is not None:
            self._session.close()
        self._session = None
        return True

    @property
    def session(self) -> cf_requests.Session:
        if self._session is None:
            target = self._targets[0]
            logger.debug("[%s] impersonate=%s", self.source_name, target)
            self._session = cf_requests.Session(impersonate=target)
            self._session.headers.update(
                {
                    "accept": "application/json, text/plain, */*",
                    "accept-language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
                    "referer": self.referer,
                    "sec-fetch-dest": "empty",
                    "sec-fetch-mode": "cors",
                    "sec-fetch-site": "same-origin",
                }
            )
        return self._session

    # ── Abstract ───────────────────────────────────────────────────────────────

    @abstractmethod
    def _build_params(self, currency: str, date_str: str) -> dict[str, str]:
        """Build query parameters for a single currency request."""
        ...

    @abstractmethod
    def _parse_response(self, data: dict[str, Any]) -> dict[str, float]:
        """Extract {"rate": ..., "reverse": ...} from API response."""
        ...

    # ── Shared logic ───────────────────────────────────────────────────────────

    def fetch_one(
        self,
        currency: str,
        date_str: str,
    ) -> dict[str, float]:
        """Fetch a single currency pair with exponential backoff + full jitter."""
        max_retries = settings.scraper_max_retries

        for attempt in range(max_retries):
            resp = None
            try:
                params = self._build_params(currency, date_str)
                logger.info(
                    "[%s] GET %s | %s/TWD | params=%s",
                    self.source_name,
                    self.base_url,
                    currency,
                    params,
                )

                resp = self.session.get(
                    self.base_url,
                    params=params,
                    timeout=settings.scraper_timeout,
                )
                logger.info(
                    "[%s] %s/TWD | HTTP %d | %d bytes",
                    self.source_name,
                    currency,
                    resp.status_code,
                    len(resp.content),
                )
                _check_cloudflare(resp)
                check_http_status(resp)
                resp.raise_for_status()

                data = resp.json()
                logger.debug("[%s] %s/TWD | raw response: %s", self.source_name, currency, data)

                result = CurrencyRate(**self._parse_response(data)).model_dump()
                logger.info(
                    "[%s] %s/TWD | rate=%.10f reverse=%.6f",
                    self.source_name,
                    currency,
                    result["rate"],
                    result["reverse"],
                )
                return result

            except CloudflareBlockedError as exc:
                # Honour Retry-After; otherwise try other fingerprints before cooling down.
                if exc.retry_after_seconds or attempt == max_retries - 1 or not self._next_target():
                    raise
                logger.warning("[%s] %s — switching fingerprint", self.source_name, exc)
                time.sleep(random.uniform(settings.scraper_delay_min, settings.scraper_delay_max))
            except (PermanentHTTPError, ValueError, KeyError, TypeError):
                raise  # Client errors and invalid payloads need a later run or a fix.
            except Exception as exc:
                if attempt == max_retries - 1:
                    if resp is not None and resp.status_code == 429:
                        raise RateLimitError(
                            "HTTP 429: retry budget exhausted",
                            retry_after_seconds=retry_after_seconds(resp),
                        ) from exc
                    logger.error(
                        "[%s] %s/TWD | FAILED after %d attempts: %s",
                        self.source_name,
                        currency,
                        max_retries,
                        exc,
                    )
                    raise RuntimeError(
                        f"[{self.source_name}] Failed to fetch {currency}/TWD "
                        f"after {max_retries} attempts"
                    ) from exc

                sleep = retry_delay(attempt, resp)
                logger.warning(
                    "[%s] %s/TWD | attempt %d/%d failed: %s — retry in %.1fs",
                    self.source_name,
                    currency,
                    attempt + 1,
                    max_retries,
                    exc,
                    sleep,
                )
                # Fresh connection; only a block switches the fingerprint
                if self._session is not None:
                    self._session.close()
                self._session = None
                time.sleep(sleep)

        raise RuntimeError("Unreachable")

    def fetch_all(
        self,
        date: datetime | None = None,
        currencies: list[str] | None = None,
    ) -> dict[str, dict[str, float]]:
        """Fetch rates for multiple currencies.

        Returns: {"USD": {"rate": 31.547, "reverse": 0.0317}, ...}
        """
        if date is None:
            date = datetime.now(UTC)
        if currencies is None:
            currencies = settings.currencies

        date_str = date.strftime("%m/%d/%Y")
        logger.info(
            "[%s] Starting batch fetch | date=%s | currencies=%s",
            self.source_name,
            date_str,
            currencies,
        )

        result: dict[str, dict[str, float]] = {}
        for index, currency in enumerate(currencies):
            try:
                result[currency] = self.fetch_one(currency, date_str)
            except Exception as exc:
                raise BatchFetchError(exc, result) from exc
            if index < len(currencies) - 1:
                time.sleep(random.uniform(settings.scraper_delay_min, settings.scraper_delay_max))

        logger.info("[%s] Batch complete | %d currencies fetched", self.source_name, len(result))
        return result
