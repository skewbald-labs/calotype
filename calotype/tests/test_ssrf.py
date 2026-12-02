"""Unit tests for the address checker. No network: DNS goes through a fake resolver."""

from __future__ import annotations

import asyncio
import ipaddress

import pytest

from calotype.ssrf import AddressPolicy, BlockedTarget, is_blocked_ip, parse_ip_literal, parse_target_url

from .conftest import fake_resolver

BLOCKED_IPS = [
    "0.0.0.0",
    "0.1.2.3",
    "10.0.0.1",
    "10.255.255.255",
    "100.64.0.1",
    "100.100.100.200",  # Alibaba Cloud metadata
    "127.0.0.1",
    "127.255.255.254",
    "169.254.169.254",  # AWS/GCP/Azure metadata
    "169.254.0.1",
    "172.16.0.1",
    "172.31.255.255",
    "192.0.0.1",
    "192.0.2.10",
    "192.88.99.1",
    "192.168.1.1",
    "198.18.0.1",
    "198.51.100.7",
    "203.0.113.9",
    "224.0.0.1",
    "239.255.255.250",
    "240.0.0.1",
    "255.255.255.255",
    "::",
    "::1",
    "::ffff:127.0.0.1",
    "::ffff:10.0.0.1",
    "::ffff:169.254.169.254",
    "::127.0.0.1",
    "64:ff9b::7f00:1",  # NAT64 of 127.0.0.1
    "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
    "64:ff9b:1::1",
    "100::1",
    "2001::1",  # Teredo
    "2001:db8::1",
    "2002:7f00:1::1",  # 6to4 of 127.0.0.1
    "fc00::1",
    "fd00::1",
    "fd00:ec2::254",  # AWS IPv6 metadata
    "fe80::1",
    "fe80::1%1",
    "fec0::1",
    "ff02::1",
]

ALLOWED_IPS = [
    "1.1.1.1",
    "8.8.8.8",
    "93.184.215.14",
    "172.15.255.255",  # just below 172.16/12
    "172.32.0.1",  # just above
    "100.63.255.255",  # just below CGNAT
    "100.128.0.1",  # just above CGNAT
    "192.169.0.1",
    "2606:4700:4700::1111",
    "2a00:1450:4001:80b::200e",
    "64:ff9b::808:808",  # NAT64 of 8.8.8.8
]


@pytest.mark.parametrize("ip", BLOCKED_IPS)
def test_blocked_ips(ip):
    assert is_blocked_ip(ip) is True


@pytest.mark.parametrize("ip", ALLOWED_IPS)
def test_allowed_ips(ip):
    assert is_blocked_ip(ip) is False


@pytest.mark.parametrize(
    "literal,expected",
    [
        ("127.0.0.1", "127.0.0.1"),
        ("2130706433", "127.0.0.1"),  # decimal
        ("0x7f000001", "127.0.0.1"),  # hex
        ("0x7f.1", "127.0.0.1"),
        ("0177.0.0.1", "127.0.0.1"),  # octal
        ("127.1", "127.0.0.1"),
        ("[::1]", "::1"),
        ("[::ffff:7f00:1]", "::ffff:127.0.0.1"),
        ("169.254.169.254.", "169.254.169.254"),
    ],
)
def test_ip_literal_forms(literal, expected):
    assert str(parse_ip_literal(literal)) == expected


@pytest.mark.parametrize("name", ["example.com", "cafe.de", "1e100.net", "123.com", "dead.beef"])
def test_names_are_not_literals(name):
    assert parse_ip_literal(name) is None


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "data:text/html,<h1>x</h1>",
        "chrome://settings",
        "chrome-extension://abc/x.html",
        "javascript:alert(1)",
        "about:blank",
        "view-source:http://example.com",
        "ftp://example.com/",
        "gopher://example.com/",
        "ws://example.com/",
        "blob:http://example.com/uuid",
        "filesystem:http://example.com/temporary/x",
        "//example.com/",
        "example.com",
        "",
        "http://",
        "http://localhost/",
        "http://LOCALHOST./",
        "http://foo.localhost/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://metadata/",
        "http://printer.local/",
        "http://intranet/",
        "http://127.0.0.1/",
        "http://127.0.0.1:8080/",
        "http://2130706433/",
        "http://0x7f.1/",
        "http://0177.0.0.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[fd00:ec2::254]/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/",
        "http://192.168.0.1/",
        "http://0.0.0.0/",
        "http://user:pass@example.com/",
        "http://example.com@127.0.0.1/",
        "http://example.com:22/",
        "http://example.com:25/",
        "http://example.com:0/",
        "http://example.com:99999/",
        "http://exa mple.com/",
        "http://example.com\\@127.0.0.1/",
        "http://example.com/" + "a" * 2100,
    ],
)
def test_parse_target_url_refuses(url):
    with pytest.raises(BlockedTarget):
        parse_target_url(url)


@pytest.mark.parametrize(
    "url,host,port",
    [
        ("https://example.com/", "example.com", 443),
        ("http://example.com/path?q=1", "example.com", 80),
        ("HTTPS://EXAMPLE.COM:8443/x", "example.com", 8443),
        ("http://93.184.215.14/", "93.184.215.14", 80),
        ("https://[2606:4700:4700::1111]/", "2606:4700:4700::1111", 443),
        ("https://bücher.example/", "xn--bcher-kva.example", 443),
    ],
)
def test_parse_target_url_accepts(url, host, port):
    t = parse_target_url(url)
    assert (t.host, t.port) == (host, port)
    assert "?" not in t.display and "/" not in t.display.split("://", 1)[1]


def _check(url, policy=None):
    policy = policy or AddressPolicy(resolver=fake_resolver)
    return asyncio.run(policy.check_url(url))


@pytest.mark.parametrize(
    "url",
    [
        "http://rebind.example/",  # a public-looking name that resolves to loopback
        "http://mixed.example/",  # one public and one private record
        "http://metadata.example/",
        "http://v6local.example/",
        "http://mapped.example/",
        "http://nxdomain.example/",
    ],
)
def test_policy_refuses_after_resolution(url):
    with pytest.raises(BlockedTarget):
        _check(url)


def test_policy_accepts_public_name():
    assert _check("https://public.example/").host == "public.example"


def test_policy_exception_is_exact():
    policy = AddressPolicy(resolver=fake_resolver, exceptions=frozenset({("127.0.0.1", 5555)}))
    assert _check("http://127.0.0.1:5555/", policy).port == 5555
    with pytest.raises(BlockedTarget):
        _check("http://127.0.0.1:5556/", policy)
    with pytest.raises(BlockedTarget):
        _check("http://localhost:5555/", policy)


def test_policy_dns_timeout():
    async def slow(host, port):
        await asyncio.sleep(5)
        return [ipaddress.ip_address("1.1.1.1")]

    with pytest.raises(BlockedTarget):
        _check("http://slow.example/", AddressPolicy(resolver=slow, resolve_timeout_s=0.05))


# --- the egress proxy's connect: every checked address, at once, first one wins -------------


def _connect_first(ips, port, **kw):
    import time

    from calotype.egress import connect_first

    async def go():
        started = time.monotonic()
        conn = await connect_first(ips, port, **kw)
        took = time.monotonic() - started
        peer = None
        if conn is not None:
            peer = conn[1].get_extra_info("peername")[0]
            conn[1].close()
        return peer, took

    return asyncio.run(go())


@pytest.fixture
def blackhole():
    from .conftest import Blackhole

    with Blackhole() as b:
        yield b


@pytest.fixture
def listener_beside(blackhole):
    """A plain listener on 127.0.0.3 at the blackhole's port: the one address of a host that answers."""
    import socket

    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.3", blackhole.port))
    s.listen(8)
    yield s
    s.close()


def test_connect_does_not_wait_out_a_dead_address_before_trying_the_next(blackhole, listener_beside):
    peer, took = _connect_first(["127.0.0.1", "127.0.0.3"], blackhole.port, timeout_s=5, stagger_s=0.2)
    assert peer == "127.0.0.3"
    assert took < 1.5


def test_connect_moves_on_at_once_from_a_refused_address(blackhole, listener_beside):
    peer, took = _connect_first(["127.0.0.2", "127.0.0.3"], blackhole.port, timeout_s=5, stagger_s=3)
    assert peer == "127.0.0.3"
    assert took < 1


def test_connect_gives_up_on_a_host_at_one_timeout_for_all_its_addresses(blackhole):
    peer, took = _connect_first(["127.0.0.1", "127.0.0.2", "127.0.0.1"], blackhole.port, timeout_s=1.5, stagger_s=0.1)
    assert peer is None
    assert 1.4 < took < 2.5


def test_connect_dials_only_the_addresses_it_was_given(blackhole, listener_beside):
    # The listener on 127.0.0.3 is up, but it is not in the list: nothing reaches it.
    peer, _ = _connect_first(["127.0.0.2"], blackhole.port, timeout_s=1)
    assert peer is None


def test_families_alternate_starting_with_the_first():
    from calotype.egress import _interleave

    assert _interleave(["::1", "::2", "1.1.1.1", "2.2.2.2", "3.3.3.3"]) == ["::1", "1.1.1.1", "::2", "2.2.2.2", "3.3.3.3"]
    assert _interleave(["1.1.1.1", "::1"]) == ["1.1.1.1", "::1"]


@pytest.mark.parametrize("connect", [True, False])
def test_the_proxy_says_unreachable_not_blocked_when_no_address_connects(blackhole, monkeypatch, connect):
    """A CONNECT or plain GET to a host that takes no connection: 502 and X-Calotype-Unreachable.

    Not 403 with X-Calotype-Blocked, which would report a private address that is not there.
    """
    from calotype import egress

    monkeypatch.setattr(egress, "CONNECT_TIMEOUT_S", 1.0)

    async def resolver(host, port):
        return [ipaddress.ip_address("127.0.0.2"), ipaddress.ip_address("127.0.0.1")]

    port = blackhole.port
    policy = AddressPolicy(resolver=resolver, exceptions=frozenset({("127.0.0.1", port), ("127.0.0.2", port)}))

    async def go():
        session = await egress.EgressSession(policy=policy, max_bytes=1 << 20).start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", session.port)
            if connect:
                writer.write(f"CONNECT dead.example:{port} HTTP/1.1\r\nHost: dead.example:{port}\r\n\r\n".encode())
            else:
                writer.write(f"GET http://dead.example:{port}/ HTTP/1.1\r\nHost: dead.example:{port}\r\n\r\n".encode())
            head = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)).decode()
            writer.close()
            return head, session.unreachable_hosts, session.blocked_hosts
        finally:
            await session.close()

    head, unreachable, blocked = asyncio.run(go())
    assert head.startswith("HTTP/1.1 502 ")
    assert "X-Calotype-Unreachable: 1" in head and "Blocked" not in head
    assert unreachable == ["dead.example"] and blocked == []
