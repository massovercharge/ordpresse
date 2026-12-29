"""Zero-Trust authentication, session security, and Two-Zone network boundary utilities."""

import base64
from collections import defaultdict, deque
import hashlib
import hmac
import ipaddress
import logging
import os
import threading
import time
from typing import Optional

from fastapi import HTTPException, Request

from ordpresse.db import Database

logger = logging.getLogger(__name__)

ORDPRESSE_ADMIN_PASSWORD = os.getenv("ORDPRESSE_ADMIN_PASSWORD", "ordpresse")
if ORDPRESSE_ADMIN_PASSWORD == "ordpresse":
    logger.info("Sikkerhedsmeddelelse: ORDPRESSE_ADMIN_PASSWORD er sat til standard ('ordpresse').")

ORDPRESSE_SECRET_KEY = os.getenv("ORDPRESSE_SECRET_KEY", "").strip()
ORDPRESSE_DISABLE_AUTH = os.getenv("ORDPRESSE_DISABLE_AUTH", "0") == "1"


class AuthRateLimiter:
    """Thread-safe bounded sliding-window rate limiter for authentication attempts."""

    def __init__(self, max_failures: int, window_seconds: int, max_keys: int = 2048):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def _prune_key(self, key: str, now: float) -> deque[float]:
        dq = self._failures[key]
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not dq:
            self._failures.pop(key, None)
        return dq

    def is_blocked(self, key: Optional[str]) -> bool:
        if not key:
            return False
        now = time.monotonic()
        with self._lock:
            if key not in self._failures:
                return False
            dq = self._prune_key(key, now)
            return len(dq) >= self.max_failures

    def record_failure(self, key: Optional[str]) -> None:
        if not key:
            return
        now = time.monotonic()
        with self._lock:
            if key not in self._failures and len(self._failures) >= self.max_keys:
                # Evict stale entries or oldest key to bound memory
                stale = [k for k in list(self._failures.keys()) if not self._prune_key(k, now)]
                if not stale and self._failures:
                    oldest_key = next(iter(self._failures))
                    self._failures.pop(oldest_key, None)
            dq = self._failures[key]
            cutoff = now - self.window_seconds
            while dq and dq[0] < cutoff:
                dq.popleft()
            dq.append(now)

    def clear(self, key: Optional[str]) -> None:
        if not key:
            return
        with self._lock:
            self._failures.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()


LOGIN_RATE_LIMITER = AuthRateLimiter(max_failures=10, window_seconds=300)
API_KEY_RATE_LIMITER = AuthRateLimiter(max_failures=30, window_seconds=300)


def reset_rate_limits() -> None:
    """Clear all authentication rate-limiter buckets (for testing)."""
    LOGIN_RATE_LIMITER.reset()
    API_KEY_RATE_LIMITER.reset()


def _get_signing_secret_and_epoch(db: Optional[Database] = None) -> tuple[str, int]:
    """Return signing secret (env override or persistent random DB secret) and active session epoch."""
    owns_db = db is None
    active_db = db if db is not None else Database()
    try:
        db_secret, epoch = active_db.get_or_create_session_security()
    finally:
        if owns_db:
            active_db.close()
    env_secret = os.getenv("ORDPRESSE_SECRET_KEY", "").strip() or ORDPRESSE_SECRET_KEY
    secret = env_secret if env_secret else db_secret
    return secret, epoch


def create_session_token(db: Optional[Database] = None) -> str:
    """Generate a signed session cookie valid for 30 days: f'{issued_ts}.{epoch}.{hmac_sha256}'."""
    issued_ts = int(time.time())
    secret, epoch = _get_signing_secret_and_epoch(db)
    payload = f"{issued_ts}.{epoch}"
    sig = hmac.new(
        secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token: Optional[str], db: Optional[Database] = None) -> bool:
    """Verify that a session token was signed with active secret, matches epoch, and is not expired."""
    if not token or token.count(".") != 2:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    ts_str, epoch_str, sig = parts
    try:
        issued_ts = int(ts_str)
        token_epoch = int(epoch_str)
    except ValueError:
        return False

    now = int(time.time())
    # Valid for 30 days (30 * 86400 seconds), allow 300s clock drift in future
    if issued_ts > now + 300 or (now - issued_ts) > (30 * 86400):
        return False

    secret, current_epoch = _get_signing_secret_and_epoch(db)
    if token_epoch != current_epoch:
        return False

    expected_sig = hmac.new(
        secret.encode("utf-8"),
        f"{ts_str}.{epoch_str}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def is_https_request(request: Request) -> bool:
    """Return True when the request arrived over HTTPS (directly or via reverse proxy)."""
    if request.url.scheme == "https":
        return True
    xf_proto = request.headers.get("x-forwarded-proto", "")
    first_proto = xf_proto.split(",")[0].strip().lower()
    return first_proto == "https"


_TRUSTED_PROXY_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("172.16.0.0/12"),
)


def _get_extra_trusted_proxies() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.getenv("ORDPRESSE_TRUSTED_PROXIES", "").strip()
    if not raw:
        return []
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning("Ignorerer ugyldig ORDPRESSE_TRUSTED_PROXIES-værdi: %r", token)
    return nets


def _is_trusted_proxy_peer(host: str) -> bool:
    clean = host.strip()
    if not clean:
        return False
    if clean in ("testclient", "localhost"):
        return True
    try:
        ip = ipaddress.ip_address(clean)
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return any(ip in net for net in _TRUSTED_PROXY_NETWORKS) or any(
            ip in net for net in _get_extra_trusted_proxies()
        )
    except ValueError:
        return False


def get_client_ip(request: Request) -> str:
    """Extract client IP, trusting proxy headers only when the immediate peer is a trusted proxy."""
    peer = request.client.host.strip() if request.client and request.client.host else ""
    if peer and _is_trusted_proxy_peer(peer):
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                return parts[-1]
        x_real_ip = request.headers.get("x-real-ip", "").strip()
        if x_real_ip:
            return x_real_ip
    return peer or "unknown"


_LAN_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)


def _is_private_or_loopback_ip(host: str) -> bool:
    clean = host.strip()
    if not clean:
        return False
    if clean in ("testclient", "localhost"):
        return True
    try:
        ip = ipaddress.ip_address(clean)
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return any(ip in net for net in _LAN_NETWORKS)
    except ValueError:
        return False


def is_external_request(request: Request) -> bool:
    """
    Detect whether a request originates externally (e.g. via Cloudflare Tunnel, reverse proxy, or public IP).

    A request is External if:
    1. CF-Connecting-IP or Cf-Ray header is present, OR
    2. X-Forwarded-For header is present and ANY hop is empty, unparseable, or NOT private/loopback, OR
    3. X-Real-IP header is present and its client IP is unparseable or NOT private/loopback, OR
    4. request.client.host is NOT a private/local IP (127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, ::1, or testclient).
    """
    headers = request.headers
    if "cf-connecting-ip" in headers or "cf-ray" in headers:
        return True

    xff = headers.get("x-forwarded-for", "").strip()
    if xff:
        for hop in xff.split(","):
            if not _is_private_or_loopback_ip(hop.strip()):
                return True

    x_real_ip = headers.get("x-real-ip", "").strip()
    if x_real_ip:
        if not _is_private_or_loopback_ip(x_real_ip):
            return True

    client = request.client
    if not client or not client.host:
        return True

    return not _is_private_or_loopback_ip(client.host)


def is_lan_auth_bypassed(request: Request) -> bool:
    """Return True only when ORDPRESSE_DISABLE_AUTH is enabled and the request is in the LAN zone."""
    return bool(ORDPRESSE_DISABLE_AUTH) and not is_external_request(request)


def extract_request_api_key(request: Request) -> Optional[str]:
    """
    Extract API key from X-API-Key header, query param (?api_key=), HTTP Basic Auth, or Bearer.
    Enables seamless authentication for KOReader, CrossPoint OPDS, and curl/scripts.
    """
    # 1. Custom Header
    if "X-API-Key" in request.headers:
        val = request.headers["X-API-Key"].strip()
        if val:
            return val

    # 2. Query Parameter (?api_key= or ?key=)
    if "api_key" in request.query_params:
        val = request.query_params["api_key"].strip()
        if val:
            return val
    if "key" in request.query_params:
        val = request.query_params["key"].strip()
        if val:
            return val

    # 3. HTTP Basic Auth (username or password matching ord_...)
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            username, _, password = decoded.partition(":")
            u_clean = username.strip()
            p_clean = password.strip()
            if u_clean.startswith("ord_"):
                return u_clean
            if p_clean.startswith("ord_"):
                return p_clean
        except Exception:
            pass

    # 4. Bearer token
    if auth_header.lower().startswith("bearer "):
        val = auth_header[7:].strip()
        if val.startswith("ord_"):
            return val

    return None


def verify_api_key(raw_key: Optional[str], db: Database, client_ip: Optional[str] = None) -> dict:
    """
    Verify an X-API-Key header in constant time.
    Enforces rate limiting per client IP when provided.
    Increments lookup_count and sets last_used_at on success.
    Raises HTTPException(401/429) on failure.
    """
    if client_ip and API_KEY_RATE_LIMITER.is_blocked(client_ip):
        raise HTTPException(
            status_code=429,
            detail="For mange fejlede API-nøgleforsøg. Prøv igen senere.",
        )

    if not raw_key or not isinstance(raw_key, str):
        if client_ip:
            API_KEY_RATE_LIMITER.record_failure(client_ip)
        raise HTTPException(status_code=401, detail="Manglende eller ugyldig API-nøgle.")

    clean_key = raw_key.strip()
    if not clean_key.startswith("ord_") or len(clean_key) > 128:
        if client_ip:
            API_KEY_RATE_LIMITER.record_failure(client_ip)
        raise HTTPException(status_code=401, detail="Manglende eller ugyldig API-nøgle.")

    candidate_hash = hashlib.sha256(clean_key.encode("utf-8")).hexdigest()
    key_row = db.get_api_key_by_hash(candidate_hash)

    if not key_row or not key_row.get("is_active"):
        if client_ip:
            API_KEY_RATE_LIMITER.record_failure(client_ip)
        raise HTTPException(status_code=401, detail="Ugyldig eller tilbagekaldt API-nøgle.")

    # Constant-time comparison
    if not hmac.compare_digest(key_row["key_hash"], candidate_hash):
        if client_ip:
            API_KEY_RATE_LIMITER.record_failure(client_ip)
        raise HTTPException(status_code=401, detail="Ugyldig eller tilbagekaldt API-nøgle.")

    if client_ip:
        API_KEY_RATE_LIMITER.clear(client_ip)
    db.record_api_key_usage(key_row["id"])
    return key_row

