from collections.abc import Callable, Iterator

import httpx
import pytest

from app.ingest.fetch import UnsafeURL, fetch_url

DNS = {
    "public.example": ["93.184.216.34"],
    "other.example": ["93.184.216.35"],
    "localhost": ["127.0.0.1"],
    "internal.example": ["192.168.1.10"],
    "metadata.example": ["169.254.169.254"],
    "mixed.example": ["93.184.216.34", "10.0.0.7"],
    "v6local.example": ["::1"],
    "mapped.example": ["::ffff:127.0.0.1"],
    "2130706433": ["127.0.0.1"],  # decimal-encoded loopback
}


def resolver(host: str, port: int) -> list[str]:
    try:
        return DNS[host]
    except KeyError:
        raise OSError(f"no such host {host}") from None


Handler = Callable[[httpx.Request], httpx.Response]


def make_transport(handler: Handler, seen: list[httpx.Request]) -> httpx.MockTransport:
    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return httpx.MockTransport(record)


def html_ok(_: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/html; charset=utf-8"}, text="<p>hi</p>"
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost:8000/admin",
        "http://10.0.0.5/",
        "http://172.16.3.4/",
        "http://192.168.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.example/",
        "http://0.0.0.0/",
        "http://224.0.0.1/",
        "http://100.64.0.1/",  # carrier-grade NAT (shared address space)
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:a9fe:a9fe]/",  # IPv4-mapped 169.254.169.254
        "http://[fe80::1]/",
        "http://[fc00::1]/",
        "http://[ff02::1]/",
        "http://v6local.example/",
        "http://mapped.example/",
        "http://mixed.example/",
        "http://2130706433/",
        "http://internal.example/",
        "ftp://public.example/file",
        "file:///etc/passwd",
        "gopher://public.example/",
        "http://user:pw@public.example/",
        "http://unknown.example/",
        "not a url",
    ],
)
def test_fetch_rejects_loopback_private_and_redirect_to_private(url: str) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(UnsafeURL):
        fetch_url(url, resolver=resolver, transport=make_transport(html_ok, seen))
    assert seen == []  # nothing was ever sent


@pytest.mark.parametrize(
    "location",
    [
        "http://internal.example/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]:6379/",
        "http://localhost/admin",
        "//10.0.0.5/protocol-relative",
        "file:///etc/passwd",
    ],
)
def test_fetch_rejects_redirect_to_private(location: str) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "public.example":
            return httpx.Response(302, headers={"location": location})
        return html_ok(request)

    with pytest.raises(UnsafeURL):
        fetch_url(
            "http://public.example/start",
            resolver=resolver,
            transport=make_transport(handler, seen),
        )
    assert len(seen) == 1  # only the first, public hop was requested


def test_fetch_follows_safe_redirect_and_pins_ip() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "public.example":
            return httpx.Response(301, headers={"location": "https://other.example/doc"})
        return html_ok(request)

    data, ctype = fetch_url(
        "http://public.example/start", resolver=resolver, transport=make_transport(handler, seen)
    )
    assert data == b"<p>hi</p>"
    assert ctype == "text/html"
    # connections go to the validated IP; Host header / SNI carry the original name
    assert [r.url.host for r in seen] == ["93.184.216.34", "93.184.216.35"]
    assert [r.headers["host"] for r in seen] == ["public.example", "other.example"]
    assert seen[1].url.scheme == "https"
    assert seen[1].extensions["sni_hostname"] == "other.example"


def test_fetch_rejects_oversize_and_non_html() -> None:
    seen: list[httpx.Request] = []

    def image(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/png"}, content=b"\x89PNG")

    with pytest.raises(UnsafeURL, match="content type"):
        fetch_url(
            "http://public.example/", resolver=resolver, transport=make_transport(image, seen)
        )

    def missing_type(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"abc")

    with pytest.raises(UnsafeURL, match="content type"):
        fetch_url(
            "http://public.example/",
            resolver=resolver,
            transport=make_transport(missing_type, seen),
        )

    def declared_big(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "application/pdf", "content-length": "5000"}, content=b""
        )

    with pytest.raises(UnsafeURL, match="too large"):
        fetch_url(
            "http://public.example/",
            max_bytes=1000,
            resolver=resolver,
            transport=make_transport(declared_big, seen),
        )

    def streamed_big(_: httpx.Request) -> httpx.Response:
        def body() -> Iterator[bytes]:
            for _ in range(100):
                yield b"x" * 100

        # no Content-Length: the cap must be enforced while streaming
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=body())

    with pytest.raises(UnsafeURL, match="too large"):
        fetch_url(
            "http://public.example/",
            max_bytes=1000,
            resolver=resolver,
            transport=make_transport(streamed_big, seen),
        )

    def too_many_redirects(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://public.example/again"})

    with pytest.raises(UnsafeURL, match="redirects"):
        fetch_url(
            "http://public.example/",
            resolver=resolver,
            transport=make_transport(too_many_redirects, seen),
        )

    pdf, ctype = fetch_url(
        "http://public.example/",
        resolver=resolver,
        transport=make_transport(
            lambda _: httpx.Response(
                200, headers={"content-type": "application/pdf"}, content=b"%PDF-1.7"
            ),
            seen,
        ),
    )
    assert (pdf, ctype) == (b"%PDF-1.7", "application/pdf")
