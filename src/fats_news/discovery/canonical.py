import json
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from fats_news.core.client import HTTPClient, HTTPResponse


DEFAULT_PORTS = {
    "http": 80,
    "https": 443,
}


def origin_parts(url: str) -> tuple[str, str, int]:

    parsed = urlsplit(url)

    scheme = parsed.scheme.lower()

    if scheme not in DEFAULT_PORTS:
        raise ValueError("Unsupported URL scheme")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL credentials are forbidden")

    host = parsed.hostname

    if not host:
        raise ValueError("Missing hostname")

    port = parsed.port or DEFAULT_PORTS[scheme]

    return scheme, host.lower(), port


def canonical_root(url: str) -> str:

    scheme, host, port = origin_parts(url)

    if ":" in host:
        host = f"[{host}]"

    if port != DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"

    return f"{scheme}://{host}/"


def www_related(first: str, second: str) -> bool:

    if first == second:
        return True

    if first.startswith("www."):
        return first[4:] == second

    if second.startswith("www."):
        return second[4:] == first

    return False


def canonical_redirect_allowed(
    original: str,
    destination: str,
) -> bool:
    """
    Allow same-origin redirects and narrowly scoped
    canonical hostname aliases.

    Never allow arbitrary sibling domains.
    """

    try:

        source_scheme, source_host, source_port = (
            origin_parts(original)
        )

        target_scheme, target_host, target_port = (
            origin_parts(destination)
        )

    except (ValueError, TypeError):
        return False

    if (
        source_scheme == "https"
        and target_scheme == "http"
    ):
        return False

    if (
        source_scheme,
        source_host,
        source_port,
    ) == (
        target_scheme,
        target_host,
        target_port,
    ):
        return True

    if not www_related(
        source_host,
        target_host,
    ):
        return False

    # Canonical aliases may only use standard ports.
    if source_port != DEFAULT_PORTS[source_scheme]:
        return False

    if target_port != DEFAULT_PORTS[target_scheme]:
        return False

    return True


@dataclass(slots=True)
class CanonicalRobotsProbe:

    requested_origin: str

    canonical_origin: str

    response: HTTPResponse

    @property
    def changed(self) -> bool:

        return (
            self.requested_origin
            != self.canonical_origin
        )


async def resolve_robots_origin(
    client: HTTPClient,
    target_url: str,
    *,
    exact_origin: bool = False,
) -> CanonicalRobotsProbe:
    """
    Resolve canonical origin through a real robots.txt
    redirect chain.

    Return the fetched response so the discovery layer
    can reuse it instead of downloading robots twice.
    """

    original = canonical_root(target_url)

    robots_url = original + "robots.txt"

    seen_https = original.startswith("https://")
    external_seen = False
    trusted = json.loads(os.getenv("FAST_NEWS_ROBOTS_REDIRECTS", "{}"))
    if not isinstance(trusted, dict):
        raise ValueError("FAST_NEWS_ROBOTS_REDIRECTS must be a JSON object")

    def trusted_robots(url):
        try:
            parsed = urlsplit(url)
            return (
                parsed.scheme == "https" and parsed.port in (None, 443)
                and parsed.path == "/robots.txt" and not parsed.query and not parsed.fragment
                and canonical_root(url) == trusted.get(original)
            )
        except (TypeError, ValueError):
            return False

    def guard(destination: str) -> bool:

        nonlocal seen_https, external_seen
        if exact_origin and canonical_root(destination) != original:
            return False
        if not canonical_redirect_allowed(original, destination):
            if not trusted_robots(destination):
                return False
            external_seen = True

        parsed = urlsplit(destination)

        if seen_https and parsed.scheme == "http":
            return False

        # Cross-origin permission is restricted to
        # the canonical robots endpoint.
        if canonical_root(destination) != original:

            if (
                parsed.path != "/robots.txt"
                or parsed.query
                or parsed.fragment
            ):
                return False

        if parsed.scheme == "https":
            seen_https = True

        return True

    response = await client.get(
        robots_url,
        url_guard=guard,
    )

    resolved = original if external_seen else canonical_root(response.url)

    if not canonical_redirect_allowed(
        original,
        resolved,
    ):
        raise ValueError(
            "Unexpected canonical destination"
        )

    return CanonicalRobotsProbe(
        requested_origin=original,
        canonical_origin=resolved,
        response=response,
    )
