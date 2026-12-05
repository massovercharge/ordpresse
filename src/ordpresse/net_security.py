"""Outbound URL validation and SSRF protection utilities."""

import ipaddress
import socket
from typing import Optional
from urllib.parse import urlsplit


class SSRFError(ValueError):
    """Raised when an outbound URL violates SSRF security policy."""


_FORBIDDEN_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
}

_FORBIDDEN_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
)


def _is_global_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return bool(
        ip_obj.is_global
        and not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        )
    )


def _try_parse_ip_literal(hostname: str) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    clean = hostname.strip("[]")
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        pass
    # Catch integer, hex, or octal IPv4 forms supported by socket.inet_aton (e.g. 2130706433, 0x7f000001)
    if clean and all(ch in "0123456789abcdefABCDEFxX." for ch in clean):
        try:
            packed = socket.inet_aton(clean)
            return ipaddress.IPv4Address(packed)
        except OSError:
            pass
    return None


def validate_outbound_url(
    url: str,
    *,
    require_https: bool = False,
    allowed_hosts: Optional[set[str]] = None,
    resolve_dns: bool = True,
) -> str:
    """
    Validate that an outbound URL targets a safe public HTTP(S) endpoint.
    Rejects non-HTTP(S) schemes, embedded credentials, internal hostnames,
    and private/loopback/link-local/reserved/multicast IP addresses.
    """
    if not url or not isinstance(url, str):
        raise SSRFError("URL må ikke være tom.")

    clean_url = url.strip()
    if any(ch in clean_url for ch in ("\r", "\n", "\x00")) or any(ch.isspace() for ch in clean_url):
        raise SSRFError("URL indeholder ugyldige tegn.")

    try:
        parsed = urlsplit(clean_url)
    except ValueError as exc:
        raise SSRFError(f"Ugyldig URL-syntaks: {exc}") from exc

    allowed_schemes = {"https"} if require_https else {"http", "https"}
    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes:
        expected = "https://" if require_https else "http:// eller https://"
        raise SSRFError(f"Ugyldig URL-protokol (kun {expected} er tilladt).")

    if parsed.username or parsed.password:
        raise SSRFError("URL må ikke indeholde indlejrede brugeroplysninger.")

    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname:
        raise SSRFError("URL mangler et gyldigt værtsnavn.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise SSRFError("URL indeholder en ugyldig port.") from exc
    if port is not None and not (1 <= port <= 65535):
        raise SSRFError("URL indeholder en ugyldig port.")

    if hostname in _FORBIDDEN_HOSTNAMES or any(hostname.endswith(sfx) for sfx in _FORBIDDEN_HOST_SUFFIXES):
        raise SSRFError(f"Internt værtsnavn er ikke tilladt: {hostname}")

    if allowed_hosts is not None and hostname not in allowed_hosts:
        raise SSRFError(f"Værtsnavn er ikke på tilladelseslisten: {hostname}")

    ip_literal = _try_parse_ip_literal(hostname)
    if ip_literal is not None:
        if not _is_global_ip(ip_literal):
            raise SSRFError(f"Ikke-offentlig IP-adresse er ikke tilladt: {hostname}")
        return clean_url

    if resolve_dns:
        lookup_port = port or (443 if scheme == "https" else 80)
        try:
            addr_info = socket.getaddrinfo(hostname, lookup_port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise SSRFError(f"Kunne ikke opløse værtsnavn: {hostname}") from exc

        if not addr_info:
            raise SSRFError(f"Kunne ikke opløse værtsnavn: {hostname}")

        for family, _type, _proto, _canonname, sockaddr in addr_info:
            ip_str = sockaddr[0]
            # Strip IPv6 zone index if present (e.g. fe80::1%eth0)
            ip_str = ip_str.split("%", 1)[0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError as exc:
                raise SSRFError(f"Ugyldig opløst IP-adresse for {hostname}") from exc
            if not _is_global_ip(ip_obj):
                raise SSRFError(f"Værtsnavn opløses til ikke-offentlig IP-adresse: {hostname}")

    return clean_url
