"""Operator-approved structured source relationships; never implicit authorization."""
import json
import os
from urllib.parse import urlsplit

from fats_news.brain.store import site_key
from fats_news.discovery.homepage import discover_robots
from fats_news.parsers.registry import normalize_url

MAX_FEDERATED_ROOTS = 32


def validate_external_roots(publisher, roots):
    if not isinstance(roots, (list, tuple)) or len(roots) > MAX_FEDERATED_ROOTS:
        raise ValueError("Expected at most 32 explicitly approved source URLs")
    origin = site_key(publisher)
    result = []
    for value in roots:
        if not isinstance(value, str) or len(value) > 4096:
            raise ValueError("Invalid external source URL")
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.port not in (None, 443)
            or not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.fragment or site_key(value) == origin
            or (parsed.path in ("", "/") and not parsed.query)):
            raise ValueError("External sources require explicit HTTPS endpoints on another origin")
        url = normalize_url(value, origin)
        if not url:
            raise ValueError("Invalid external source URL")
        result.append(url)
    return tuple(sorted(set(result)))


def configured_external_roots(publisher, requested):
    # No approval is implicit in HTML/robots advertisements or an old profile.
    mapping = json.loads(os.getenv("FAST_NEWS_AUTHORIZED_SOURCES", "{}"))
    if not isinstance(mapping, dict):
        raise ValueError("FAST_NEWS_AUTHORIZED_SOURCES must be a JSON object")
    # Match exact origin, not suffix or registrable-domain heuristics.
    entries = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or site_key(key) != key:
            raise ValueError("Publisher keys must be canonical origins ending in /")
        entries[key] = validate_external_roots(key, value)
    roots = entries.get(publisher, entries.get(requested, ()))
    # An alias may have become the same origin as a configured endpoint.
    return validate_external_roots(publisher, roots)


async def authorize_external_sources(client, policy, roots):
    if not policy.allowed or client.access_blocked(policy.root_url) or client.resource_limited:
        return
    policies = {}
    accepted = []
    rejected_origins = set()
    for url in roots:
        if client.resource_limited:
            break
        origin = site_key(url)
        if origin not in policies:
            policies[origin] = await discover_robots(client, origin, exact_origin=True)
        external = policies[origin]
        # A canonical change is NOT permission to fetch another host.
        if external.root_url != origin or not external.permits(url):
            policy.federation_failed = True
            rejected_origins.add(origin)
            policy.errors.append(f"{url}: authorized source robots policy unavailable or restricted")
            policy.errors.extend(f"{origin}: {error}" for error in external.errors)
            continue
        policy.external_policies[origin] = external
        accepted.append(url)
    # A partial approval set on an origin must not revive a learned child
    # that was reached through a now-disallowed root on that same origin.
    for origin in rejected_origins:
        policy.external_policies.pop(origin, None)
    policy.authorized_source_roots = tuple(url for url in accepted if site_key(url) not in rejected_origins)
