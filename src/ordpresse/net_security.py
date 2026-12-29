"""Outbound URL validation, SSRF redirect guards, and path confinement utilities."""

import asyncio
import ipaddress
from pathlib import Path
import socket
from typing import Any, Optional
from urllib.parse import urljoin, urlsplit

import httpx

_REAL_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_REAL_HTTPX_GET = httpx.AsyncClient.get
_REAL_HTTPX_STREAM = httpx.AsyncClient.stream
_REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}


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


def safe_resolve_under(base_dir: Path, filename: str) -> Optional[Path]:
    """Safely resolve a basename-only filename directly under base_dir."""
    raw = str(filename or "").replace("\\", "/")
    if not raw or "\x00" in raw:
        return None
    safe_name = Path(raw).name
    if not safe_name or safe_name in (".", ".."):
        return None
    base_root = base_dir.resolve()
    target = (base_root / safe_name).resolve()
    if not target.is_relative_to(base_root):
        return None
    return target


def is_host_allowed(
    hostname: str,
    allowed_hosts: Optional[set[str]] = None,
    allowed_host_suffixes: tuple[str, ...] = (),
) -> bool:
    """Return True if hostname matches the optional allowlist of exact hosts or suffixes."""
    if allowed_hosts is None and not allowed_host_suffixes:
        return True
    host = (hostname or "").rstrip(".").lower()
    if not host:
        return False
    if allowed_hosts is not None and host in allowed_hosts:
        return True
    if allowed_host_suffixes and any(host.endswith(sfx) for sfx in allowed_host_suffixes):
        return True
    return False


def validate_outbound_url(
    url: str,
    *,
    require_https: bool = False,
    allowed_hosts: Optional[set[str]] = None,
    allowed_host_suffixes: tuple[str, ...] = (),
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

    if not is_host_allowed(hostname, allowed_hosts=allowed_hosts, allowed_host_suffixes=allowed_host_suffixes):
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


async def safe_httpx_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout: Any = None,
    require_https: bool = False,
    allowed_hosts: Optional[set[str]] = None,
    allowed_host_suffixes: tuple[str, ...] = (),
    resolve_dns: Optional[bool] = None,
    max_redirects: int = 5,
) -> httpx.Response:
    """Perform an httpx GET with manual per-hop SSRF URL and DNS validation (requires follow_redirects=False)."""
    use_dns = (
        (type(client) is _REAL_HTTPX_ASYNC_CLIENT and getattr(type(client), "get", None) is _REAL_HTTPX_GET)
        if resolve_dns is None
        else bool(resolve_dns)
    )
    current_url = await asyncio.to_thread(
        validate_outbound_url,
        url,
        require_https=require_https,
        allowed_hosts=allowed_hosts,
        allowed_host_suffixes=allowed_host_suffixes,
        resolve_dns=use_dns,
    )
    req_headers = headers
    for hop in range(max_redirects + 1):
        if timeout is not None:
            resp = await client.get(current_url, headers=req_headers, timeout=timeout)
        else:
            resp = await client.get(current_url, headers=req_headers)
        status = getattr(resp, "status_code", 200)
        if status in _REDIRECT_STATUS_CODES:
            if hop >= max_redirects:
                raise SSRFError("For mange omdirigeringer ved hentning af ekstern ressource.")
            resp_headers = getattr(resp, "headers", None) or {}
            loc = str(resp_headers.get("location") or resp_headers.get("Location") or "").strip()
            if not loc:
                raise SSRFError("Omdirigering mangler Location-header.")
            prev_host = (urlsplit(current_url).hostname or "").rstrip(".").lower()
            next_url = urljoin(current_url, loc)
            current_url = await asyncio.to_thread(
                validate_outbound_url,
                next_url,
                require_https=require_https,
                allowed_hosts=allowed_hosts,
                allowed_host_suffixes=allowed_host_suffixes,
                resolve_dns=use_dns,
            )
            next_host = (urlsplit(current_url).hostname or "").rstrip(".").lower()
            if req_headers and next_host != prev_host:
                req_headers = {
                    k: v for k, v in req_headers.items()
                    if k.lower() not in ("authorization", "cookie", "referer")
                }
            continue
        return resp
    raise SSRFError("For mange omdirigeringer ved hentning af ekstern ressource.")


async def safe_httpx_open_stream(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    require_https: bool = False,
    allowed_hosts: Optional[set[str]] = None,
    allowed_host_suffixes: tuple[str, ...] = (),
    resolve_dns: Optional[bool] = None,
    max_redirects: int = 5,
) -> tuple[Any, httpx.Response]:
    """Open a streaming httpx GET response with manual per-hop SSRF URL and DNS validation."""
    use_dns = (
        (type(client) is _REAL_HTTPX_ASYNC_CLIENT and getattr(type(client), "stream", None) is _REAL_HTTPX_STREAM)
        if resolve_dns is None
        else bool(resolve_dns)
    )
    current_url = await asyncio.to_thread(
        validate_outbound_url,
        url,
        require_https=require_https,
        allowed_hosts=allowed_hosts,
        allowed_host_suffixes=allowed_host_suffixes,
        resolve_dns=use_dns,
    )
    req_headers = headers
    for hop in range(max_redirects + 1):
        stream_cm = client.stream("GET", current_url, headers=req_headers) if req_headers is not None else client.stream("GET", current_url)
        resp = await stream_cm.__aenter__()
        status = getattr(resp, "status_code", 200)
        if status in _REDIRECT_STATUS_CODES:
            resp_headers = getattr(resp, "headers", None) or {}
            loc = str(resp_headers.get("location") or resp_headers.get("Location") or "").strip()
            await stream_cm.__aexit__(None, None, None)
            if not loc:
                raise SSRFError("Omdirigering mangler Location-header.")
            if hop >= max_redirects:
                raise SSRFError("For mange omdirigeringer ved hentning af ekstern ressource.")
            prev_host = (urlsplit(current_url).hostname or "").rstrip(".").lower()
            next_url = urljoin(current_url, loc)
            current_url = await asyncio.to_thread(
                validate_outbound_url,
                next_url,
                require_https=require_https,
                allowed_hosts=allowed_hosts,
                allowed_host_suffixes=allowed_host_suffixes,
                resolve_dns=use_dns,
            )
            next_host = (urlsplit(current_url).hostname or "").rstrip(".").lower()
            if req_headers and next_host != prev_host:
                req_headers = {
                    k: v for k, v in req_headers.items()
                    if k.lower() not in ("authorization", "cookie", "referer")
                }
            continue
        return stream_cm, resp
    raise SSRFError("For mange omdirigeringer ved hentning af ekstern ressource.")
