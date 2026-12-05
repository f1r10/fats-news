"""Public-IP-only direct transport. DNS is validated at connection time.

The HTTP origin is unchanged, so httpcore still uses the publisher hostname
for Host, TLS SNI and certificate verification. Only the TCP address is pinned.
No environment-configured proxy may bypass this boundary.
"""
import asyncio
import ipaddress
import socket

import httpcore
import httpx


def public_ip(value):
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        # Avoid embedded IPv4 and transition-address ambiguity.
        if ip.ipv4_mapped is not None or ip.sixtofour is not None or ip.teredo is not None:
            return False
        if ip.is_site_local or ip.scope_id is not None:
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback or ip.is_link_local)


async def resolve_public_addresses(host, port):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
        addresses = tuple(dict.fromkeys(record[4][0] for record in records))
    else:
        addresses = (host,)
    if not addresses or not all(public_ip(address) for address in addresses):
        raise httpcore.ConnectError("DNS resolved to a non-public or ambiguous address")
    return addresses


class PublicNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, *, resolver=resolve_public_addresses, backend=None):
        self.resolver = resolver
        self.backend = backend if backend is not None else httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if port not in (80, 443):
            raise httpcore.ConnectError("Nonstandard public HTTP port is not allowed")
        try:
            async with asyncio.timeout(timeout):
                addresses = await self.resolver(host, port)
                # Validate the entire DNS answer before making any connection.
                if not addresses or not all(public_ip(address) for address in addresses):
                    raise httpcore.ConnectError("DNS resolved to a non-public or ambiguous address")
                last_error = None
                for address in addresses:
                    try:
                        return await self.backend.connect_tcp(
                            address, port, timeout=timeout, local_address=local_address,
                            socket_options=socket_options,
                        )
                    except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                        last_error = exc
                raise last_error or httpcore.ConnectError("No public address available")
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("DNS or TCP connection timed out") from exc
        except OSError as exc:
            raise httpcore.ConnectError(str(exc)) from exc

    async def connect_unix_socket(self, *args, **kwargs):
        raise httpcore.ConnectError("Unix sockets are not allowed")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


# Keep exception translation at the HTTPX boundary, including body reads.
_EXCEPTION_MAP = tuple((getattr(httpcore, name), getattr(httpx, name)) for name in (
    "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
    "ConnectError", "ReadError", "WriteError", "RemoteProtocolError",
    "LocalProtocolError", "UnsupportedProtocol", "ProxyError", "TimeoutException", "NetworkError", "ProtocolError",
))


def translate_error(exc, request):
    for original, target in _EXCEPTION_MAP:
        if isinstance(exc, original):
            raise target(str(exc), request=request) from exc
    raise exc


class PublicResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream, request):
        self.stream = stream
        self.request = request

    async def __aiter__(self):
        try:
            async for chunk in self.stream:
                yield chunk
        except Exception as exc:
            translate_error(exc, self.request)

    async def aclose(self):
        await self.stream.aclose()


class PublicHTTPTransport(httpx.AsyncBaseTransport):
    def __init__(self, *, max_connections=30, backend=None):
        self.pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True, trust_env=False),
            max_connections=max_connections,
            max_keepalive_connections=max_connections,
            keepalive_expiry=30.0,
            network_backend=backend if backend is not None else PublicNetworkBackend(),
        )

    async def handle_async_request(self, request):
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(scheme=request.url.raw_scheme, host=request.url.raw_host,
                             port=request.url.port, target=request.url.raw_path),
            headers=request.headers.raw, content=request.stream, extensions=request.extensions,
        )
        try:
            response = await self.pool.handle_async_request(core_request)
        except Exception as exc:
            translate_error(exc, request)
        return httpx.Response(response.status, headers=response.headers,
                              stream=PublicResponseStream(response.stream, request),
                              extensions=response.extensions)

    async def aclose(self):
        await self.pool.aclose()
