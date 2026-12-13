"""Amazon no serviço, com a Amazon e o banco simulados: travas, prévia sem efeito e publicação."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from print3d_api.models import ChannelFeeBand, ChannelListing, Design, Product, Variant
from print3d_api.services import amazon as az
from print3d_api.services import audit, catalog, content, integrations, pricing
from print3d_channels.amazon import (
    MARKETPLACE_BR,
    AmazonError,
    Issue,
    Participation,
    ProductType,
    Submission,
)

SETTINGS = {
    "AMAZON_CLIENT_ID": "id",
    "AMAZON_CLIENT_SECRET": "s",
    "AMAZON_REFRESH_TOKEN": "r",
    "AMAZON_SELLER_ID": "SELLER",
    "AMAZON_BRAND": "",
    "AMAZON_HANDLING_DAYS": "4",
    "AMAZON_SHIPPING_COST": "19,90",
    "PUBLIC_STORE_URL": "https://loja.test",
}
NAMES = (
    "item_name",
    "brand",
    "product_description",
    "purchasable_offer",
    "main_product_image_locator",
    "fulfillment_availability",
    az.GTIN_EXEMPTION,
)
SCHEMA = {"properties": {n: {} for n in NAMES}, "required": ["item_name"]}
VALID = Submission("VALID", (), None)
ACCEPTED = Submission("ACCEPTED", (), "B0X")
INVALID = Submission("INVALID", (Issue("1", "falta a isenção", "ERROR"),), None)


class FakeAmazon:
    def __init__(self) -> None:
        self.calls: list[bool] = []
        self.check = VALID
        self.item: dict[str, Any] | None = None
        self.blocked: list[str] = []
        self.fee: Decimal | None = None
        self.accounts = [Participation(MARKETPLACE_BR, "Loja", True, False)]

    async def participations(self) -> list[Participation]:
        return self.accounts

    async def search_product_types(self, item_name: str) -> list[ProductType]:
        return [ProductType("ORNAMENT", "Enfeite")]

    async def product_type_schema(self, product_type: str) -> dict[str, Any]:
        return SCHEMA

    async def restrictions(self, asin: str) -> list[str]:
        return self.blocked

    async def put_listing(
        self, sku: str, product_type: str, attributes: Any, *, validate_only: bool
    ) -> Submission:
        self.calls.append(validate_only)
        return self.check if validate_only else ACCEPTED

    async def get_listing(self, sku: str) -> dict[str, Any] | None:
        return self.item

    async def fee_estimate(self, price: Decimal, **_: Any) -> Decimal:
        if self.fee is None:
            raise AmazonError("sem estimativa")
        return self.fee


class FakeSession:
    def __init__(self) -> None:
        self.design = Design(id=1, ip_status="aprovado")
        self.product = Product(
            id=2,
            design_id=1,
            title="Enfeite de mesa",
            description="Bonito",
            status="ativo",
            guardian_status="aprovado",
            disclaimers=[],
            attribution_required=False,
        )
        self.variant = Variant(
            id=3, product_id=2, sku="BRI-00002-01", dims_mm=[40, 90, 120], grams_by_material=None
        )
        self.listing: ChannelListing | None = None

    async def get(self, model: Any, _key: int) -> Any:
        return {
            Design: self.design,
            Product: self.product,
            Variant: self.variant,
            ChannelListing: self.listing,
        }[model]

    async def scalar(self, stmt: Any) -> Any:
        return self.listing if "FROM channel_listings" in str(stmt) else None

    async def scalars(self, _stmt: Any) -> Any:
        band = ChannelFeeBand(
            channel="amazon",
            category=None,
            min_price=Decimal(0),
            max_price=None,
            commission_rate=Decimal("0.15"),
            fixed_fee=Decimal(0),
        )
        return SimpleNamespace(all=lambda: [band])

    def add(self, row: Any) -> None:
        self.listing = row

    async def commit(self) -> None: ...


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> FakeSession:
    async def load(_s: Any) -> dict[str, str]:
        return SETTINGS

    async def images(_s: Any, _p: int) -> list[Any]:
        return [SimpleNamespace(key="media/produtos/2/a.webp")]

    async def quote(_s: Any, _p: int, _v: int, channels: list[str]) -> Any:
        row = {"channel": channels[0], "price": "59.90", "commission": "8.99", "fixed_fee": "0"}
        return SimpleNamespace(ready=True, quotes=[row], cost_total=Decimal("20"))

    async def nothing(*_: Any, **__: Any) -> None: ...

    monkeypatch.setattr(integrations, "load", load)
    monkeypatch.setattr(content, "images_of", images)
    monkeypatch.setattr(catalog, "quote_variant", quote)
    monkeypatch.setattr(audit, "record", nothing)
    monkeypatch.setattr(az, "_main_photo", lambda _key: (True, "Azul"))
    return FakeSession()


@pytest.fixture
def amazon(monkeypatch: pytest.MonkeyPatch) -> FakeAmazon:
    fake = FakeAmazon()

    async def client(_s: Any) -> FakeAmazon:
        return fake

    monkeypatch.setattr(az, "client", client)
    return fake


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_previa_usa_preco_do_canal_e_nao_publica(db: Any, amazon: FakeAmazon) -> None:
    out = run(az.preview(db, 3))
    assert amazon.calls == [True]
    assert db.listing is None
    assert out["price"] == "59.90"
    assert (out["fee"], out["fee_source"]) == ("8.99", "tabela")
    assert (out["shipping"], out["profit"]) == ("19.90", "11.01")
    assert out["publishable"] is True
    attrs = out["payload"]["attributes"]
    assert attrs["brand"][0]["value"] == "Genérico"  # marca vazia = sem marca
    assert attrs["fulfillment_availability"][0]["lead_time_to_ship_max_days"] == 4
    assert attrs[az.GTIN_EXEMPTION][0]["value"] is True
    photo = attrs["main_product_image_locator"][0]["media_location"]
    assert photo == "https://loja.test/m/media/produtos/2/a-branco.jpg"
    assert "PRAZO" not in attrs["product_description"][0]["value"]


def test_foto_sem_fundo_liso_impede_publicar(
    db: Any, amazon: FakeAmazon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(az, "_main_photo", lambda _key: (False, None))
    out = run(az.preview(db, 3))
    assert out["publishable"] is False
    assert any("fundo branco" in w for w in out["warnings"])
    with pytest.raises(az.AmazonServiceError, match="fundo branco"):
        run(az.publish(db, 3))
    assert amazon.calls == [True]  # só a prévia


def test_titulo_nao_repete_o_tamanho(db: Any, amazon: FakeAmazon) -> None:
    db.variant.size_label = "13 cm"
    assert run(az.preview(db, 3))["title"] == "Enfeite de mesa 13 cm"
    db.product.title = "Gato 12,5cm"
    assert run(az.preview(db, 3))["title"] == "Gato 12,5cm"


def test_respostas_automaticas_da_peca(db: Any) -> None:
    db.variant.size_label = "Kit 3 un."
    db.variant.grams_by_material = {"1": 10.0, "2": 4.0}
    cores = [SimpleNamespace(id=1, color_name="Branco"), SimpleNamespace(id=2, color_name="Preto")]

    async def scalars(_stmt: Any) -> Any:
        return SimpleNamespace(all=lambda: cores)

    db.scalars = scalars
    facts = run(az._facts(db, db.variant, "Enfeite"))
    assert facts["color"] == "Branco e Preto"
    assert run(az._facts(db, db.variant, "Enfeite", "Azul"))["color"] == "Azul"
    assert facts["number_of_items"] == "3"
    db.variant.size_label = "P · 10 cm"
    assert run(az._facts(db, db.variant, "Enfeite"))["number_of_items"] == "1"


def test_marca_preenchida_e_prazo_obrigatorio(
    db: Any, amazon: FakeAmazon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(SETTINGS, "AMAZON_BRAND", "Marca X")
    attrs = run(az.preview(db, 3))["payload"]["attributes"]
    assert attrs["brand"][0]["value"] == "Marca X"
    monkeypatch.setitem(SETTINGS, "AMAZON_HANDLING_DAYS", "")
    monkeypatch.delenv("AMAZON_HANDLING_DAYS", raising=False)
    with pytest.raises(az.AmazonServiceError, match="prazo de preparo"):
        run(az.publish(db, 3))
    assert amazon.calls == [True]


def test_frete_nao_cadastrado_avisa_na_previa_e_recusa_publicar(
    db: Any, amazon: FakeAmazon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(SETTINGS, "AMAZON_SHIPPING_COST", "")
    monkeypatch.delenv("AMAZON_SHIPPING_COST", raising=False)
    out = run(az.preview(db, 3))
    assert "frete da Amazon não cadastrado" in out["warnings"][0]
    assert (out["valid"], out["publishable"], out["profit"]) == (True, False, None)
    for price in (None, Decimal("500")):
        with pytest.raises(az.AmazonServiceError, match="frete da Amazon não cadastrado"):
            run(az.publish(db, 3, price=price))
    assert amazon.calls == [True]
    assert db.listing is None


def test_preco_informado_com_prejuizo_e_recusado(db: Any, amazon: FakeAmazon) -> None:
    # 45 - 6,75 (tarifa) - 19,90 (frete) - 20 (custo) = -1,65
    assert run(az.preview(db, 3, price=Decimal("45")))["profit"] == "-1.65"
    with pytest.raises(az.AmazonServiceError, match=r"prejuízo de R\$ 1\.65"):
        run(az.publish(db, 3, price=Decimal("45")))
    assert amazon.calls == [True]


def test_tarifa_real_maior_que_a_tabela_tambem_impede_prejuizo(db: Any, amazon: FakeAmazon) -> None:
    amazon.check, amazon.fee = Submission("VALID", (), "B0X"), Decimal("25.00")
    out = run(az.preview(db, 3))  # 59,90 - 25 - 19,90 - 20 = -5
    assert (out["fee"], out["fee_source"], out["profit"]) == ("25.00", "amazon", "-5.00")
    assert out["publishable"] is False
    assert "prejuízo de R$ 5.00" in run(az.publish(db, 3)).last_error
    assert amazon.calls == [True, True]


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        ("19,90", "19.90"),
        ("R$ 1.019,90", "1019.90"),
        ("19.9", "19.90"),
        ("0", "0.00"),
        ("", None),
        ("-5", None),
        ("abc", None),
        ("NaN", None),
    ],
)
def test_valor_do_frete_digitado(raw: str, value: str | None) -> None:
    assert pricing.parse_money(raw) == (Decimal(value) if value else None)


def test_previa_em_lote_segue_apesar_de_erro(
    db: Any, amazon: FakeAmazon, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = az._variant

    async def variant(session: Any, variant_id: int) -> Any:
        if variant_id == 9:
            raise az.AmazonServiceError("variante não existe", status=404)
        return await original(session, variant_id)

    monkeypatch.setattr(az, "_variant", variant)
    out = run(az.preview_batch(db, [{"variant_id": 9}, {"variant_id": 3}]))
    assert [(o["variant_id"], o["valid"], o["error"]) for o in out] == [
        (9, False, "variante não existe"),
        (3, True, None),
    ]
    assert amazon.calls == [True]
    assert db.listing is None


@pytest.mark.parametrize(
    ("target", "field", "value", "message"),
    [
        ("product", "guardian_status", "bloqueado", "Guardião"),
        ("design", "ip_status", "pendente", "licença"),
        ("product", "status", "rascunho", "não está ativo"),
        ("variant", "sku", "X" * 41, "SKU"),
    ],
)
def test_travas_impedem_publicar(
    db: Any, amazon: FakeAmazon, target: str, field: str, value: str, message: str
) -> None:
    setattr(getattr(db, target), field, value)
    with pytest.raises(az.AmazonServiceError, match=message):
        run(az.publish(db, 3))
    assert amazon.calls == []


def test_publica_depois_de_validar_e_reenvio_nao_duplica(db: Any, amazon: FakeAmazon) -> None:
    first = run(az.publish(db, 3))
    assert amazon.calls == [True, False]
    assert (first.status, first.external_id) == ("processando", "BRI-00002-01")
    assert first.permalink == "https://www.amazon.com.br/dp/B0X"
    assert run(az.publish(db, 3, price=Decimal("70"))) is first
    assert first.price == Decimal("70")


def test_recusa_nao_envia_e_preserva_anuncio_existente(db: Any, amazon: FakeAmazon) -> None:
    amazon.check = INVALID
    listing = run(az.publish(db, 3))
    assert amazon.calls == [True]
    assert (listing.status, listing.last_error) == ("erro", "falta a isenção")
    listing.external_id, listing.status = "BRI-00002-01", "publicado"
    assert run(az.publish(db, 3)).status == "publicado"


def test_produto_restrito_nao_e_enviado(db: Any, amazon: FakeAmazon) -> None:
    amazon.check = Submission("VALID", (), "B0X")
    amazon.blocked = ["precisa de aprovação"]
    assert "precisa de aprovação" in run(az.publish(db, 3)).last_error
    assert amazon.calls == [True]


def test_situacao_do_anuncio(db: Any, amazon: FakeAmazon) -> None:
    run(az.publish(db, 3))
    with pytest.raises(az.AmazonServiceError, match="ainda não mostra"):
        run(az.refresh(db, 1))
    amazon.item = {"summaries": [{"asin": "B0Y", "status": ["DISCOVERABLE"]}], "issues": []}
    assert run(az.refresh(db, 1)).status == "processando"
    amazon.item = {"summaries": [{"asin": "B0Y", "status": ["BUYABLE"]}], "issues": []}
    assert run(az.refresh(db, 1)).status == "publicado"
    assert db.listing.permalink.endswith("/B0Y")


def test_conexao_confere_o_brasil(db: Any, amazon: FakeAmazon) -> None:
    assert run(az.check_connection(db)) == {"store": "Loja", "suspended": False}
    amazon.accounts = []
    with pytest.raises(az.AmazonServiceError, match="não vende na Amazon Brasil"):
        run(az.check_connection(db))


def test_sem_chaves_avisa_onde_configurar(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(SETTINGS, "AMAZON_REFRESH_TOKEN", "")
    monkeypatch.delenv("AMAZON_REFRESH_TOKEN", raising=False)
    with pytest.raises(az.AmazonServiceError, match="Integrações") as exc:
        run(az.client(db))
    assert exc.value.status == 503
    assert run(az.status(db))["configured"] is False
