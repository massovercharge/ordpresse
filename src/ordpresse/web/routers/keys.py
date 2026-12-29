"""Router for KOReader Device Provisioning and API Keys Management."""

from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response

from ordpresse.config import get_public_url
from ordpresse.db import Database
from ordpresse.web.plugin_builder import (
    PLUGIN_VERSION,
    build_koplugin_zip,
    slugify_device_name,
)
from ordpresse.web.routers.opds import _resolve_safe_base_url
from ordpresse.web.state import ProvisionKeyPayload

router = APIRouter()


def _validate_endpoint_url(raw_url: str) -> str:
    """Validate KOReader endpoint URL (allows LAN IPs/hosts, rejects unsafe schemes or control chars)."""
    clean = (raw_url or "").strip()
    if any(ch in clean for ch in ("\r", "\n", "\x00")) or any(ch.isspace() for ch in clean):
        raise HTTPException(status_code=400, detail="Endpoint-URL indeholder ugyldige tegn.")
    try:
        parsed = urlsplit(clean)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Ugyldig endpoint-URL.") from exc
    if (parsed.scheme or "").lower() not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Endpoint-URL skal starte med http:// eller https://.")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Endpoint-URL må ikke indeholde indlejrede brugeroplysninger.")
    if not parsed.hostname:
        raise HTTPException(status_code=400, detail="Endpoint-URL mangler et gyldigt værtsnavn.")
    return clean


@router.get("/api/v1/keys")
def get_api_keys():
    """List all registered API keys (LAN-Only, session protected). Never exposes key hashes."""
    with Database() as db:
        return db.list_api_keys()


@router.post("/api/v1/keys/provision")
def provision_api_key(payload: ProvisionKeyPayload, request: Request):
    """
    Generate a new API key for an e-reader device and return a customized ordpresse.koplugin.zip.
    The raw key is only returned inside the zip configuration file and never stored unhashed.
    """
    name = (payload.device_name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Enhedsnavn må ikke være tomt.")

    public_base = get_public_url() or _resolve_safe_base_url(request)
    raw_endpoint = (payload.endpoint_url or "").strip()
    endpoint_url = _validate_endpoint_url(raw_endpoint) if raw_endpoint else f"{public_base}/api/v1/koreader/lookup"
    with Database() as db:
        try:
            raw_key, key_row = db.create_api_key(name, custom_key=payload.custom_key)
        except ValueError as exc:
            msg = str(exc)
            status_code = 409 if "allerede" in msg.lower() else 422
            raise HTTPException(status_code=status_code, detail=msg) from exc
    zip_bytes = build_koplugin_zip(name, raw_key, endpoint_url)
    slug = slugify_device_name(name)

    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="ordpresse-koplugin-{slug}.zip"',
            "X-Plugin-Version": PLUGIN_VERSION,
            "X-Raw-Api-Key": raw_key,
        },
    )


@router.post("/api/v1/keys/{key_id}/revoke")
def revoke_api_key_endpoint(key_id: int):
    """Revoke an active API key, blocking future lookup requests immediately."""
    with Database() as db:
        revoked = db.revoke_api_key(key_id)
    return {"status": "revoked" if revoked else "not_found", "id": key_id}


@router.delete("/api/v1/keys/{key_id}")
def delete_api_key_endpoint(key_id: int):
    """Permanently delete an API key record."""
    with Database() as db:
        deleted = db.delete_api_key(key_id)
    return {"status": "deleted" if deleted else "not_found", "id": key_id}

