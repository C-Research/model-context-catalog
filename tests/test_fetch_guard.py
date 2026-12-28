import socket

import pytest

from mcc.fetch_guard import (
    FetchGuardConfigError,
    FetchGuardError,
    parse_blocklist,
    validate_headers,
    validate_url,
)

_BLOCKLIST = parse_blocklist(
    ["127.0.0.0/8", "10.0.0.0/8", "169.254.0.0/16", "::1/128", "fc00::/7"]
)


def _resolves_to(monkeypatch, *addresses):
    """Make every hostname resolve to exactly `addresses` (no real DNS)."""

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [
            (
                socket.AF_INET6 if ":" in addr else socket.AF_INET,
                socket.SOCK_STREAM,
                0,
                "",
                (addr, 0),
            )
            for addr in addresses
        ]

    monkeypatch.setattr("mcc.fetch_guard.socket.getaddrinfo", fake_getaddrinfo)


@pytest.mark.smoke
class TestScheme:
    @pytest.mark.parametrize(
        "url", ["https://example.com/x", "http://example.com", "HTTPS://example.com"]
    )
    def test_http_and_https_pass(self, url):
        validate_url(url, [])

    @pytest.mark.parametrize(
        "url",
        [
            "file:///proc/1/environ",
            "gopher://127.0.0.1:6379/_INFO",
            "ftp://example.com/x",
            "dict://example.com:11211/",
            "ldap://example.com",
            "javascript:alert(1)",
            "example.com/no-scheme",
        ],
    )
    def test_other_schemes_rejected(self, url):
        with pytest.raises(FetchGuardError):
            validate_url(url, [])

    def test_missing_host_rejected(self):
        with pytest.raises(FetchGuardError, match="no host"):
            validate_url("https:///path", [])

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/a b",
            "https://example.com/\r\nX: 1",
            "https://exa\x00mple.com",
        ],
    )
    def test_whitespace_and_control_characters_rejected(self, url):
        with pytest.raises(FetchGuardError):
            validate_url(url, [])

    def test_malformed_port_rejected(self):
        with pytest.raises(FetchGuardError):
            validate_url("https://example.com:notaport/", [])


@pytest.mark.smoke
class TestBlocklist:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/",
            "http://169.254.169.254/latest/meta-data/",
            "https://10.1.2.3/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://2130706433/",  # decimal form of 127.0.0.1
            "http://127.1/",
            "http://localhost/",
        ],
    )
    def test_blocked_addresses_rejected(self, url):
        with pytest.raises(FetchGuardError, match="blocked range"):
            validate_url(url, _BLOCKLIST)

    def test_public_literal_ip_passes(self):
        validate_url("https://93.184.216.34/", _BLOCKLIST)

    def test_hostname_resolving_to_blocked_address_rejected(self, monkeypatch):
        _resolves_to(monkeypatch, "10.1.2.3")
        with pytest.raises(FetchGuardError, match="10.1.2.3"):
            validate_url("https://internal.example.com/", _BLOCKLIST)

    def test_one_blocked_record_rejects_the_url(self, monkeypatch):
        _resolves_to(monkeypatch, "93.184.216.34", "10.0.0.5")
        with pytest.raises(FetchGuardError):
            validate_url("https://mixed.example.com/", _BLOCKLIST)

    def test_hostname_resolving_only_to_public_addresses_passes(self, monkeypatch):
        _resolves_to(monkeypatch, "93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")
        validate_url("https://example.com/", _BLOCKLIST)

    def test_ipv6_unique_local_blocked(self, monkeypatch):
        _resolves_to(monkeypatch, "fd12:3456::1")
        with pytest.raises(FetchGuardError):
            validate_url("https://v6.example.com/", _BLOCKLIST)

    def test_unresolvable_host_rejected(self, monkeypatch):
        def fail(*args, **kwargs):
            raise socket.gaierror("nope")

        monkeypatch.setattr("mcc.fetch_guard.socket.getaddrinfo", fail)
        with pytest.raises(FetchGuardError, match="does not resolve"):
            validate_url("https://no-such-host.invalid/", _BLOCKLIST)

    def test_empty_blocklist_blocks_nothing_and_skips_dns(self, monkeypatch):
        def explode(*args, **kwargs):
            raise AssertionError("DNS must not be queried with an empty blocklist")

        monkeypatch.setattr("mcc.fetch_guard.socket.getaddrinfo", explode)
        validate_url("http://127.0.0.1/", [])
        validate_url("http://169.254.169.254/", [])


@pytest.mark.smoke
class TestParseBlocklist:
    def test_none_and_empty_give_empty_list(self):
        assert parse_blocklist(None) == []
        assert parse_blocklist([]) == []

    def test_accepts_cidr_bare_address_and_host_bits(self):
        networks = parse_blocklist(["10.0.0.0/8", "1.2.3.4", "10.0.0.1/8"])
        assert [str(n) for n in networks] == ["10.0.0.0/8", "1.2.3.4/32", "10.0.0.0/8"]

    @pytest.mark.parametrize(
        "bad", ["not-a-cidr", "10.0.0.0/99", "10.0.0.0/8 extra", ""]
    )
    def test_invalid_entry_is_a_config_error(self, bad):
        with pytest.raises(FetchGuardConfigError, match="fetch_blocklist"):
            parse_blocklist(["127.0.0.0/8", bad])

    def test_config_error_is_not_a_caller_error(self):
        assert not issubclass(FetchGuardConfigError, FetchGuardError)


@pytest.mark.smoke
class TestHeaders:
    def test_none_and_ordinary_headers_pass(self):
        validate_headers(None)
        validate_headers({})
        validate_headers({"Accept-Language": "en", "User-Agent": "x"})

    @pytest.mark.parametrize(
        "headers",
        [
            {"X-A": "v\r\nX-Injected: 1"},
            {"X-A": "v\nX-Injected: 1"},
            {"X-A\r\nX-Injected": "1"},
        ],
    )
    def test_crlf_rejected(self, headers):
        with pytest.raises(FetchGuardError, match="CR or LF"):
            validate_headers(headers)

    @pytest.mark.parametrize(
        "name",
        [
            "Authorization",
            "authorization",
            "AUTHORIZATION",
            "Proxy-Authorization",
            " authorization ",
        ],
    )
    def test_credential_headers_rejected(self, name):
        with pytest.raises(FetchGuardError, match="may not be set"):
            validate_headers({name: "Bearer abc"})
