"""Tests des corrections de sécurité (branche security-updates).

Chaque test correspond à une faille trouvée lors des tests OWASP / NIST du 03/12/2026.
"""

import io

import pytest
from httpx import AsyncClient
from PIL import Image
from starlette.requests import Request

from app.core.config import get_settings
from app.core.rate_limit import client_ip
from tests.conftest import login_as

SECRET = "secret_partage_site_backend_au_moins_32_caracteres"


def _png(width: int = 20, height: int = 20, mode: str = "RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, (width, height)).save(buf, "PNG")
    return buf.getvalue()


def _request(direct_ip: str, headers: dict[str, str]) -> Request:
    return Request(
        {
            "type": "http",
            "client": (direct_ip, 1234),
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }
    )


@pytest.fixture
def proxy_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", "127.0.0.1,::1,172.16.0.0/12,10.0.0.0/8")
    monkeypatch.setattr(settings, "SITE_PROXY_SECRET", SECRET)
    return settings


# --- G2 / F1 : adresse inventée par le client dans X-Forwarded-For -------------------------


def test_client_ip_ignores_spoofed_left_entries(proxy_settings):
    # Nginx ajoute la vraie adresse (203.0.113.9) à droite de ce que le client a écrit.
    req = _request("172.18.0.5", {"X-Forwarded-For": "6.6.6.6, 203.0.113.9"})
    assert client_ip(req) == "203.0.113.9"


def test_client_ip_skips_chained_trusted_proxies(proxy_settings):
    # Nginx du VPS (172.18.0.1) puis Nginx du conteneur : on remonte jusqu'au vrai client.
    req = _request("172.18.0.5", {"X-Forwarded-For": "6.6.6.6, 203.0.113.9, 172.18.0.1"})
    assert client_ip(req) == "203.0.113.9"


def test_client_ip_untrusted_sender_header_ignored(proxy_settings):
    req = _request("198.51.100.7", {"X-Forwarded-For": "6.6.6.6"})
    assert client_ip(req) == "198.51.100.7"


def test_client_ip_garbage_value_stops_on_last_proxy(proxy_settings):
    req = _request("172.18.0.5", {"X-Forwarded-For": "pas-une-ip"})
    assert client_ip(req) == "172.18.0.5"


# --- G1 / F2 : adresse du visiteur transmise par le site Next.js ---------------------------


def test_client_ip_uses_site_header_with_valid_secret(proxy_settings):
    req = _request(
        "34.120.0.1",  # serveur Vercel (adresse publique, non fiable par elle-même)
        {"X-CB3-Proxy-Secret": SECRET, "X-CB3-Client-IP": "203.0.113.50"},
    )
    assert client_ip(req) == "203.0.113.50"


def test_client_ip_rejects_wrong_secret(proxy_settings):
    req = _request("34.120.0.1", {"X-CB3-Proxy-Secret": "mauvais", "X-CB3-Client-IP": "203.0.113.50"})
    assert client_ip(req) == "34.120.0.1"


def test_client_ip_rejects_invalid_site_ip(proxy_settings):
    req = _request("34.120.0.1", {"X-CB3-Proxy-Secret": SECRET, "X-CB3-Client-IP": "1.2.3.4; DROP"})
    assert client_ip(req) == "34.120.0.1"


def test_client_ip_site_header_ignored_when_secret_disabled(proxy_settings, monkeypatch):
    monkeypatch.setattr(proxy_settings, "SITE_PROXY_SECRET", "")
    req = _request("34.120.0.1", {"X-CB3-Proxy-Secret": "", "X-CB3-Client-IP": "203.0.113.50"})
    assert client_ip(req) == "34.120.0.1"


# --- G3 / F3 : reçus des donateurs et justificatifs ----------------------------------------


async def _submit_receipt(client: AsyncClient) -> str:
    resp = await client.post(
        "/api/v1/donations/submit-receipt",
        data={
            "montant_fcfa": "10000",
            "moyen": "mobile_money",
            "receipt_reference": "REF-SECU-1",
            "nom": "Donateur",
            "email": "donateur@example.org",
            "pays": "autre",
            "conditions": "true",
            "langue": "fr",
        },
        files={"receipt_file": ("recu.png", _png(), "image/png")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["receipt_media_id"]


@pytest.mark.asyncio
async def test_member_cannot_publish_or_delete_donor_receipt(client: AsyncClient, staff_users):
    receipt_id = await _submit_receipt(client)
    membre_h = await login_as(client, "membre@batack.org", "MembrePass2026!")

    assert (await client.patch(f"/api/v1/media/{receipt_id}", headers=membre_h,
                               json={"is_public": True})).status_code == 403
    assert (await client.delete(f"/api/v1/media/{receipt_id}", headers=membre_h)).status_code == 403
    # Le reçu reste privé
    assert (await client.get(f"/api/v1/media/files/{receipt_id}")).status_code == 401


@pytest.mark.asyncio
async def test_donor_receipt_never_public_nor_deletable(client: AsyncClient, staff_users):
    receipt_id = await _submit_receipt(client)
    admin_h = await login_as(client, "admin@batack.org", "AdminPass2026!")

    pub = await client.patch(f"/api/v1/media/{receipt_id}", headers=admin_h, json={"is_public": True})
    assert pub.status_code == 400
    # Relié au registre : suppression refusée, la chaîne reste intègre
    assert (await client.delete(f"/api/v1/media/{receipt_id}", headers=admin_h)).status_code == 409
    integrity = (await client.get("/api/v1/registry/verify-integrity", headers=admin_h)).json()
    assert integrity["valid"] is True


@pytest.mark.asyncio
async def test_member_can_still_manage_photos(client: AsyncClient, staff_users):
    membre_h = await login_as(client, "membre@batack.org", "MembrePass2026!")
    up = await client.post(
        "/api/v1/media/upload",
        headers=membre_h,
        files={"file": ("photo.png", _png(), "image/png")},
        data={"category": "photo"},
    )
    assert up.status_code == 201
    assert (await client.delete(f"/api/v1/media/{up.json()['id']}", headers=membre_h)).status_code == 200


# --- G13 : image géante ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decompression_bomb_rejected_cleanly(client: AsyncClient, staff_users):
    membre_h = await login_as(client, "membre@batack.org", "MembrePass2026!")
    bomb = _png(40000, 40000, mode="1")
    resp = await client.post(
        "/api/v1/media/upload",
        headers=membre_h,
        files={"file": ("bombe.png", bomb, "image/png")},
        data={"category": "photo"},
    )
    assert resp.status_code == 400


# --- G15 : formules Excel dans l'export CSV --------------------------------------------------


@pytest.mark.asyncio
async def test_csv_export_neutralises_formulas(client: AsyncClient, staff_users):
    membre_h = await login_as(client, "membre@batack.org", "MembrePass2026!")
    admin_h = await login_as(client, "admin@batack.org", "AdminPass2026!")
    created = await client.post(
        "/api/v1/registry/entries",
        headers=membre_h,
        json={
            "entry_date": "2026-12-01",
            "label": '=HYPERLINK("http://exemple.invalid","x")',
            "account": "Caisse",
            "direction": "entree",
            "amount": "1.00",
            "currency": "EUR",
        },
    )
    assert created.status_code == 201
    csv_text = (await client.get("/api/v1/registry/export", headers=admin_h, params={"fmt": "csv"})).text
    assert "'=HYPERLINK" in csv_text
    assert ";=HYPERLINK" not in csv_text


# --- G10 : mots de passe courants (NIST SP 800-63B) ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("weak", ["Password1234", "Azerty2026!!", "123456789012", "Batack2026!!"])
async def test_common_passwords_rejected(client: AsyncClient, staff_users, weak):
    admin_h = await login_as(client, "admin@batack.org", "AdminPass2026!")
    resp = await client.post(
        "/api/v1/users",
        headers=admin_h,
        json={"email": "nouveau@batack.org", "full_name": "Nouveau", "role": "membre", "password": weak},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_strong_password_still_accepted(client: AsyncClient, staff_users):
    admin_h = await login_as(client, "admin@batack.org", "AdminPass2026!")
    resp = await client.post(
        "/api/v1/users",
        headers=admin_h,
        json={"email": "nouveau@batack.org", "full_name": "Nouveau", "role": "membre",
              "password": "Manguier-Ombre-47-Pluie"},
    )
    assert resp.status_code == 201
