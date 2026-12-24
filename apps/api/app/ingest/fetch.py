"""SSRF-hardened URL fetching.

For every hop (the initial URL and each redirect target, up to ``max_redirects``):

1. only ``http``/``https`` without embedded credentials;
2. resolve the host and reject it if ANY resolved address is not globally routable
   (loopback, private, link-local incl. 169.254.169.254, CGNAT, multicast, reserved,
   unspecified; IPv4-mapped / NAT64 / 6to4 IPv6 addresses are unwrapped first);
3. connect to the validated IP directly (the URL host is rewritten to the IP, the
   ``Host`` header and TLS SNI/certificate check keep the original name), so a second
   DNS lookup cannot be rebound to an internal address.

The response must have an allowed content type, and the body is read as a stream and
aborted once it exceeds ``max_bytes`` (a ``Content-Length`` header is only used to fail
fast, never trusted as the limit).
"""

import ipaddress
import socket
import time
from collections.abc import Callable

import httpx


class UnsafeURL(ValueError):
    """The URL or its response is not allowed (never retried)."""


class FetchError(Exception):
    """Transient network/HTTP failure while fetching."""


Resolver = Callable[[str, int], list[str]]

ALLOWED_CONTENT_TYPES = frozenset(
    {"text/html", "application/xhtml+xml", "application/pdf", "text/plain", "text/markdown"}
)
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_USER_AGENT = "CiteRoute-fetcher/0.1"
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _unwrap(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """The address plus any IPv4 address embedded in it."""
    found: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            found.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            found.append(ip.sixtofour)
        if ip.teredo is not None:
            found.extend(ip.teredo)
        if ip in _NAT64:
            found.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return found


def is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    for candidate in _unwrap(ip):
        if (
            not candidate.is_global
            or candidate.is_multicast
            or candidate.is_reserved
            or candidate.is_loopback
            or candidate.is_link_local
            or candidate.is_private
            or candidate.is_unspecified
        ):
            return False
    return True


def _validate(url: httpx.URL, resolver: Resolver) -> list[str]:
    """Validate scheme/host and return the validated IPs to try, in order."""
    if url.scheme not in ("http", "https"):
        raise UnsafeURL(f"Only http(s) URLs are allowed, got {url.scheme or 'none'!r}")
    if url.userinfo:
        raise UnsafeURL("URLs with embedded credentials are not allowed")
    host = url.host
    if not host:
        raise UnsafeURL("URL has no host")
    port = url.port or (443 if url.scheme == "https" else 80)
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = resolver(host, port)
        except (OSError, UnicodeError) as exc:
            raise UnsafeURL(f"Could not resolve host {host!r}") from exc
    if not addresses:
        raise UnsafeURL(f"Could not resolve host {host!r}")
    for address in addresses:
        if not is_public_ip(address):
            raise UnsafeURL(f"Host {host!r} resolves to a non-public address ({address})")
    return addresses


def _parse(url: str) -> httpx.URL:
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError, ValueError) as exc:
        raise UnsafeURL(f"Invalid URL: {exc}") from exc
    if not parsed.is_absolute_url:
        raise UnsafeURL("URL must be absolute (http/https)")
    return parsed


def fetch_url(
    url: str,
    max_bytes: int = 10_000_000,
    *,
    resolver: Resolver | None = None,
    transport: httpx.BaseTransport | None = None,
    max_redirects: int = 5,
    timeout: float = 15.0,
    download_timeout: float = 60.0,
) -> tuple[bytes, str]:
    """Fetch ``url`` safely; returns ``(body, media_type)`` e.g. ``"text/html"``.

    ``download_timeout`` is an overall deadline (all hops + body) in seconds.
    """
    deadline = time.monotonic() + download_timeout
    resolve = resolver or system_resolver
    current = _parse(url)
    with httpx.Client(
        transport=transport, timeout=timeout, follow_redirects=False, trust_env=False
    ) as client:
        for _hop in range(max_redirects + 1):
            response = _send_pinned(client, current, _validate(current, resolve))
            try:
                if response.status_code in _REDIRECT_CODES:
                    location = response.headers.get("location")
                    if not location:
                        raise UnsafeURL("Redirect without Location header")
                    current = _parse(str(current.join(location)))
                    continue
                return _read_body(response, current, max_bytes, deadline)
            finally:
                response.close()
    raise UnsafeURL(f"Too many redirects (more than {max_redirects})")


def _send_pinned(client: httpx.Client, url: httpx.URL, ips: list[str]) -> httpx.Response:
    """Connect to each validated IP in turn (Host header and SNI keep the name)."""
    last: httpx.HTTPError | None = None
    for ip in ips:
        request = client.build_request(
            "GET",
            url.copy_with(host=ip),
            headers={
                "Host": url.netloc.decode("ascii"),
                "User-Agent": _USER_AGENT,
                "Accept": "*/*",
            },
            extensions={"sni_hostname": url.host},
        )
        try:
            return client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last = exc  # try the next validated address
        except httpx.HTTPError as exc:
            raise FetchError(f"Could not fetch {url}: {exc}") from exc
    raise FetchError(f"Could not connect to {url}: {last}")


def _read_body(
    response: httpx.Response, url: httpx.URL, max_bytes: int, deadline: float
) -> tuple[bytes, str]:
    if response.status_code >= 400:
        message = f"{url} returned HTTP {response.status_code}"
        if response.status_code >= 500 or response.status_code == 429:
            raise FetchError(message)
        raise UnsafeURL(message)
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type not in ALLOWED_CONTENT_TYPES:
        raise UnsafeURL(f"Unsupported content type {media_type or '(missing)'!r}")
    declared = response.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise UnsafeURL(f"Response too large ({declared} bytes > {max_bytes})")
    body = bytearray()
    try:
        for part in response.iter_bytes():
            body.extend(part)
            if time.monotonic() > deadline:
                raise FetchError(f"Download of {url} exceeded the deadline")
            if len(body) > max_bytes:
                raise UnsafeURL(f"Response too large (> {max_bytes} bytes)")
    except httpx.HTTPError as exc:
        raise FetchError(f"Error reading {url}: {exc}") from exc
    return bytes(body), media_type
