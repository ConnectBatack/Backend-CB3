"""Tests des corrections de sécurité (branche security-updates).

Chaque test correspond à une faille trouvée lors des tests OWASP / NIST du 03/12/2026.
"""

import io
import struct
import zlib
from decimal import Decimal

import pytest
from httpx import AsyncClient
from PIL import Image
from starlette.requests import Request

from app.core.config import get_settings
from app.core.rate_limit import client_ip
from app.models.enums import LedgerStatus
from tests.conftest import login_as

SECRET = "secret_partage_site_backend_au_moins_32_caracteres"


def _png(width: int = 20, height: int = 20) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height)).save(buf, "PNG")
    return buf.getvalue()


def _png_bomb(width: int = 40000, height: int = 40000) -> bytes:
    """En-tête PNG annonçant une image géante, sans l'allouer en mémoire (quelques octets)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"\x00" * 64))
        + chunk(b"IEND", b"")
    )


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


def test_short_site_secret_refused_at_startup(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "SITE_PROXY_SECRET", "trop-court")
    with pytest.raises(RuntimeError):
        settings.validate_startup_security()


# --- G4 : transferts contresignés, les deux écritures ensemble ------------------------------


async def _create_transfer(client: AsyncClient, tres_h: dict[str, str]) -> str:
    resp = await client.post(
        "/api/v1/transfers",
        headers=tres_h,
        json={
            "source_account": "Banque du COVIDEBA",
            "destination_account": "Caisse",
            "amount": "100.00",
            "currency": "EUR",
            "reason": "Avance pour essai",
            "transfer_date": "2026-12-01",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _transfer_entries(client: AsyncClient, admin_h: dict[str, str], transfer_id: str) -> list[dict]:
    items = (await client.get("/api/v1/registry/entries", headers=admin_h)).json()["items"]
    return sorted((e for e in items if e["transfer_id"] == transfer_id), key=lambda e: e["entry_number"])


async def _balances(client: AsyncClient, admin_h: dict[str, str]) -> dict[str, str]:
    return (await client.get("/api/v1/registry/summary", headers=admin_h)).json()["balances_by_account_eur"]


@pytest.mark.asyncio
async def test_transfer_legs_are_validated_together(client: AsyncClient, staff_users):
    tres_h = await login_as(client, "tresorier@batack.org", "TresorierPass2026!")
    admin_h = await login_as(client, "admin@batack.org", "AdminPass2026!")
    tid = await _create_transfer(client, tres_h)

    legs = await _transfer_entries(client, admin_h, tid)
    assert [e["status"] for e in legs] == [LedgerStatus.A_CONTRESIGNER.value] * 2
    assert "Caisse" not in await _balances(client, admin_h)

    # Contresigner l'ENTRÉE (2e écriture) contresigne aussi la sortie
    assert (await client.post(f"/api/v1/registry/entries/{legs[1]['id']}/validate", headers=admin_h)).status_code == 200
    legs = await _transfer_entries(client, admin_h, tid)
    assert [e["status"] for e in legs] == [LedgerStatus.VALIDEE.value] * 2
    balances = await _balances(client, admin_h)
    assert Decimal(balances["Caisse"]) == Decimal("100.00")
    assert Decimal(balances["Banque du COVIDEBA"]) == Decimal("-100.00")
    # Plus rien à contresigner sur ce transfert
    again = await client.post(f"/api/v1/registry/entries/{legs[0]['id']}/validate", headers=admin_h)
    assert again.status_code == 409
    integrity = (await client.get("/api/v1/registry/verify-integrity", headers=admin_h)).json()
    assert integrity["valid"] is True


@pytest.mark.asyncio
async def test_transfer_legs_are_rejected_together_and_cannot_be_repaid(client: AsyncClient, staff_users):
    tres_h = await login_as(client, "tresorier@batack.org", "TresorierPass2026!")
    admin_h = await login_as(client, "admin@batack.org", "AdminPass2026!")
    tid = await _create_transfer(client, tres_h)
    legs = await _transfer_entries(client, admin_h, tid)

    rej = await client.post(
        f"/api/v1/registry/entries/{legs[0]['id']}/reject", headers=admin_h, json={"reason": "Pas de pièce"}
    )
    assert rej.status_code == 200
    legs = await _transfer_entries(client, admin_h, tid)
    assert [e["status"] for e in legs] == [LedgerStatus.REJETEE.value] * 2
    assert "Caisse" not in await _balances(client, admin_h)
    assert (await client.post(f"/api/v1/transfers/{tid}/repay", headers=tres_h)).status_code == 409


@pytest.mark.asyncio
async def test_repayment_requires_countersigned_transfer(client: AsyncClient, staff_users):
    tres_h = await login_as(client, "tresorier@batack.org", "TresorierPass2026!")
    tid = await _create_transfer(client, tres_h)
    # Transfert encore en attente : on ne rembourse pas un transfert qui n'a pas eu lieu
    assert (await client.post(f"/api/v1/transfers/{tid}/repay", headers=tres_h)).status_code == 409


@pytest.mark.asyncio
async def test_rejected_repayment_can_be_requested_again(client: AsyncClient, staff_users):
    tres_h = await login_as(client, "tresorier@batack.org", "TresorierPass2026!")
    admin_h = await login_as(client, "admin@batack.org", "AdminPass2026!")
    tid = await _create_transfer(client, tres_h)
    legs = await _transfer_entries(client, admin_h, tid)
    await client.post(f"/api/v1/registry/entries/{legs[0]['id']}/validate", headers=admin_h)

    first = await client.post(f"/api/v1/transfers/{tid}/repay", headers=tres_h)
    assert first.status_code == 200
    assert first.json()["is_repaid"] is False
    # Une 2e demande pendant que la 1re attend : refusée
    assert (await client.post(f"/api/v1/transfers/{tid}/repay", headers=tres_h)).status_code == 409

    legs = await _transfer_entries(client, admin_h, tid)
    repay_leg = legs[2]
    rej = await client.post(
        f"/api/v1/registry/entries/{repay_leg['id']}/reject", headers=admin_h, json={"reason": "Argent pas revenu"}
    )
    assert rej.status_code == 200
    transfers = (await client.get("/api/v1/transfers", headers=admin_h)).json()
    assert next(t for t in transfers if t["id"] == tid)["is_repaid"] is False

    # Remboursement rejeté : il peut être redemandé, puis contresigné
    second = await client.post(f"/api/v1/transfers/{tid}/repay", headers=tres_h)
    assert second.status_code == 200
    legs = await _transfer_entries(client, admin_h, tid)
    assert len(legs) == 6
    assert (await client.post(f"/api/v1/registry/entries/{legs[4]['id']}/validate", headers=admin_h)).status_code == 200
    transfers = (await client.get("/api/v1/transfers", headers=admin_h)).json()
    assert next(t for t in transfers if t["id"] == tid)["is_repaid"] is True
    balances = await _balances(client, admin_h)
    assert Decimal(balances["Caisse"]) == Decimal("0.00")
    assert Decimal(balances["Banque du COVIDEBA"]) == Decimal("0.00")
    assert (await client.post(f"/api/v1/transfers/{tid}/repay", headers=tres_h)).status_code == 409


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
    bomb = _png_bomb()
    assert len(bomb) < 200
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
