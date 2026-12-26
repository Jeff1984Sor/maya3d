"""Mercado Livre (CI com Postgres + Redis), com o ML simulado: conexão por OAuth, anúncio com
tarifa real, pedido pago importado sem contato fora da plataforma e pergunta respondida."""

import base64
import io
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import create_engine, text

from print3d_api.config import Settings, get_settings
from print3d_api.main import create_app
from print3d_api.services import mercadolivre as ml_service
from print3d_channels.mercadolivre import Category, ListingFee, MercadoLivreError, Tokens
from print3d_core.security import TokenVault

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="defina RUN_DB_TESTS=1 (CI)"),
]

H = {"x-admin-token": "t"}
API_DIR = Path(__file__).resolve().parents[1]
TABLES = (
    "marketplace_questions, channel_listings, channel_accounts, integration_settings, "
    "notifications, order_events, order_items, print_jobs, orders, product_images, variants, "
    "products, designs, materials"
)


class FakeML:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.answers: list[tuple[int, str]] = []
        self.fail_item = False
        self.resources: dict[str, dict[str, Any]] = {}
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.descriptions: list[str] = []

    async def exchange_code(self, code: str, redirect_uri: str, verifier: str) -> Tokens:
        assert redirect_uri == "https://api.loja.test/v1/channels/mercadolivre/callback"
        assert verifier
        return Tokens("ACC", "REF", datetime.now(UTC) + timedelta(hours=6), "777")

    async def refresh(self, refresh_token: str) -> Tokens:
        return Tokens("ACC2", "REF2", datetime.now(UTC) + timedelta(hours=6), "777")

    async def me(self, token: str) -> dict[str, Any]:
        return {"id": 777, "nickname": "LOJA3D"}

    async def item_call(
        self, token: str, method: str, path: str, body: Any = None, version: str | None = None
    ) -> Any:
        self.updates.append((path, {"method": method, "body": body, "version": version}))
        if path.endswith("/price-per-quantity") and method == "POST" and not version:
            return {"status": 400, "version": None, "data": {"message": "x-version obrigatório"}}
        return {"status": 200, "version": "7", "data": {"ok": method}}

    async def is_user_products_seller(self, token: str) -> bool:
        return False

    async def predict_category(self, token: str, title: str) -> Category:
        return Category("MLB1", "Chaveiros", None)

    async def listing_fee(self, token: str, **kwargs: Any) -> ListingFee:
        return ListingFee("gold_special", Decimal("4.20"), Decimal("12"), Decimal("0"))

    async def required_attributes(self, token: str, category_id: str) -> list[dict[str, Any]]:
        return [{"id": "BRAND", "name": "Marca"}]

    async def category_attributes(self, token: str, category_id: str) -> list[dict[str, Any]]:
        return [
            {"id": "BRAND", "name": "Marca", "tags": {"required": True}},
            {"id": "MATERIAL", "name": "Material", "value_type": "string", "tags": {}},
            {"id": "ITEM_CONDITION", "name": "Condição", "tags": {"hidden": True}},
            {
                "id": "COLOR",
                "name": "Cor",
                "tags": {"allow_variations": True, "variation_attribute": True},
            },
            {
                "id": "EMPTY_GTIN_REASON",
                "name": "Motivo de GTIN vazio",
                "value_type": "list",
                "values": [{"id": "17055160", "name": "O produto não tem código cadastrado"}],
                "tags": {"conditional_required": True},
            },
        ]

    async def create_item(self, token: str, item: dict[str, Any]) -> dict[str, Any]:
        if self.fail_item:
            raise MercadoLivreError("Validation error", 400, ["COLOR obrigatório"])
        self.items.append(item)
        item_id = "MLB999" if len(self.items) == 1 else f"MLB{1000 + len(self.items)}"
        return {"id": item_id, "permalink": f"https://produto.mercadolivre.com.br/{item_id}"}

    async def upload_picture(self, token: str, image: bytes, filename: str) -> str:
        assert image.startswith(b"\xff\xd8")
        return "PIC1"

    async def set_description(self, token: str, item_id: str, text: str) -> None:
        self.descriptions.append(text)

    async def update_description(self, token: str, item_id: str, text: str) -> None:
        self.descriptions.append(text)

    async def change_listing_type(self, token: str, item_id: str, listing_type: str) -> None:
        self.updates.append((item_id, {"listing_type": listing_type}))

    async def update_item(
        self, token: str, item_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        self.updates.append((item_id, changes))
        return {"id": item_id, **changes}  # o ML devolve o item já alterado

    async def get(self, token: str, resource: str) -> dict[str, Any]:
        if resource.startswith("/items/"):
            return self.resources.get(resource, {"listing_type_id": "gold_special"})
        if resource not in self.resources:
            raise MercadoLivreError("not_found", 404, [])
        return self.resources[resource]

    async def answer(self, token: str, question_id: int, text: str) -> None:
        self.answers.append((question_id, text))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeML:
    instance = FakeML()

    async def make_client(session: Any) -> FakeML:
        return instance

    monkeypatch.setattr(ml_service, "client", make_client)
    return instance


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeML) -> Iterator[TestClient]:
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
                    "ML_CLIENT_ID": "123",
                    "ML_CLIENT_SECRET": "segredo",
                    "PUBLIC_API_URL": "https://api.loja.test",
                    "PUBLIC_STORE_URL": "https://loja.test",
                }
            },
            headers=H,
        )
        yield c
    get_settings.cache_clear()


def _connect(c: TestClient) -> None:
    url = c.post("/v1/admin/mercadolivre/connect", headers=H).json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    page = c.get("/v1/channels/mercadolivre/callback", params={"code": "C", "state": state})
    assert page.status_code == 200, page.text
    assert "LOJA3D" in page.text


def _product_with_photo(c: TestClient) -> tuple[int, int]:
    p = c.post(
        "/v1/admin/products",
        json={
            "niche": "chaveiros",
            "category": "chaveiro",
            "title": "Chaveiro com nome",
            "design": {"name": "x", "origin": "parametrico"},
        },
        headers=H,
    ).json()
    vid = c.post(f"/v1/admin/products/{p['id']}/variants", json={}, headers=H).json()["id"]
    buf = io.BytesIO()
    Image.new("RGB", (200, 200), (10, 10, 10)).save(buf, "PNG")
    c.post(
        f"/v1/admin/products/{p['id']}/images", files={"file": ("a.png", buf.getvalue())}, headers=H
    )
    return int(p["id"]), int(vid)


def test_conecta_anuncia_importa_pedido_e_responde(client: TestClient, fake: FakeML) -> None:
    status = client.get("/v1/admin/mercadolivre/status", headers=H).json()
    assert status["configured"] is True
    assert status["connected"] is False
    _connect(client)
    assert client.get("/v1/admin/mercadolivre/status", headers=H).json()["nickname"] == "LOJA3D"
    # callback reaproveitado não vale (state é de uso único)
    assert (
        client.get(
            "/v1/channels/mercadolivre/callback", params={"code": "C", "state": "x"}
        ).status_code
        == 400
    )

    pid, vid = _product_with_photo(client)
    prev = client.post(
        "/v1/admin/mercadolivre/preview", json={"variant_id": vid, "price": "39.90"}, headers=H
    ).json()
    assert prev["fee"] == "4.20"
    assert prev["net"] == "35.70"

    listing = client.post(
        "/v1/admin/mercadolivre/listings", json={"variant_id": vid, "price": "39.90"}, headers=H
    ).json()
    assert listing["status"] == "publicado"
    assert listing["external_id"] == "MLB999"
    assert fake.items[0]["pictures"][0]["source"].startswith("https://loja.test/m/media/")
    assert "MATERIAL" in fake.descriptions[0]  # bloco padrão (medidas quando há dims)

    fake.fail_item = True
    failed = client.post(
        "/v1/admin/mercadolivre/listings", json={"variant_id": vid, "price": "39.90"}, headers=H
    ).json()
    assert failed["status"] == "erro"
    assert "COLOR obrigatório" in failed["last_error"]

    fake.resources["/orders/5001"] = {
        "id": 5001,
        "status": "paid",
        "order_items": [
            {
                "item": {"id": "MLB999", "title": "Chaveiro com nome"},
                "quantity": 3,
                "unit_price": 39.9,
            }
        ],
    }
    note = {"topic": "orders_v2", "resource": "/orders/5001", "user_id": 777, "application_id": 123}
    assert client.post("/v1/webhooks/mercadolivre", json=note).json() == {"status": "recebida"}
    client.post("/v1/webhooks/mercadolivre", json=note)  # reenvio: não duplica
    orders = [
        o
        for o in client.get("/v1/admin/orders", headers=H).json()
        if o["channel"] == "mercadolivre"
    ]
    assert len(orders) == 1
    detail = client.get(f"/v1/admin/orders/{orders[0]['id']}", headers=H).json()
    assert detail["customer"] is None  # sem contato fora da plataforma
    assert detail["items"][0]["variant_id"] == vid

    other = {**note, "user_id": 1, "resource": "/orders/9"}
    client.post("/v1/webhooks/mercadolivre", json=other)  # outra conta: ignorada

    fake.resources["/questions/88"] = {
        "id": 88,
        "item_id": "MLB999",
        "text": "Tem azul?",
        "status": "UNANSWERED",
    }
    client.post(
        "/v1/webhooks/mercadolivre",
        json={
            "topic": "questions",
            "resource": "/questions/88",
            "user_id": 777,
            "application_id": 123,
        },
    )
    q = client.get("/v1/admin/mercadolivre/questions", headers=H).json()[0]
    assert (q["text"], q["product_id"], q["status"]) == ("Tem azul?", pid, "pendente")
    done = client.post(
        f"/v1/admin/mercadolivre/questions/{q['id']}/answer", json={"text": "Temos sim!"}, headers=H
    ).json()
    assert done["status"] == "respondida"
    assert fake.answers == [(88, "Temos sim!")]

    refreshed = client.post(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/refresh", headers=H
    ).json()
    assert refreshed == {"listing_id": listing["id"], "pictures": 1}
    sent = fake.updates.pop()
    assert sent[1]["pictures"][0]["source"].startswith("https://loja.test/m/media/")
    assert "CUIDADOS" in fake.descriptions[-1]

    premium = client.put(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/listing-type",
        json={"listing_type": "gold_pro"},
        headers=H,
    ).json()
    assert premium["listing_type"] == "gold_pro"
    assert fake.updates.pop() == ("MLB999", {"listing_type": "gold_pro"})

    priced = client.put(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/price",
        json={"price": "27.90"},
        headers=H,
    ).json()
    assert priced == {"listing_id": listing["id"], "price": "27.9"}
    assert fake.updates.pop() == ("MLB999", {"price": 27.9})

    free = client.put(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/free-shipping",
        json={"enabled": True},
        headers=H,
    ).json()
    assert free == {"listing_id": listing["id"], "free_shipping": True}
    assert fake.updates.pop() == ("MLB999", {"shipping": {"mode": "me2", "free_shipping": True}})

    active = client.put(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/status",
        json={"status": "active"},
        headers=H,
    ).json()
    assert active == {"listing_id": listing["id"], "status": "active"}
    assert fake.updates.pop() == ("MLB999", {"status": "active"})
    bad = client.put(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/status",
        json={"status": "closed"},
        headers=H,
    )
    assert bad.status_code == 422  # encerrar é definitivo: não passa por aqui

    api = f"/v1/admin/mercadolivre/listings/{listing['id']}/api"
    got = client.post(api, json={"sub": "/prices"}, headers=H).json()
    assert got == {"ok": True, "status": 200, "version": "7", "data": {"ok": "GET"}}
    no_version = client.post(
        api, json={"method": "POST", "sub": "/prices/price-per-quantity", "body": {}}, headers=H
    ).json()
    assert no_version["ok"] is False
    assert no_version["status"] == 400
    assert no_version["data"] == {"message": "x-version obrigatório"}
    fake.updates.clear()
    # fora da lista: título, preço, outros recursos e métodos não passam
    for blocked in (
        {"method": "PUT", "sub": "", "body": {"title": "x"}},
        {"method": "DELETE", "sub": ""},
        {"method": "GET", "sub": "/description"},
        {"method": "POST", "sub": "/../users"},
    ):
        assert client.post(api, json=blocked, headers=H).status_code == 422
    assert fake.updates == []

    fake.resources["/items/MLB999"] = {
        "category_id": "MLB1",
        "title": "Chaveiro",
        "status": "active",
        "attributes": [{"id": "BRAND", "name": "Marca", "value_name": "Loja"}],
    }
    ficha = client.get(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/attributes", headers=H
    ).json()
    assert [m["id"] for m in ficha["missing"]] == ["MATERIAL", "EMPTY_GTIN_REASON"]
    assert ficha["missing"][1]["values"][0]["id"] == "17055160"
    assert ficha["performance"] is None  # 404 do ML: nota ainda não calculada
    gravado = client.put(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/attributes",
        json={"attributes": [{"id": "MATERIAL", "value_name": "PLA"}]},
        headers=H,
    ).json()
    assert gravado == {"listing_id": listing["id"], "saved": ["MATERIAL"]}
    assert fake.updates.pop() == (
        "MLB999",
        {"attributes": [{"id": "MATERIAL", "value_name": "PLA"}]},
    )
    vazio = client.put(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/attributes",
        json={"attributes": [{"id": "MATERIAL"}]},
        headers=H,
    )
    assert vazio.status_code == 422
    del fake.resources["/items/MLB999"]

    # cores: cada cor é um item da mesma família, com a foto colorida
    fake.fail_item = False
    fake.resources["/items/MLB999"] = {
        "family_name": "Chaveiro com nome",
        "category_id": "MLB1",
        "price": 30.0,
        "currency_id": "BRL",
        "buying_mode": "buy_it_now",
        "condition": "new",
        "listing_type_id": "gold_special",
        "available_quantity": 50,
        "shipping": {"free_shipping": True},
        "pictures": [{"id": "P1"}, {"id": "P2"}, {"id": "P3"}],
        "attributes": [
            {"id": "BRAND", "value_name": "Loja"},
            {"id": "COLOR", "value_name": "Preto"},
            {"id": "ITEM_CONDITION", "value_name": "Novo"},
        ],
    }
    fake.resources["/items/MLB999/description"] = {"plain_text": "Descrição"}
    img = base64.b64encode(b"\xff\xd8" + b"0" * 200).decode()
    colors_url = f"/v1/admin/mercadolivre/listings/{listing['id']}/colors"
    cor = client.post(colors_url, json={"color": "Azul", "image_base64": img}, headers=H)
    assert cor.status_code == 200, cor.text
    assert cor.json()["color"] == "Azul"
    novo = fake.items[-1]
    assert novo["family_name"] == "Chaveiro com nome"
    assert "title" not in novo
    assert novo["pictures"] == [{"id": "PIC1"}, {"id": "P2"}]
    assert {"id": "COLOR", "value_name": "Azul"} in novo["attributes"]
    assert [a["id"] for a in novo["attributes"]] == ["BRAND", "COLOR"]
    assert novo["shipping"]["free_shipping"] is True
    assert fake.descriptions[-1] == "Descrição"
    for color, code in (("Azul", 409), ("Preto", 422), ("Bege", 422)):
        again = client.post(colors_url, json={"color": color, "image_base64": img}, headers=H)
        assert again.status_code == code, color
    from_copy = client.post(
        f"/v1/admin/mercadolivre/listings/{cor.json()['id']}/colors",
        json={"color": "Rosa", "image_base64": img},
        headers=H,
    )
    assert from_copy.status_code == 409  # cor nova só a partir do anúncio original
    del fake.resources["/items/MLB999"]

    closed = client.delete(f"/v1/admin/mercadolivre/listings/{listing['id']}", headers=H).json()
    assert closed["status"] == "encerrado"
    assert fake.updates == [("MLB999", {"status": "closed"}), ("MLB999", {"deleted": "true"})]
    gone = client.put(
        f"/v1/admin/mercadolivre/listings/{listing['id']}/free-shipping",
        json={"enabled": True},
        headers=H,
    )
    assert gone.status_code == 409  # encerrado não recebe frete grátis


def test_sem_https_nao_conecta(client: TestClient) -> None:
    client.put(
        "/v1/admin/integrations",
        json={"values": {"PUBLIC_API_URL": "http://2.25.130.240:39000"}},
        headers=H,
    )
    res = client.post("/v1/admin/mercadolivre/connect", headers=H)
    assert res.status_code == 503
    assert "HTTPS" in res.json()["detail"]
