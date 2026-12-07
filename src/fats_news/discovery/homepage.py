import re

from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit, parse_qs, urlencode
from urllib.robotparser import RobotFileParser

from lxml import html

from fats_news.core.client import HTTPClient

from fats_news.discovery.canonical import (
    canonical_root,
    canonical_redirect_allowed,
    resolve_robots_origin,
)
from fats_news.parsers.registry import normalize_url


USER_AGENT = "FastNews"

FEED_TYPES = {
    "application/rss+xml",
    "application/atom+xml",
    "application/feed+json",
    # Explicit alternate links may advertise a custom article collection.
    "application/json",
    "application/vnd.api+json",
}

COMMON_SOURCE_PATHS = (
    "/sitemap.xml",
    "/sitemap_index.xml",
    "/news-sitemap.xml",
    "/rss.xml",
    "/feed/",
)


def origin_key(url: str) -> tuple[str, str, int]:

    parsed = urlsplit(url)

    if parsed.scheme not in ("http", "https"):
        raise ValueError("Invalid URL scheme")

    if not parsed.hostname:
        raise ValueError("Missing hostname")

    if parsed.username or parsed.password:
        raise ValueError("URL credentials are not allowed")

    port = parsed.port

    if port is None:
        port = 443 if parsed.scheme == "https" else 80

    return (
        parsed.scheme.lower(),
        parsed.hostname.lower(),
        port,
    )


def site_root(url: str) -> str:

    origin_key(url)

    parsed = urlsplit(url)

    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            "/",
            "",
            "",
        )
    )


@dataclass(slots=True)
class AccessPolicy:

    root_url: str

    robots: RobotFileParser | None = None

    allowed: bool = False

    sitemap_urls: list[str] = field(
        default_factory=list
    )

    errors: list[str] = field(
        default_factory=list
    )

    canonical_source_urls: list[str] = field(default_factory=list)
    external_policies: dict[str, "AccessPolicy"] = field(default_factory=dict)
    authorized_source_roots: tuple[str, ...] = ()
    federation_failed: bool = False
    external_source_hints: list[str] = field(default_factory=list)
    robots_fingerprint: str | None = None

    def record_external_hint(self, url: str) -> None:
        # Hints are diagnostics only: never fetch an unapproved origin.
        try:
            parsed = urlsplit(url)
            if (not self.in_scope(url) and parsed.scheme == "https"
                and parsed.hostname and parsed.port in (None, 443)
                and parsed.username is None and parsed.password is None
                and not parsed.fragment and len(url) <= 4096
                and url not in self.external_source_hints
                and len(self.external_source_hints) < 32):
                self.external_source_hints.append(url)
        except ValueError:
            pass

    def source_permits(self, url: str) -> bool:
        if self.permits(url):
            return True
        if not self.allowed or self.in_scope(url):
            return False
        try:
            other = self.external_policies.get(canonical_root(url))
            return other is not None and other.permits(url)
        except ValueError:
            return False

    def source_guard(self, original: str):
        # A source redirect must stay on that source's own exact origin.
        origin = origin_key(original)
        def guard(destination: str) -> bool:
            try:
                return origin_key(destination) == origin and self.source_permits(destination)
            except ValueError:
                return False
        return guard

    def in_scope(self, url: str) -> bool:

        try:
            return origin_key(url) == origin_key(
                self.root_url
            )

        except ValueError:
            return False

    def permits(self, url: str) -> bool:

        if not self.allowed:
            return False

        if not self.in_scope(url):
            return False

        if self.robots is None:
            return True

        return self.robots.can_fetch(
            USER_AGENT,
            url,
        )


@dataclass(slots=True)
class HomepageDiscovery:

    homepage_url: str
    final_url: str
    policy: AccessPolicy

    feed_urls: list[str] = field(
        default_factory=list
    )

    sitemap_urls: list[str] = field(
        default_factory=list
    )

    candidate_urls: list[str] = field(
        default_factory=list
    )

    errors: list[str] = field(
        default_factory=list
    )

    listing_urls: list[str] = field(default_factory=list)


def unique_urls(urls) -> list[str]:

    return list(dict.fromkeys(urls))


async def discover_robots(
    client: HTTPClient,
    target_url: str,
    *,
    exact_origin: bool = False,
) -> AccessPolicy:

    root = site_root(target_url)

    policy = AccessPolicy(root_url=root)

    try:
        probe = await resolve_robots_origin(
            client,
            root,
            exact_origin=exact_origin,
        )

        response = probe.response
        from hashlib import sha256
        policy.robots_fingerprint=sha256(
            f"{response.url}\n{response.status_code}\n".encode()+response.content).hexdigest()

        root = probe.canonical_origin

        policy.root_url = root

    except Exception as exc:

        policy.errors.append(
            f"robots.txt: {type(exc).__name__}: {exc}"
        )

        return policy

    if response.status_code in (404, 410):

        policy.allowed = True

        return policy

    if response.status_code != 200:

        policy.errors.append(
            f"robots.txt: HTTP {response.status_code}"
        )

        return policy

    text = response.content.decode(
        "utf-8-sig",
        errors="replace",
    )

    # HTML challenge/error səhifəsini robots.txt kimi
    # qəbul etmirik.
    if text.lstrip().startswith("<"):

        policy.errors.append(
            "robots.txt returned an HTML document"
        )

        return policy

    parser = RobotFileParser()

    parser.set_url(response.url)

    parser.parse(text.splitlines())

    policy.robots = parser

    policy.allowed = True

    for line in text.splitlines():

        line = line.split("#", 1)[0].strip()

        key, separator, value = line.partition(":")

        if separator and key.strip().lower() == "sitemap":
            sitemap_value = value.strip()
        elif re.fullmatch(r"https?://[^\s]+/[^\s]*sitemap[^\s]*\.xml(?:\.gz)?", line, re.I):
            # Some publishers list a bare sitemap URL on a line of robots.txt.
            sitemap_value = line
        else:
            continue

        url = normalize_url(sitemap_value, root)

        if url:
            policy.record_external_hint(url)
        if url and policy.permits(url):
            policy.sitemap_urls.append(url)
        elif (
            url and not policy.in_scope(url)
            and canonical_redirect_allowed(root, url)
            and policy.permits(root)
        ):
            # This is a hint only; the destination needs its own robots check.
            policy.canonical_source_urls.append(url)

    policy.sitemap_urls = unique_urls(
        policy.sitemap_urls
    )

    return policy


async def fetch_canonical_homepage(
    client: HTTPClient,
    policy: AccessPolicy,
    *,
    allow_origin_change: bool = True,
):

    destination = None

    def guard(url):

        nonlocal destination

        if policy.permits(url):
            return True

        if (
            allow_origin_change
            and not policy.in_scope(url)
            and canonical_redirect_allowed(
                policy.root_url,
                url,
            )
        ):

            destination = url

        return False

    try:

        response = await client.get(
            policy.root_url,
            url_guard=guard,
        )

        return response, policy

    except ValueError:

        if destination is None:
            raise

    alternative = await discover_robots(
        client,
        canonical_root(destination),
    )

    if (
        not alternative.allowed
        or not alternative.permits(destination)
    ):

        raise ValueError(
            "Canonical destination rejected by robots policy: "
            + destination
            + "; "
            + "; ".join(alternative.errors)
        )

    response = await client.get(
        destination,
        url_guard=alternative.permits,
    )

    return response, alternative



def advertised_wordpress_posts(api_root):
    """Use the publisher's standard REST-root advertisement, not a CMS guess."""
    parsed = urlsplit(api_root)
    params = parse_qs(parsed.query, keep_blank_values=True)
    if params == {"rest_route": ["/"]}:
        route = {"rest_route": "/wp/v2/posts"}
        path = parsed.path
    elif not parsed.query and parsed.path.rstrip("/").endswith("/wp-json"):
        route = {}
        path = parsed.path.rstrip("/") + "/wp/v2/posts"
    else:
        return None
    route.update(per_page=100, orderby="date", order="desc", _fields="id,date_gmt,link,title")
    return parsed._replace(path=path, query=urlencode(route), fragment="").geturl()


def explicit_feed_path(url):
    """Recognize advertised category feeds, never generate endpoint URLs."""
    path=urlsplit(url).path.lower()
    return bool(re.match(r"^/(?:rss/feed|rssfeed|atom/feed)/[^/]+(?:/|$)",path))


def is_feed_endpoint(element, url):
    path = urlsplit(url).path.lower().rstrip("/")
    tokens = set(re.split(r"[/_.-]+", path))
    media = element.get("type", "").lower().split(";", 1)[0].strip()
    query = parse_qs(urlsplit(url).query)
    return (media in FEED_TYPES or explicit_feed_path(url) or path.endswith((".rss", ".atom"))
            or path.rsplit("/", 1)[-1] == "rss.php"
            or (query.get("feed") in (["rss"], ["rss2"], ["atom"]))
            or (query.get("do") == ["rss"] and path.rsplit("/", 1)[-1] in ("", "index.php"))
            or (bool(tokens & {"rss", "atom", "feed", "feeds"})
                and (path.endswith(".xml") or path.rsplit("/", 1)[-1] in {"rss", "atom", "feed"})))


def is_feed_directory(element, url, root):
    path = urlsplit(url).path.lower().rstrip("/")
    if not path or url == root or urlsplit(url).query:
        return False
    leaf = path.rsplit("/", 1)[-1]
    label = " ".join(element.text_content().lower().split())
    # Require a visible publisher link with explicit directory evidence.
    return (leaf in {"rss.html", "feeds.html", "rss-feeds", "feed-directory", "rss-directory"}
            or (leaf in {"rss", "feeds", "feed"}
                and (path.count("/") > 1 or label in {"rss", "rss feeds", "rss directory", "feed directory", "all feeds","خدمة rss","خدمة rss للمعلومات"}
                     or leaf=="rss" and element.tag=="a")))


async def discover_feed_directories(client, result, urls, *, candidate_limit=32):
    candidate_limit=min(64,max(1,candidate_limit))
    policy = result.policy
    if len(urls) > 2:
        result.errors.append("Feed directory limit reached; coverage provisional")
    for url in sorted(urls)[:2]:
        if client.resource_limited or client.rate_limited(policy.root_url) or client.access_blocked(policy.root_url):
            break
        if not policy.permits(url) or not client.reserve_sources(1):
            continue
        try:
            response = await client.get(url, url_guard=policy.permits)
            if response.status_code != 200:
                result.errors.append(f"Feed directory {url}: HTTP {response.status_code}")
                continue
            prefix = response.content.lstrip().lower()[:512]
            if "html" not in response.headers.get("content-type", "").lower() and not prefix.startswith((b"<html", b"<!doctype html", b"<head", b"<body")):
                # May actually be a feed; leave it as a source candidate.
                continue
            document = html.fromstring(response.content, parser=html.HTMLParser(no_network=True, recover=True))
            found = []
            had_explicit_sources = bool([u for u in result.feed_urls if u != url] or result.sitemap_urls)
            # A directory can expose a literal feed URL on a control rather
            # than a clickable anchor. Accept only recognized feed paths
            # from data attributes; do not execute script or infer IDs.
            elements=[(e,e.get("href")) for e in document.xpath("//link[@href] | //a[@href]")]
            for element in document.xpath("//*[@data-url or @data-href or @data-feed or @data-rss or @value]")[:1000]:
                for attr in ("data-url","data-href","data-feed","data-rss","value"):
                    raw=element.get(attr)
                    endpoint=normalize_url(raw,response.url)
                    if endpoint and explicit_feed_path(endpoint):
                        elements.append((element,raw))
            for element,raw in elements:
                endpoint = normalize_url(raw, response.url)
                if not endpoint or endpoint in (url, response.url):
                    continue
                parsed = urlsplit(endpoint)
                # Dedicated feed hosts may use opaque paths without .xml.
                # In a declared directory these are hints, not authorization.
                feed_host = bool(parsed.hostname and parsed.hostname.lower().split(".")[0] in {"feeds", "feed", "rss", "atom"}
                                 and parsed.path not in ("", "/"))
                feed_path = parsed.path.lower().strip('/').split('/')
                declared_feed_path = (len(feed_path) >= 2 and feed_path[0] in {'rss','feeds','feed','atom'}
                    and not feed_path[-1].endswith(('.html','.php','.js','.css')))
                if not is_feed_endpoint(element, endpoint) and not feed_host and not declared_feed_path:
                    continue
                if policy.permits(endpoint):
                    if endpoint not in found:
                        found.append(endpoint)
                else:
                    policy.record_external_hint(endpoint)
            if len(found) > candidate_limit:
                result.errors.append(f"Feed directory {url}: candidate cap reached; coverage provisional")
            # Remove confirmed HTML directory itself from structured candidates.
            result.feed_urls = unique_urls([u for u in result.feed_urls if u != url] + found[:candidate_limit])
            candidates = [u for u in result.candidate_urls if u != url]
            if found and not had_explicit_sources:
                common = {normalize_url(path, policy.root_url) for path in COMMON_SOURCE_PATHS}
                candidates = [u for u in candidates if u not in common]
            result.candidate_urls = unique_urls(candidates + found[:candidate_limit])
        except Exception as exc:
            result.errors.append(f"Feed directory {url}: {type(exc).__name__}: {exc}")


async def discover_homepage(
    client: HTTPClient,
    target_url: str,
    *,
    policy: AccessPolicy | None = None,
    allow_origin_change: bool = True,
    feed_directory_limit: int = 32,
) -> HomepageDiscovery:

    root = site_root(target_url)

    if policy is None:

        policy = await discover_robots(
            client,
            root,
        )

    elif not canonical_redirect_allowed(
        root,
        policy.root_url,
    ):

        raise ValueError("Invalid supplied access policy")

    root = policy.root_url

    result = HomepageDiscovery(
        homepage_url=root,
        final_url=root,
        policy=policy,
        sitemap_urls=list(
            policy.sitemap_urls
        ),
        errors=list(policy.errors),
    )

    if not policy.allowed:
        return result

    canonical_hints = set(policy.canonical_source_urls)
    alias_navigation = {}
    directory_urls = set()
    cms_fallbacks = []

    if policy.permits(root):

        try:

            response, policy = await fetch_canonical_homepage(
                client,
                policy,
                allow_origin_change=allow_origin_change,
            )

            root = policy.root_url

            result.policy = policy

            result.homepage_url = root

            result.sitemap_urls = list(
                policy.sitemap_urls
            )

            result.final_url = response.url

            if response.status_code == 200:

                document = html.fromstring(
                    response.content,
                    parser=html.HTMLParser(
                        no_network=True,
                        recover=True,
                    ),
                )

                base_url = response.url

                base_elements = document.xpath(
                    "//base[@href]"
                )

                if base_elements:

                    candidate_base = normalize_url(
                        base_elements[0].get("href"),
                        response.url,
                    )

                    if (
                        candidate_base
                        and policy.in_scope(candidate_base)
                    ):
                        base_url = candidate_base

                # WordPress advertises its REST root in a standard HTML link or HTTP Link header.
                wp_roots = [element.get("href") for element in document.xpath("//head/link[@href][@rel]")
                            if "https://api.w.org/" in element.get("rel", "").lower().split()]
                header = response.headers.get("link", "")
                wp_roots.extend(re.findall(r'<([^<>]+)>\s*;\s*rel\s*=\s*["\']https://api\.w\.org/["\']', header, re.I))
                for value in dict.fromkeys(wp_roots):
                    endpoint = normalize_url(value, base_url)
                    candidate = advertised_wordpress_posts(endpoint) if endpoint else None
                    if candidate and policy.permits(candidate):
                        result.feed_urls.append(candidate)
                    elif candidate:
                        policy.record_external_hint(candidate)
                generator = document.xpath('//head/meta[translate(@name,"ABCDEFGHIJKLMNOPQRSTUVWXYZ","abcdefghijklmnopqrstuvwxyz")="generator"]/@content')
                if any(value.lower().strip().startswith("datalife engine") for value in generator):
                    # Only one extra candidate for positively identified DLE pages.
                    cms_fallbacks.append("/engine/rss.php")

                for element in document.xpath(
                    "//link[@href]"
                ):

                    rel = set(
                        element.get("rel", "")
                        .lower()
                        .split()
                    )

                    media_type = (
                        element.get("type", "")
                        .lower()
                        .split(";", 1)[0]
                        .strip()
                    )

                    url = normalize_url(
                        element.get("href"),
                        base_url,
                    )

                    if url and ("sitemap" in rel or ("alternate" in rel and media_type in FEED_TYPES)):
                        policy.record_external_hint(url)
                    if url and not policy.in_scope(url) and canonical_redirect_allowed(root, url):
                        parsed_hint = urlsplit(url)
                        if (
                            ("canonical" in rel and parsed_hint.path in ("", "/")
                             and not parsed_hint.query)
                            or "sitemap" in rel
                            or ("alternate" in rel and media_type in FEED_TYPES)
                        ):
                            canonical_hints.add(url)

                    if not url or not policy.permits(url):
                        continue

                    if (
                        "alternate" in rel
                        and media_type in FEED_TYPES
                    ):
                        result.feed_urls.append(url)

                    elif "sitemap" in rel:
                        result.sitemap_urls.append(url)

                listing_scores = {}

                for element in document.xpath("//a[@href]"):

                    url = normalize_url(element.get("href"), base_url)

                    if url and not policy.in_scope(url) and canonical_redirect_allowed(root, url):
                        parsed_hint = urlsplit(url)
                        if not parsed_hint.query and not parsed_hint.fragment:
                            hint_root = canonical_root(url)
                            alias_navigation.setdefault(hint_root, set()).add(parsed_hint.path or "/")

                    if url and is_feed_endpoint(element, url):
                        policy.record_external_hint(url)
                    if url and policy.permits(url) and is_feed_directory(element, url, root):
                        directory_urls.add(url)

                    if not url or not policy.permits(url):
                        continue

                    if is_feed_endpoint(element, url):
                        result.feed_urls.append(url)
                        continue

                    parsed = urlsplit(url)
                    path = parsed.path.lower().rstrip("/")
                    leaf = path.rsplit("/", 1)[-1]

                    tokens = set(re.split(r"[/_.-]+", path))

                    text = " ".join(
                        element.text_content().split()
                    ).lower()

                    if not path or parsed.query:
                        continue

                    if leaf.endswith((".xml", ".gz", ".html", ".php")):
                        continue

                    score = 0

                    if tokens & {
                        "latest", "recent", "breaking",
                        "last", "son", "poslednie",
                    }:
                        score += 10

                    if tokens & {
                        "news", "novosti", "actualites",
                        "actualités", "xeberler", "xəbərlər",
                        "أخبار", "اخبار",
                    }:
                        score += 5

                    if text in {
                        "latest news", "all news",
                        "son xəbərlər", "bütün xəbərlər",
                        "новости", "все новости",
                        "последние новости",
                    }:
                        score += 5

                    if score:
                        if len(leaf) > 45 or leaf.count("-") >= 5 or leaf.isdecimal():
                            score -= 12
                    if score > 0:
                        listing_scores[url] = max(
                            score,
                            listing_scores.get(url, 0),
                        )

                result.listing_urls = sorted(
                    listing_scores,
                    key=listing_scores.get,
                    reverse=True,
                )[:8]

            else:

                result.errors.append(
                    f"Homepage: HTTP {response.status_code}"
                )

        except Exception as exc:

            result.errors.append(
                f"Homepage: {type(exc).__name__}: {exc}"
            )

    else:

        result.errors.append(
            "Homepage blocked by robots.txt"
        )

    result.feed_urls = unique_urls(
        result.feed_urls
    )

    result.sitemap_urls = unique_urls(
        result.sitemap_urls
    )

    result.candidate_urls = unique_urls(
        result.feed_urls + result.sitemap_urls
    )

    # Yalnız avtomatik discovery heç nə tapmadıqda
    # ümumi endpoint namizədləri əlavə edilir.
    if not result.candidate_urls:

        for path in (*cms_fallbacks, *COMMON_SOURCE_PATHS):

            url = normalize_url(path, root)

            if url and policy.permits(url):

                result.candidate_urls.append(url)


    # Evidence-driven canonical recovery. A navigation link by itself
    # is insufficient; require an explicit hint or root + several paths.
    if allow_origin_change and result.policy.allowed and not client.rate_limited(root):
        current_policy = result.policy
        current_root = current_policy.root_url
        candidate_roots = []

        for hint in sorted(canonical_hints):
            if not current_policy.in_scope(hint) and canonical_redirect_allowed(current_root, hint):
                candidate_roots.append(canonical_root(hint))

        for hint_root, paths in sorted(alias_navigation.items()):
            if "/" in paths and len(paths) >= 3:
                candidate_roots.append(hint_root)

        # If no explicit sources were advertised, a real endpoint redirect
        # can establish an alias even when the homepage itself returns 200.
        redirected = {}
        if not candidate_roots and not result.feed_urls and not result.sitemap_urls:
            for probe_path in ("sitemap.xml",):
                if client.rate_limited(current_root):
                    break
                probe_url = current_root + probe_path
                if not current_policy.permits(probe_url):
                    continue
                destination = None

                def endpoint_guard(url):
                    nonlocal destination
                    if current_policy.permits(url):
                        return True
                    parsed = urlsplit(url)
                    if (not current_policy.in_scope(url)
                        and canonical_redirect_allowed(current_root, url)
                        and parsed.path == "/" + probe_path
                        and not parsed.query and not parsed.fragment):
                        destination = url
                    return False

                try:
                    await client.get(probe_url, url_guard=endpoint_guard)
                except ValueError:
                    pass
                except Exception:
                    continue

                if destination is not None:
                    hint_root = canonical_root(destination)
                    candidate_roots.append(hint_root)
                    redirected[hint_root] = destination
                    break

        # Only one alternate origin is possible under the narrow www policy.
        for hint_root in unique_urls(candidate_roots)[:1]:
            if client.rate_limited(current_root):
                break
            alternative = await discover_homepage(
                client, hint_root, allow_origin_change=False,feed_directory_limit=feed_directory_limit,
            )
            if (not alternative.policy.allowed
                or alternative.policy.root_url != hint_root
                or client.rate_limited(hint_root)):
                continue
            if not (alternative.feed_urls or alternative.sitemap_urls):
                continue
            destination = redirected.get(hint_root)
            if destination and not alternative.policy.permits(destination):
                continue
            # Do not drop explicit local feeds/sitemaps on a weak nav hint
            # alone. Strong canonical/structured evidence or a real redirect
            # establishes the alternate; nav can recover empty discovery.
            strong = bool(canonical_hints or destination)
            if not strong and (result.feed_urls or result.sitemap_urls):
                continue
            return alternative

    # A reviewed category feed returned ten actual article URLs in the
    # operator's beta log. Treat it only as a same-origin source hint,
    # never as a complete source or proof of publication dates.
    reviewed={"https://www.masrawy.com/":(
        "https://www.masrawy.com/rss/feed/35/%D8%A3%D8%AE%D8%A8%D8%A7%D8%B1%20%D9%85%D8%B5%D8%B1-%D8%B3%D9%8A%D8%A7%D8%B3%D8%A9",)}
    await discover_feed_directories(client, result, directory_urls,candidate_limit=feed_directory_limit)
    # Prefer the currently advertised endpoint over the reviewed historical
    # slug alias for the same category. Use the old endpoint only as a hint
    # when the live directory did not expose category 35.
    if not any(re.match(r"^/(?:rss/feed|rssfeed)/35(?:/|$)",urlsplit(u).path,re.I) for u in result.feed_urls):
        for endpoint in reviewed.get(result.policy.root_url,()):
            if result.policy.permits(endpoint):
                result.feed_urls=unique_urls(result.feed_urls+[endpoint])
                result.candidate_urls=unique_urls(result.candidate_urls+[endpoint])
    # Reviewed publisher-owned RSS endpoint, not advertised by the current
    # homepage. A hint only: ordinary robots checks and parsing still apply.
    # Do not replace working advertised feeds or probe after access denial.
    if (not result.feed_urls and result.policy.root_url=="https://www.gazeta.ru/"
            and result.policy.allowed and not client.resource_limited
            and not client.access_denial_seen and not client.server_failure_seen
            and not client.access_blocked(result.policy.root_url)
            and not client.rate_limited(result.policy.root_url)):
        endpoint="https://www.gazeta.ru/export/rss/first.xml"
        if result.policy.permits(endpoint):
            result.feed_urls.append(endpoint)
            result.candidate_urls=unique_urls(result.candidate_urls+[endpoint])
            result.errors.append("Using reviewed publisher RSS endpoint; coverage provisional")
    return result
