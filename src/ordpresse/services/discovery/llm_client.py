"""OpenAI-compatible JSON LLM client using httpx with retry and partial JSON salvage."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
from typing import Any, Callable, Awaitable, Optional
from urllib.parse import urlsplit

import httpx

from ordpresse.net_security import _try_parse_ip_literal

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)
_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_METADATA_HOSTS = {"metadata.google.internal", "169.254.169.254", "metadata"}

LLMCaller = Callable[..., Awaitable[dict[str, Any]]]


class JSONParseError(ValueError):
    """Raised when LLM output cannot be parsed as a valid JSON object."""

    def __init__(self, message: str, *, raw_content: str = "", finish_reason: str | None = None) -> None:
        super().__init__(message)
        self.raw_content = raw_content
        self.finish_reason = finish_reason


class LLMRateLimitError(RuntimeError):
    """Raised immediately on HTTP 429 quota/rate-limit errors so callers fail fast."""


def _is_forbidden_llm_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return bool(ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified)


def validate_llm_base_url(url: str, *, resolve_dns: bool = False) -> str:
    """
    Validate an OpenAI-compatible base URL.
    Allows public HTTPS and private LAN/loopback (e.g. Ollama/vLLM), while blocking
    metadata hostnames and all link-local/multicast/unspecified IPs (including decimal/hex/IPv6-mapped).
    """
    clean = (url or "").strip().rstrip("/")
    if not clean:
        raise ValueError("LLM base URL må ikke være tom.")
    if any(ch in clean for ch in ("\r", "\n", "\x00")) or any(ch.isspace() for ch in clean):
        raise ValueError("LLM base URL indeholder ugyldige tegn.")
    parsed = urlsplit(clean)
    if (parsed.scheme or "").lower() not in ("http", "https"):
        raise ValueError("LLM base URL skal starte med http:// eller https://.")
    if parsed.username or parsed.password:
        raise ValueError("LLM base URL må ikke indeholde indlejrede brugeroplysninger.")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host or host in _METADATA_HOSTS:
        raise ValueError(f"Ugyldigt LLM-værtsnavn: {host!r}")
    ip_lit = _try_parse_ip_literal(host)
    if ip_lit is not None:
        if _is_forbidden_llm_ip(ip_lit):
            raise ValueError(f"Link-local/metadata IP er ikke tilladt som LLM endpoint: {host!r}")
        return clean
    if resolve_dns:
        port = parsed.port or (443 if (parsed.scheme or "").lower() == "https" else 80)
        try:
            addr_info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror:
            addr_info = []
        for _fam, _type, _proto, _cn, sockaddr in addr_info:
            ip_str = sockaddr[0].split("%", 1)[0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if _is_forbidden_llm_ip(ip_obj):
                raise ValueError(f"Værtsnavn opløses til forbudt link-local/metadata IP: {host!r}")
    return clean


def extract_partial_json_array_objects(content: str, array_key: str = "results") -> list[dict[str, Any]]:
    """Salvage complete JSON objects from a truncated array like {\"results\": [{...}, {...}, {\"cand..."""
    without_think = _THINK_BLOCK_RE.sub("", content or "")
    cleaned = _CODE_FENCE_RE.sub("", without_think.strip()).strip()
    if not cleaned:
        return []

    m = re.search(rf'"{re.escape(array_key)}"\s*:\s*\[', cleaned)
    if not m:
        return []

    pos = m.end()
    n = len(cleaned)
    decoder = json.JSONDecoder()
    items: list[dict[str, Any]] = []

    while pos < n:
        while pos < n and cleaned[pos] in " \t\r\n,":
            pos += 1
        if pos >= n or cleaned[pos] == "]":
            break
        if cleaned[pos] != "{":
            break
        try:
            obj, end_pos = decoder.raw_decode(cleaned, pos)
        except json.JSONDecodeError:
            break
        if isinstance(obj, dict):
            items.append(obj)
        pos = end_pos

    return items


def parse_json_object(content: str) -> dict[str, Any]:
    """Parse a JSON object from LLM output, stripping optional think blocks, fences, or prose."""
    without_think = _THINK_BLOCK_RE.sub("", content or "")
    cleaned = _CODE_FENCE_RE.sub("", without_think.strip()).strip()
    if not cleaned:
        raise JSONParseError("LLM returnerede tomt svar.", raw_content="")

    try:
        raw_obj = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end <= start:
            snippet = cleaned[:140].replace("\n", " ")
            raise JSONParseError(f"LLM returnerede ikke-JSON: {snippet!r}", raw_content=cleaned) from exc
        try:
            raw_obj = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as inner_exc:
            snippet = cleaned[start : start + 140].replace("\n", " ")
            raise JSONParseError(f"LLM returnerede ugyldig JSON: {snippet!r}", raw_content=cleaned) from inner_exc

    if not isinstance(raw_obj, dict):
        raise JSONParseError("LLM-svar var ikke et JSON-objekt.", raw_content=cleaned)
    return raw_obj


async def call_json_llm(
    cfg: dict[str, Any],
    *,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.2,
    retries: int = 1,
    timeout: float = 60.0,
    max_tokens: Optional[int] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> dict[str, Any]:
    """Call an OpenAI-compatible chat completions endpoint expecting a single JSON object."""
    if llm_caller is not None:
        return await llm_caller(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    api_key = str(cfg.get("llm_api_key") or "").strip()
    if not api_key:
        raise RuntimeError("LLM API-nøgle mangler.")
    raw_base_url = str(cfg.get("llm_api_base_url") or "https://api.openai.com/v1")
    if transport is None:
        base_url = await asyncio.to_thread(validate_llm_base_url, raw_base_url, resolve_dns=True)
    else:
        base_url = validate_llm_base_url(raw_base_url, resolve_dns=False)
    model = str(cfg.get("llm_model") or "gpt-4o-mini").strip() or "gpt-4o-mini"
    endpoint = f"{base_url}/chat/completions"

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    attempts = max(1, 1 + int(retries))
    last_exc: Optional[Exception] = None
    drop_reasoning = False

    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=10.0),
        "follow_redirects": False,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    async with httpx.AsyncClient(**client_kwargs) as client:
        for attempt in range(attempts):
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
            if attempt > 0:
                messages.append(
                    {
                        "role": "system",
                        "content": (
                            "IMPORTANT: Your previous response was not valid JSON. "
                            "Return ONLY a single valid JSON object with no markdown or commentary."
                        ),
                    }
                )
            payload: dict[str, Any] = {
                "model": model,
                "temperature": temperature,
                "response_format": {"type": "json_object"},
                "messages": messages,
            }
            if max_tokens is not None:
                payload["max_tokens"] = int(max_tokens)
            if "generativelanguage.googleapis.com" in base_url.lower() and not drop_reasoning:
                payload["reasoning_effort"] = "low"

            try:
                resp = await client.post(endpoint, headers=headers, json=payload)
                if (
                    resp.status_code == 400
                    and "reasoning_effort" in payload
                    and "reasoning" in (resp.text or "").lower()
                ):
                    # Model does not support the reasoning_effort parameter: retry once without it
                    drop_reasoning = True
                    payload.pop("reasoning_effort", None)
                    resp = await client.post(endpoint, headers=headers, json=payload)
            except httpx.TimeoutException as exc:
                raise RuntimeError(f"LLM timeout ({timeout:.0f}s)") from exc
            if resp.status_code == 429:
                snippet = (resp.text or "")[:240]
                raise LLMRateLimitError(f"LLM-kvote overskredet (HTTP 429): {snippet}")
            if resp.status_code >= 400:
                snippet = (resp.text or "")[:200]
                raise RuntimeError(f"LLM HTTP {resp.status_code}: {snippet}")

            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                raise JSONParseError("LLM returnerede ingen choices.")
            choice = choices[0]
            finish_reason = choice.get("finish_reason")
            msg = choice.get("message") or {}
            refusal = msg.get("refusal")
            if refusal:
                raise ValueError(f"LLM refusal: {str(refusal)[:140]}")
            raw_content = str(msg.get("content") or "")
            try:
                return parse_json_object(raw_content)
            except JSONParseError as exc:
                exc.finish_reason = finish_reason
                last_exc = exc
                logger.warning(
                    "Discovery LLM JSON parse failed (%d/%d, finish=%s): %s",
                    attempt + 1,
                    attempts,
                    finish_reason,
                    exc,
                )

    assert last_exc is not None
    raise last_exc
