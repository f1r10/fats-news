import asyncio
import time
import math
import ipaddress
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from dataclasses import dataclass
from collections import defaultdict
from collections.abc import Callable
from contextvars import ContextVar
from contextlib import contextmanager

import httpx

from fats_news.core.models import ScanMetrics
from fats_news.core.cooldown_store import CooldownStore, state_path
from fats_news.core.public_transport import PublicHTTPTransport, public_ip


class AccessDeniedBurst(Exception):
    """Repeated resource denials stopped this host for the current scan."""


class AccessChallenge(Exception):
    """An access challenge is not a valid content response."""


class HostCooldown(Exception):
    """No request was sent because an earlier response requested a pause."""


_REAL_COOLDOWNS = {}


def cooldown_key(url):
    host = httpx.URL(url).host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def retry_after_seconds(value, *, default=60.0):
    if value is not None:
        value = value.strip()
        try:
            if value.isascii() and value.isdecimal():
                delay = float(value)
                if math.isfinite(delay):
                    return max(1.0, delay)
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(1.0, (date - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    return default


def remaining_cooldown(url, state=None):
    state = _REAL_COOLDOWNS if state is None else state
    now = time.monotonic()
    for key in tuple(state):
        if state[key] <= now:
            state.pop(key, None)
    return max(0.0, state.get(cooldown_key(url), now) - now)


class ServerFailureBurst(Exception):
    """Repeated 5xx responses stopped new requests to this host."""


class ResponseTooLarge(Exception):
    """Response exceeded the configured size limit."""


class RedirectLimitExceeded(Exception):
    """Too many HTTP redirects."""


class SourceExpansionDeferred(Exception):
    """A discretionary archive was stopped to preserve shared scan headroom."""


class ScanResourceLimit(Exception):
    """The shared scan budget was exhausted."""


@dataclass(slots=True)
class HTTPResponse:
    url: str
    status_code: int
    headers: httpx.Headers
    content: bytes
    duration_ms: float = 0.0

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300


class HTTPClient:

    GLOBAL_CONCURRENCY = 30
    PER_HOST_CONCURRENCY = 3

    TIMEOUT = 12.0
    CONNECT_TIMEOUT = 5.0

    MAX_REDIRECTS = 5
    MAX_RESPONSE_BYTES = 50 * 1024 * 1024

    RETRY_STATUSES = {502, 503, 504}
    REDIRECT_STATUSES = {301, 302, 303, 307, 308}

    HEADERS = {
        "User-Agent": (
            "FastNews/0.1 "
            "(Public News Discovery)"
        ),
        "Accept": (
            "text/html,application/xhtml+xml,"
            "application/xml,application/rss+xml,"
            "application/atom+xml,application/json,"
            "text/xml,*/*;q=0.8"
        ),
    }

    def __init__(
        self,
        *,
        metrics: ScanMetrics | None = None,
        global_concurrency: int = GLOBAL_CONCURRENCY,
        per_host_concurrency: int = PER_HOST_CONCURRENCY,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        retries: int = 1,
        retry_delay: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
        max_requests: int = 500,
        max_total_bytes: int = 100 * 1024 * 1024,
        max_elapsed_seconds: float = 120.0,
        max_source_documents: int = 150,
    ):

        if global_concurrency < 1:
            raise ValueError("Invalid global concurrency")

        if per_host_concurrency < 1:
            raise ValueError("Invalid per-host concurrency")

        if max_response_bytes < 1:
            raise ValueError("Invalid response size limit")

        if retries < 0 or retry_delay < 0:
            raise ValueError("Invalid retry configuration")
        if (not math.isfinite(max_elapsed_seconds) or
            min(max_requests, max_total_bytes, max_elapsed_seconds, max_source_documents) <= 0):
            raise ValueError("Invalid scan resource budget")

        self.metrics = (
            metrics if metrics is not None
            else ScanMetrics()
        )

        self.max_response_bytes = max_response_bytes
        self.retries = retries
        self.retry_delay = retry_delay
        self.max_requests = max_requests
        self.max_total_bytes = max_total_bytes
        self.max_source_documents = max_source_documents
        self.source_documents = 0
        self.article_request_budget = None
        self.source_snapshot_cache = None
        self._conditional_headers = ContextVar("conditional_source_headers",default=None)
        self._archive_ceiling = ContextVar("archive_ceiling", default=None)
        self._archive_request_ceiling = ContextVar("archive_request_ceiling",default=None)
        self.deadline = time.monotonic() + max_elapsed_seconds
        self.resource_limited = False
        # Mock transports are isolated from live traffic and other tests.
        self._cooldowns = _REAL_COOLDOWNS if transport is None else {}
        self._limited_hosts = set()
        self._challenged_hosts = set()
        self._denied_hosts = set()
        self._denied_resources = defaultdict(set)
        self.access_denial_seen = False
        self.server_failure_seen = False
        self._server_failed_hosts = set()
        self._server_failed_paths = defaultdict(set)
        # Mock transports never read or write live transport state.
        self._cooldown_store = CooldownStore(state_path()) if transport is None else None

        self._global_sem = asyncio.Semaphore(
            global_concurrency
        )

        self._host_semaphores = defaultdict(
            lambda: asyncio.Semaphore(
                per_host_concurrency
            )
        )

        self._client = httpx.AsyncClient(
            headers=self.HEADERS,
            timeout=httpx.Timeout(
                self.TIMEOUT,
                connect=self.CONNECT_TIMEOUT,
            ),
            limits=httpx.Limits(
                max_connections=global_concurrency,
                max_keepalive_connections=global_concurrency,
                keepalive_expiry=30.0,
            ),
            follow_redirects=False,
            verify=True,
            transport=transport if transport is not None else PublicHTTPTransport(max_connections=global_concurrency),
            trust_env=False,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    async def close(self):
        await self._client.aclose()

    @staticmethod
    def validate_url(url: str | httpx.URL) -> httpx.URL:
        parsed = httpx.URL(url)

        if parsed.scheme not in ("http", "https"):
            raise ValueError(
                f"Unsupported URL scheme: {parsed.scheme}"
            )

        if not parsed.host:
            raise ValueError("URL hostname is missing")

        if parsed.username or parsed.password:
            raise ValueError("URL credentials are not allowed")

        host = parsed.host.rstrip(".").lower()
        if host == "localhost" or host.endswith(".localhost"):
            raise ValueError("Local network URL is not allowed")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not public_ip(str(address)):
                raise ValueError("Non-public IP address is not allowed")

        return parsed.copy_with(fragment=None)

    def cooldown_remaining(self, url):
        local = remaining_cooldown(url, self._cooldowns)
        if self._cooldown_store is None:
            return local
        return max(local, self._cooldown_store.remaining(cooldown_key(url)))

    def rate_limited(self, url):
        key = cooldown_key(url)
        if self.cooldown_remaining(url) > 0:
            self._limited_hosts.add(key)
        return key in self._limited_hosts

    def challenge_blocked(self, url):
        return cooldown_key(url) in self._challenged_hosts

    def denied_burst(self, url):
        return cooldown_key(url) in self._denied_hosts

    def access_blocked(self, url):
        return self.challenge_blocked(url) or self.denied_burst(url)

    def server_blocked(self, url):
        return cooldown_key(url) in self._server_failed_hosts

    def _check_cooldown(self, url):
        if self.server_blocked(url):
            raise ServerFailureBurst("Repeated HTTP 5xx; server unavailable for this scan")
        if self.denied_burst(url):
            raise AccessDeniedBurst("Repeated HTTP 403; access stopped for this scan")
        if self.challenge_blocked(url):
            raise AccessChallenge("Access challenge; no additional request sent")
        if self.rate_limited(url):
            remaining = self.cooldown_remaining(url)
            raise HostCooldown(
                f"Rate limited: {cooldown_key(url)}; scan stopped; retry after {math.ceil(remaining)}s"
            )

    @contextmanager
    def discretionary_archive(self, enabled, *, reserve_requests=0):
        # Per-task scope: never impose this ceiling on an independent feed
        # fetched concurrently. All tasks still obey the hard shared limits.
        cap = int(self.max_total_bytes * .75) if enabled and self.max_total_bytes >= 4 * 1024 * 1024 else None
        token = self._archive_ceiling.set(cap)
        request_cap=max(0,self.max_requests-reserve_requests) if enabled and reserve_requests else None
        request_token=self._archive_request_ceiling.set(request_cap)
        try:
            yield
        finally:
            self._archive_ceiling.reset(token)
            self._archive_request_ceiling.reset(request_token)

    def _check_archive_ceiling(self):
        cap = self._archive_ceiling.get()
        if cap is not None and self.metrics.downloaded_bytes >= cap:
            raise SourceExpansionDeferred("Discretionary archive byte ceiling reached; coverage is provisional")

    def _check_budget(self):
        if (self.resource_limited or self.metrics.http_requests >= self.max_requests
            or self.metrics.downloaded_bytes >= self.max_total_bytes
            or time.monotonic() >= self.deadline):
            self.resource_limited = True
            raise ScanResourceLimit("Shared scan resource budget exhausted")
        self._check_archive_ceiling()
        request_cap=self._archive_request_ceiling.get()
        if request_cap is not None and self.metrics.http_requests>=request_cap:
            raise SourceExpansionDeferred("Inventory request reserve reached; source not checked")

    def decoded_document_budget(self):
        """Remaining budget for an additionally compressed source body."""
        cap = self._archive_ceiling.get()
        limit = self.max_total_bytes if cap is None else min(cap, self.max_total_bytes)
        return max(0, limit - self.metrics.downloaded_bytes)

    def account_decoded_document(self, count):
        self.metrics.downloaded_bytes += count
        if self.metrics.downloaded_bytes > self.max_total_bytes:
            self.resource_limited = True
            raise ScanResourceLimit("Shared decoded document budget exhausted")
        self._check_archive_ceiling()

    def reserve_sources(self, count: int) -> int:
        available = max(0, self.max_source_documents - self.source_documents)
        selected = min(count, available)
        self.source_documents += selected
        if selected == 0:
            self.resource_limited = True
        return selected

    async def _request_once(
        self,
        url: httpx.URL,
    ) -> HTTPResponse:

        self._check_cooldown(url)
        host_sem = self._host_semaphores[cooldown_key(url)]

        # Domen limiti əvvəl tətbiq olunur.
        # Bir domen digər domenlərin qlobal slotlarını tutmur.
        async with host_sem:
            async with self._global_sem:

                # Check again after the semaphores: queued work must not
                # start after a sibling request has received 429.
                self._check_cooldown(url)
                self._check_budget()
                self.metrics.http_requests += 1

                async with self._client.stream(
                    "GET",
                    url,
                    headers=self._conditional_headers.get(),
                ) as response:

                    headers = httpx.Headers(
                        response.headers
                    )

                    if headers.get("cf-mitigated", "").strip().lower() == "challenge":
                        self._challenged_hosts.add(cooldown_key(url))
                        raise AccessChallenge(f"Cloudflare access challenge: HTTP {response.status_code}")

                    # A single 403 may refer to only one resource. Stop
                    # a denial storm after three distinct denied paths.
                    if response.status_code in (401, 403):
                        self.access_denial_seen = True
                    if response.status_code == 403:
                        key = cooldown_key(url)
                        denied = self._denied_resources[key]
                        denied.add(url.path)
                        if len(denied) >= 3:
                            self._denied_hosts.add(key)

                    if 500 <= response.status_code <= 599 and not headers.get("retry-after"):
                        key = cooldown_key(url)
                        failures = self._server_failed_paths[key]
                        failures.add(url.path)
                        if len(failures) >= 3:
                            self._server_failed_hosts.add(key)
                            self.server_failure_seen = True

                    if response.status_code == 429 or (
                        response.status_code == 503 and headers.get("retry-after")
                    ):
                        key = cooldown_key(url)
                        self._limited_hosts.add(key)
                        delay = retry_after_seconds(headers.get("retry-after"))
                        deadline = time.monotonic() + delay
                        self._cooldowns[key] = max(
                            self._cooldowns.get(key, 0), deadline
                        )
                        if self._cooldown_store is not None:
                            self._cooldown_store.record(key, delay)

                    if (
                        response.status_code
                        in self.REDIRECT_STATUSES
                        and headers.get("location")
                    ):
                        return HTTPResponse(
                            url=str(response.url),
                            status_code=response.status_code,
                            headers=headers,
                            content=b"",
                        )

                    body = bytearray()

                    async for chunk in response.aiter_bytes(
                        chunk_size=65536
                    ):

                        self.metrics.downloaded_bytes += len(
                            chunk
                        )

                        if self.metrics.downloaded_bytes > self.max_total_bytes:
                            self.resource_limited = True
                            raise ScanResourceLimit("Shared decoded byte budget exhausted")
                        self._check_archive_ceiling()
                        if time.monotonic() >= self.deadline:
                            self.resource_limited = True
                            raise ScanResourceLimit("Shared scan time budget exhausted")

                        if (
                            len(body) + len(chunk)
                            > self.max_response_bytes
                        ):
                            raise ResponseTooLarge(
                                f"Response exceeds "
                                f"{self.max_response_bytes} bytes"
                            )

                        body.extend(chunk)

                    return HTTPResponse(
                        url=str(response.url),
                        status_code=response.status_code,
                        headers=headers,
                        content=bytes(body),
                    )

    async def _request_with_retry(
        self,
        url: httpx.URL,
    ) -> HTTPResponse:

        for attempt in range(self.retries + 1):

            try:
                response = await self._request_once(url)

            except (
                httpx.TimeoutException,
                httpx.NetworkError,
            ):
                if attempt >= self.retries:
                    raise

            else:
                # 429 və Retry-After olan cavablara dərhal
                # təkrar sorğu göndərilmir.
                if response.status_code == 429:
                    return response

                if response.headers.get("retry-after"):
                    return response

                if (
                    response.status_code
                    not in self.RETRY_STATUSES
                ):
                    return response

                if attempt >= self.retries:
                    return response

            await asyncio.sleep(
                self.retry_delay * (2 ** attempt)
            )

        raise RuntimeError("Unexpected retry state")

    async def get(
        self,
        url: str,
        *,
        url_guard: Callable[[str], bool] | None = None,
        secure_source_redirect: bool = False,
        conditional_headers: dict[str,str] | None = None,
    ) -> HTTPResponse:

        started = time.perf_counter()
        current_url = self.validate_url(url)

        for redirect_count in range(
            self.MAX_REDIRECTS + 1
        ):

            if secure_source_redirect and current_url.scheme != "https":
                raise ValueError(f"URL blocked by access policy: {current_url}")
            if url_guard is not None:
                if not url_guard(str(current_url)):
                    raise ValueError(
                        f'URL blocked by access policy: {current_url}'
                    )

            self._check_budget()
            try:
                async with asyncio.timeout(max(0.001, self.deadline - time.monotonic())):
                    # Validators belong to the exact requested resource.
                    # Never forward them to a redirect destination.
                    token=self._conditional_headers.set(
                        conditional_headers if redirect_count==0 else None)
                    try:
                        response = await self._request_with_retry(current_url)
                    finally:
                        self._conditional_headers.reset(token)
            except TimeoutError as exc:
                self.resource_limited = True
                raise ScanResourceLimit("Shared scan time budget exhausted") from exc

            location = response.headers.get("location")

            if (
                response.status_code
                in self.REDIRECT_STATUSES
                and location
            ):

                if redirect_count >= self.MAX_REDIRECTS:
                    raise RedirectLimitExceeded(
                        f"Too many redirects: {url}"
                    )

                destination = self.validate_url(current_url.join(location))
                if (secure_source_redirect and url_guard is not None
                    and current_url.scheme == "https" and current_url.port in (None, 443)
                    and destination.scheme == "http" and destination.port in (None, 80)
                    and destination.host == current_url.host):
                    secure = destination.copy_with(scheme="https", port=None)
                    # This is a separate HTTPS candidate, not permission to
                    # fetch HTTP or an arbitrary host. Keep the robots guard.
                    if secure != current_url and url_guard(str(secure)):
                        destination = secure
                current_url = destination

                continue

            response.duration_ms = (
                time.perf_counter() - started
            ) * 1000

            return response

        raise RedirectLimitExceeded(url)
