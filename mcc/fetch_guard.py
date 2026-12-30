"""Input checks for tools that fetch caller-supplied URLs.

Scraping-style tools take URLs and headers from a caller and make requests on
the server's behalf, which makes them a server-side request forgery (SSRF)
primitive: without checks a caller can read local files (`file://`), reach
cloud metadata and cluster services (`169.254.169.254`, `10.x`), or smuggle
extra headers with CR/LF. This module holds the checks so every such tool
applies the same rules.

It is deliberately stdlib-only and settings-free: callers pass in their own
blocklist (each repo owns its own `fetch_blocklist` setting), so it can be
imported from a tool subprocess without pulling in MCC's configuration.

What it covers: the scheme, the host's resolved addresses, and header names and
values of the *input* the caller supplied.

What it does NOT cover: redirects, requests a headless browser makes while
rendering a page, and DNS answers that change between this check and the
fetch (rebinding). Hosts written in unusual IPv4 spellings that the OS
resolver and the HTTP client read differently (for example octal) are also a
known gap. Pair this with network-level egress policy for those.
"""

import ipaddress
import re
import socket
from collections.abc import Iterable, Mapping
from urllib.parse import urlsplit

_ALLOWED_SCHEMES = frozenset({"http", "https"})
# Control characters and space anywhere in a URL: never legitimate, and the
# usual carriers for request smuggling.
_BAD_URL_CHARS = re.compile(r"[\x00-\x20\x7f]")
# Header names a caller may not set: credentials belong to the tool, not the
# caller. Compared lowercased.
_FORBIDDEN_HEADERS = frozenset({"authorization", "proxy-authorization"})

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


class FetchGuardError(ValueError):
    """The caller's input was rejected (bad URL, blocked address, bad header)."""


class FetchGuardConfigError(ValueError):
    """The blocklist setting is malformed. A deployment problem, not caller input."""


def parse_blocklist(entries: Iterable[str] | None) -> list[Network]:
    """Parses a `fetch_blocklist` setting (CIDR strings) into networks.

    A bare address (`10.1.2.3`) is accepted as a single-host range, and host
    bits in a prefix are ignored (`10.0.0.1/8` is `10.0.0.0/8`). Raises
    `FetchGuardConfigError` on any entry that is not an address or CIDR, so a
    typo can never silently leave a range open.
    """
    networks: list[Network] = []
    for entry in entries or []:
        try:
            networks.append(ipaddress.ip_network(str(entry).strip(), strict=False))
        except ValueError as exc:
            raise FetchGuardConfigError(
                f"invalid fetch_blocklist entry {entry!r}: {exc}"
            ) from exc
    return networks


def _resolved_addresses(
    host: str,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Every address `host` resolves to, with IPv4-mapped IPv6 unwrapped."""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise FetchGuardError(f"host {host!r} does not resolve") from exc
    addresses = []
    for info in infos:
        # IPv6 results can carry a zone id ("fe80::1%en0"); drop it.
        ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        addresses.append(ip)
    return addresses


def validate_url(url: str, blocklist: Iterable[Network]) -> None:
    """Raises `FetchGuardError` unless `url` is safe to fetch.

    Checks, in order: no control characters or spaces; scheme is `http` or
    `https`; a host is present; and, when `blocklist` is not empty, every
    address the host resolves to is outside every blocklisted network (one
    blocked record rejects the URL, and a host that does not resolve is
    rejected). With an empty blocklist no DNS lookup is made.

    This does a blocking DNS lookup; call it from a thread in async code.
    """
    if _BAD_URL_CHARS.search(url):
        raise FetchGuardError("URL contains whitespace or control characters")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError as exc:
        raise FetchGuardError(f"malformed URL: {exc}") from exc
    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        raise FetchGuardError(
            f"scheme {parts.scheme!r} is not allowed; use http or https"
        )
    if not host:
        raise FetchGuardError("URL has no host")
    networks = list(blocklist)
    if not networks:
        return
    for ip in _resolved_addresses(host):
        for network in networks:
            if ip in network:
                raise FetchGuardError(
                    f"host {host!r} resolves to {ip}, which is in blocked range {network}"
                )


def validate_headers(headers: Mapping[str, str] | None) -> None:
    """Raises `FetchGuardError` if `headers` could smuggle or override credentials.

    Rejects CR or LF in any header name or value (header injection) and the
    `Authorization` and `Proxy-Authorization` headers, which only the tool
    itself may set. Cookies go through the tool's separate `cookies` argument.
    """
    for name, value in (headers or {}).items():
        name, value = str(name), str(value)
        if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
            raise FetchGuardError("header names and values may not contain CR or LF")
        if name.strip().lower() in _FORBIDDEN_HEADERS:
            raise FetchGuardError(f"the {name.strip()!r} header may not be set")
