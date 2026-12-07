"""The SSRF guard behind the calendar import (safe_fetch.py).

Every test uses a fake resolver and a fake opener; nothing here touches the
network. The opener receives the vetted target, so the tests can also check
that the connection is pinned to the address that was checked.
"""

from __future__ import annotations

import asyncio
import gzip
from contextlib import asynccontextmanager

import httpcore
import pytest

from legtrack_platform import safe_fetch
from legtrack_platform.safe_fetch import FetchError, PinnedBackend, fetch, is_public_address

ICS = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
PUBLIC_IP = "93.184.216.34"


class FakeResponse:
    def __init__(self, status=200, headers=None, body=b"", chunk=65536):
        self.status = status
        self.headers = [(k.encode(), v.encode()) for k, v in (headers or {}).items()]
        self._body = body
        self._chunk = chunk

    async def aiter_bytes(self):
        for i in range(0, len(self._body), self._chunk):
            yield self._body[i : i + self._chunk]


def resolver_for(table: dict[str, list[str]]):
    async def resolve(host: str) -> list[str]:
        if host not in table:
            raise OSError("no such host")
        return table[host]

    return resolve


def opener_for(routes: dict[str, FakeResponse], seen: list | None = None):
    @asynccontextmanager
    async def opener(target, headers):
        if seen is not None:
            seen.append((target, dict(headers)))
        resp = routes.get(target.url)
        if resp is None:
            raise httpcore.ConnectError("refused")
        yield resp

    return opener


def run(coro):
    return asyncio.run(coro)


def code_of(coro) -> str:
    with pytest.raises(FetchError) as info:
        run(coro)
    return info.value.code


# ---------------------------------------------------------------------------
# Address classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "100.127.255.254",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "fd12:3456::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "2002:7f00:0001::1",
        "2002:0a00:0001::1",
        "64:ff9b::a00:1",
        "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
        "not-an-ip",
    ],
)
def test_non_public_addresses_are_refused(ip):
    assert is_public_address(ip) is False


@pytest.mark.parametrize("ip", [PUBLIC_IP, "52.96.0.1", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_pass(ip):
    assert is_public_address(ip) is True


# ---------------------------------------------------------------------------
# URL rules
# ---------------------------------------------------------------------------


def test_http_is_refused_before_any_lookup():
    seen: list = []
    code = code_of(
        fetch(
            "http://cal.example.com/a.ics",
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for({}, seen),
        )
    )
    assert code == "not_https"
    assert seen == []


@pytest.mark.parametrize(
    "url,code",
    [
        ("ftp://cal.example.com/a.ics", "not_https"),
        ("https://user:pw@cal.example.com/a.ics", "not_https"),
        ("https:///a.ics", "not_https"),
        ("https://cal.example.com:8443/a.ics", "blocked_address"),
    ],
)
def test_url_shape_rules(url, code):
    assert (
        code_of(
            fetch(
                url,
                resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
                opener=opener_for({url: FakeResponse(body=ICS)}),
            )
        )
        == code
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/a.ics",
        "https://10.0.0.5/a.ics",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/a.ics",
        "https://[::ffff:127.0.0.1]/a.ics",
        "https://100.64.1.1/a.ics",
    ],
)
def test_ip_literals_in_private_ranges_are_blocked(url):
    seen: list = []
    code = code_of(fetch(url, resolver=resolver_for({}), opener=opener_for({}, seen)))
    assert code == "blocked_address"
    assert seen == []


def test_hostname_resolving_to_private_is_blocked():
    seen: list = []
    code = code_of(
        fetch(
            "https://intranet.example.com/a.ics",
            resolver=resolver_for({"intranet.example.com": ["10.0.0.7"]}),
            opener=opener_for({}, seen),
        )
    )
    assert code == "blocked_address"
    assert seen == []


def test_any_private_address_in_the_answer_blocks():
    code = code_of(
        fetch(
            "https://mixed.example.com/a.ics",
            resolver=resolver_for({"mixed.example.com": [PUBLIC_IP, "127.0.0.1"]}),
            opener=opener_for({}),
        )
    )
    assert code == "blocked_address"


def test_unresolvable_host_is_unreachable():
    assert (
        code_of(fetch("https://nope.example.com/a.ics", resolver=resolver_for({}), opener=opener_for({})))
        == "unreachable"
    )


# ---------------------------------------------------------------------------
# Pinning, redirects, size, time
# ---------------------------------------------------------------------------


def test_success_pins_the_vetted_address_and_keeps_the_host():
    seen: list = []
    url = "https://outlook.office365.com/owa/calendar/abc/def/calendar.ics"
    body = run(
        fetch(
            url,
            resolver=resolver_for({"outlook.office365.com": ["2603:1036::1", "52.96.0.1"]}),
            opener=opener_for({url: FakeResponse(body=ICS)}, seen),
        )
    )
    assert body == ICS
    target, headers = seen[0]
    assert target.ip == "52.96.0.1"  # IPv4 preferred, and one of the vetted answers
    assert target.host == "outlook.office365.com"
    assert headers[b"Host"] == b"outlook.office365.com"


def test_pinned_backend_connects_to_the_pinned_ip_only():
    calls: list = []

    class Inner(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            calls.append((host, port))
            raise httpcore.ConnectError("stop here")

        async def sleep(self, seconds):
            return None

    backend = PinnedBackend("52.96.0.1", inner=Inner())
    with pytest.raises(httpcore.ConnectError):
        run(backend.connect_tcp("evil-rebind.example.com", 443))
    assert calls == [("52.96.0.1", 443)]


def test_redirect_to_private_address_is_blocked():
    first = "https://cal.example.com/a.ics"
    seen: list = []
    code = code_of(
        fetch(
            first,
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP], "internal.example.com": ["192.168.0.10"]}),
            opener=opener_for(
                {first: FakeResponse(302, {"Location": "https://internal.example.com/x.ics"})}, seen
            ),
        )
    )
    assert code == "blocked_address"
    assert len(seen) == 1


def test_redirect_to_metadata_ip_is_blocked():
    first = "https://cal.example.com/a.ics"
    code = code_of(
        fetch(
            first,
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for({first: FakeResponse(301, {"Location": "https://169.254.169.254/"})}),
        )
    )
    assert code == "blocked_address"


def test_redirect_to_http_is_refused():
    first = "https://cal.example.com/a.ics"
    code = code_of(
        fetch(
            first,
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for({first: FakeResponse(302, {"Location": "http://cal.example.com/a.ics"})}),
        )
    )
    assert code == "not_https"


def test_relative_redirect_is_followed():
    first = "https://cal.example.com/a.ics"
    second = "https://cal.example.com/b.ics"
    body = run(
        fetch(
            first,
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for(
                {first: FakeResponse(307, {"Location": "/b.ics"}), second: FakeResponse(body=ICS)}
            ),
        )
    )
    assert body == ICS


def test_at_most_three_redirects():
    routes = {
        f"https://cal.example.com/{i}.ics": FakeResponse(302, {"Location": f"/{i + 1}.ics"})
        for i in range(4)
    }
    routes["https://cal.example.com/4.ics"] = FakeResponse(body=ICS)
    # 0 -> 1 -> 2 -> 3 is three redirects and lands on another redirect.
    code = code_of(
        fetch(
            "https://cal.example.com/0.ics",
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for(routes),
        )
    )
    assert code == "unreachable"
    # Three redirects then a 200 is fine.
    body = run(
        fetch(
            "https://cal.example.com/1.ics",
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for(routes),
        )
    )
    assert body == ICS


def test_non_200_is_unreachable():
    url = "https://cal.example.com/a.ics"
    code = code_of(
        fetch(url, resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}), opener=opener_for({url: FakeResponse(404)}))
    )
    assert code == "unreachable"


def test_declared_length_over_cap_is_too_large():
    url = "https://cal.example.com/a.ics"
    code = code_of(
        fetch(
            url,
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for({url: FakeResponse(headers={"Content-Length": str(3 * 1024 * 1024)}, body=ICS)}),
        )
    )
    assert code == "too_large"


def test_streamed_body_over_cap_is_too_large():
    url = "https://cal.example.com/a.ics"
    big = b"BEGIN:VCALENDAR\r\n" + b"X" * (2 * 1024 * 1024)
    code = code_of(
        fetch(
            url,
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for({url: FakeResponse(body=big)}),
        )
    )
    assert code == "too_large"


def test_gzip_bomb_is_capped_after_inflating():
    url = "https://cal.example.com/a.ics"
    bomb = gzip.compress(b"A" * (8 * 1024 * 1024))
    assert len(bomb) < 2 * 1024 * 1024
    code = code_of(
        fetch(
            url,
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for({url: FakeResponse(headers={"Content-Encoding": "gzip"}, body=bomb)}),
        )
    )
    assert code == "too_large"


def test_gzip_body_is_inflated():
    url = "https://cal.example.com/a.ics"
    body = run(
        fetch(
            url,
            resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}),
            opener=opener_for({url: FakeResponse(headers={"Content-Encoding": "gzip"}, body=gzip.compress(ICS))}),
        )
    )
    assert body == ICS


def test_total_timeout_is_unreachable():
    url = "https://slow.example.com/a.ics"

    @asynccontextmanager
    async def slow(target, headers):
        await asyncio.sleep(5)
        yield FakeResponse(body=ICS)

    code = code_of(
        fetch(url, resolver=resolver_for({"slow.example.com": [PUBLIC_IP]}), opener=slow, timeout=0.2)
    )
    assert code == "unreachable"


def test_errors_never_carry_the_url():
    secret = "https://cal.example.com/owa/calendar/SECRET-TOKEN-123/calendar.ics"
    with pytest.raises(FetchError) as info:
        run(fetch(secret, resolver=resolver_for({"cal.example.com": [PUBLIC_IP]}), opener=opener_for({})))
    assert "SECRET-TOKEN-123" not in str(info.value)
    assert "SECRET-TOKEN-123" not in repr(info.value.args)


def test_module_defaults_are_the_contract():
    assert safe_fetch.MAX_BYTES == 2 * 1024 * 1024
    assert safe_fetch.TOTAL_TIMEOUT_S == 10.0
    assert safe_fetch.MAX_REDIRECTS == 3
