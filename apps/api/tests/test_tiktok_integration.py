"""TikTok Shop (CI com Postgres + Redis), com o TikTok simulado: conexão (loja BR escolhida),
webhook com assinatura conferida, pedido pago importado uma vez só (variante pelo SKU) e busca
de pedidos ao abrir Pedidos."""

import hashlib
import hmac
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text

from print3d_api.config import Settings, get_settings
from print3d_api.main import create_app
from print3d_api.services import tiktok as tk_service
from print3d_channels.tiktok import ShopTokens, TikTokShop
from print3d_core.security import TokenVault

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="defina RUN_DB_TESTS=1 (CI)"),
]

H = {"x-admin-token": "t"}
APP_KEY, SECRET = "chave-app", "segredo-app"
API_DIR = Path(__file__).resolve().parents[1]
TABLES = (
    "channel_listings, channel_accounts, integration_settings, notifications, order_events, "
    "order_items, print_jobs, orders, product_images, variants, products, designs"
)


def _pedido(order_id: str, status: str, sku: str) -> dict[str, Any]:
    linha = {"sku_id": "S1", "seller_sku": sku, "product_name": "Chaveiro", "sale_price": "29.90"}
    return {
        "id": order_id,
        "status": status,
        "cpf": "12345678909",
        "line_items": [linha, linha],
        "recipient_address": {"name": "Maria", "postal_code": "18000000", "address_line1": "Rua A"},
    }


class FakeTikTok:
    def __init__(self) -> None:
        self.sku = ""
        self.detail_calls = 0

    def authorization_url(self, state: str) -> str:
        return TikTokShop(APP_KEY, SECRET).authorization_url(state)

    async def exchange_code(self, code: str) -> ShopTokens:
        return ShopTokens("A", "R", datetime.now(UTC) + timedelta(days=7), "Vendedor")

    async def authorized_shops(self, token: str) -> list[dict[str, Any]]:
        return [
            {"id": "1", "name": "Loja US", "cipher": "CUS", "region": "US"},
            {"id": "77", "name": "Loja 3D", "cipher": "CBR", "region": "BR"},
        ]

    async def order_detail(self, token: str, cipher: str, order_id: str) -> dict[str, Any]:
        assert cipher == "CBR"
        self.detail_calls += 1
        return _pedido(order_id, "AWAITING_SHIPMENT", self.sku)

    async def search_orders(
        self, token: str, cipher: str, filters: dict[str, Any], page_token: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        return [
            _pedido("T2", "AWAITING_SHIPMENT", self.sku),
            _pedido("T3", "UNPAID", self.sku),
        ], None


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeTikTok:
    instance = FakeTikTok()

    async def make_client(session: Any) -> FakeTikTok:
        return instance

    monkeypatch.setattr(tk_service, "client", make_client)
    return instance


@pytest.fixture
def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeTikTok
) -> Iterator[TestClient]:
    monkeypatch.setenv("FERNET_KEY", TokenVault.generate_key())
    get_settings.cache_clear()
    command.upgrade(Config(str(API_DIR / "alembic.ini")), "head")
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))
    engine.dispose()
    settings = Settings(
        environment="ci",
        database_url=os.environ["DATABASE_URL"],
        admin_api_token=SecretStr("t"),
        files_dir=str(tmp_path),
    )
    with TestClient(create_app(settings)) as c:
        c.put(
            "/v1/admin/integrations",
            json={
                "values": {
                    "TIKTOK_APP_KEY": APP_KEY,
                    "TIKTOK_APP_SECRET": SECRET,
                    "PUBLIC_API_URL": "https://api.loja.test",
                }
            },
            headers=H,
        )
        yield c
    get_settings.cache_clear()


def _webhook(c: TestClient, payload: dict[str, Any], secret: str = SECRET) -> Any:
    raw = json.dumps(payload).encode()
    sig = hmac.new(secret.encode(), APP_KEY.encode() + raw, hashlib.sha256).hexdigest()
    return c.post(
        "/v1/webhooks/tiktok",
        content=raw,
        headers={"authorization": sig, "content-type": "application/json"},
    )


def test_conecta_e_importa_pedidos(client: TestClient, fake: FakeTikTok) -> None:
    url = client.post("/v1/admin/tiktok/connect", headers=H).json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    page = client.get("/v1/channels/tiktok/callback", params={"code": "C", "state": state})
    assert "Loja 3D" in page.text
    st = client.get("/v1/admin/tiktok/status", headers=H).json()
    assert st["connected"] is True
    assert st["shop"] == "Loja 3D"

    p = client.post(
        "/v1/admin/products",
        json={
            "niche": "chaveiros",
            "category": "chaveiro",
            "title": "Chaveiro com nome",
            "design": {"name": "x", "origin": "parametrico"},
        },
        headers=H,
    ).json()
    variant = client.post(f"/v1/admin/products/{p['id']}/variants", json={}, headers=H).json()
    fake.sku = variant["sku"]

    status_change = {"type": 1, "shop_id": "77", "data": {"order_id": "T1"}}
    assert _webhook(client, status_change, secret="errado").status_code == 401
    unpaid = {**status_change, "data": {"order_id": "T1", "order_status": "UNPAID"}}
    assert _webhook(client, unpaid).status_code == 200
    assert fake.detail_calls == 0
    paid = {**status_change, "data": {"order_id": "T1", "order_status": "AWAITING_SHIPMENT"}}
    _webhook(client, paid)
    _webhook(client, paid)  # reenvio: não duplica

    sync = client.post("/v1/admin/tiktok/orders/sync", headers=H).json()
    assert sync["imported"] == 1  # T2 (T3 não está pago)

    orders = [
        o for o in client.get("/v1/admin/orders", headers=H).json() if o["channel"] == "tiktok"
    ]
    assert len(orders) == 2  # T1 (webhook, uma vez só) e T2 (busca)
    detail = client.get(f"/v1/admin/orders/{orders[0]['id']}", headers=H).json()
    assert detail["customer"] is None
    assert detail["items"][0]["variant_id"] == variant["id"]
    assert detail["items"][0]["quantity"] == 2
