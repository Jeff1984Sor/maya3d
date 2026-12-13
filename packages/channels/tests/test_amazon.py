import json
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from print3d_channels.amazon import (
    MARKETPLACE_BR,
    AmazonError,
    SellingPartner,
    extra_attributes,
    fit_to_schema,
    home_browse_node,
    listing_attributes,
    missing_attributes,
)

Reply = tuple[int, Any]
TOKEN = ("/auth/o2/token", [(200, {"access_token": "TOK", "expires_in": 3600})])
ITEM = "/listings/2021-08-01/items/SELLER/SKU-1"


def _field(*names: str) -> dict[str, Any]:
    return {"items": {"properties": {n: {} for n in names}}}


SCHEMA: dict[str, Any] = {
    "properties": {
        "item_name": _field("value", "language_tag", "marketplace_id"),
        "brand": _field("value", "language_tag", "marketplace_id"),
        "fulfillment_availability": _field("fulfillment_channel_code", "quantity"),
        "item_weight": _field("medida", "marketplace_id"),
        "color": {
            "title": "Cor",
            "items": {
                "properties": {
                    "value": {"anyOf": [{"type": "string"}, {"enum": ["Azul"]}]},
                    "marketplace_id": {},
                }
            },
        },
        "batteries_required": {
            "title": "Precisa de pilha?",
            "items": {"properties": {"value": {"type": "boolean"}, "marketplace_id": {}}},
        },
        "number_of_items": {
            "items": {"properties": {"value": {"type": "integer"}, "marketplace_id": {}}}
        },
        "battery": _field("weight"),
    },
    "required": ["item_name", "color", "batteries_required", "battery"],
}


class Fake:
    """Transporte falso: fila de respostas por caminho (a última se repete)."""

    def __init__(self, *routes: tuple[str, list[Reply]]) -> None:
        self.routes = dict([TOKEN, *routes])
        self.seen: list[httpx.Request] = []
        self.waits: list[float] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        queue = self.routes[request.url.path]
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(status, json=body, headers={"x-amzn-RateLimit-Limit": "0.5"})

    async def _sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    def amazon(self) -> SellingPartner:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        return SellingPartner("id", "segredo", "renova", "SELLER", client=http, sleep=self._sleep)


async def test_token_renovado_uma_vez_e_conta_no_brasil() -> None:
    conta = {
        "storeName": "Loja",
        "marketplace": {"id": MARKETPLACE_BR},
        "participation": {"isParticipating": True, "hasSuspendedListings": False},
    }
    fake = Fake(("/sellers/v1/marketplaceParticipations", [(200, {"payload": [conta]})]))
    amazon = fake.amazon()
    await amazon.participations()
    [p] = await amazon.participations()
    assert p.marketplace_id == MARKETPLACE_BR
    assert p.participating
    assert [r.url.host for r in fake.seen] == [
        "api.amazon.com",
        "sellingpartnerapi-na.amazon.com",
        "sellingpartnerapi-na.amazon.com",
    ]
    form = parse_qs(fake.seen[0].content.decode())
    assert form["grant_type"] == ["refresh_token"]
    assert form["refresh_token"] == ["renova"]
    assert fake.seen[1].headers["x-amz-access-token"] == "TOK"


async def test_login_recusado_explica_sem_vazar_segredo() -> None:
    fake = Fake(("/auth/o2/token", [(400, {"error": "invalid_grant"})]))
    with pytest.raises(AmazonError, match="autorize o aplicativo de novo") as exc:
        await fake.amazon().participations()
    assert "segredo" not in str(exc.value)
    assert "renova" not in str(exc.value)


async def test_limite_de_chamadas_espera_e_repete() -> None:
    fake = Fake((ITEM, [(429, {}), (429, {}), (200, {"sku": "SKU-1"})]))
    assert await fake.amazon().get_listing("SKU-1") == {"sku": "SKU-1"}
    assert fake.waits == [2.0, 2.0]  # 0,5 req/s: nunca menos de 2 s


async def test_limite_de_chamadas_desiste_com_aviso() -> None:
    fake = Fake((ITEM, [(429, {})]))
    with pytest.raises(AmazonError, match="limite de chamadas"):
        await fake.amazon().get_listing("SKU-1")
    assert len(fake.waits) == 3


async def test_erros_claros_e_sku_inexistente() -> None:
    erro = {"errors": [{"code": "Unauthorized", "message": "Access denied"}]}
    with pytest.raises(AmazonError, match="permissões do aplicativo"):
        await Fake((ITEM, [(403, erro)])).amazon().get_listing("SKU-1")
    assert await Fake((ITEM, [(404, {"errors": []})])).amazon().get_listing("SKU-1") is None


async def test_validacao_nao_publica_e_envio_real_vai_sem_o_modo() -> None:
    problema = {"code": "1", "message": "falta cor", "severity": "ERROR", "attributeNames": ["c"]}
    fake = Fake(
        (
            ITEM,
            [
                (200, {"status": "INVALID", "issues": [problema]}),
                (
                    200,
                    {
                        "status": "ACCEPTED",
                        "identifiers": [{"marketplaceId": MARKETPLACE_BR, "asin": "B0X"}],
                    },
                ),
            ],
        )
    )
    amazon = fake.amazon()
    check = await amazon.put_listing("SKU-1", "ORNAMENT", {}, validate_only=True)
    assert not check.ok
    assert check.errors == ["falta cor"]
    sent = await amazon.put_listing("SKU-1", "ORNAMENT", {}, validate_only=False)
    assert sent.ok
    assert sent.asin == "B0X"
    first, second = (r.url.params for r in fake.seen[1:])
    assert first["mode"] == "VALIDATION_PREVIEW"
    assert first["includedData"] == "issues,identifiers"
    assert "mode" not in second
    assert second["includedData"] == "issues"  # fora da validação a Amazon recusa o ASIN
    assert second["marketplaceIds"] == MARKETPLACE_BR
    assert json.loads(fake.seen[1].content)["requirements"] == "LISTING"


async def test_patch_envia_so_os_atributos_alterados() -> None:
    fake = Fake((ITEM, [(200, {"status": "ACCEPTED"})]))
    patch = {"op": "replace", "path": "/attributes/brand", "value": [{"value": "X"}]}
    await fake.amazon().patch_listing("SKU-1", "ORNAMENT", [patch], validate_only=False)
    assert fake.seen[1].method == "PATCH"
    assert json.loads(fake.seen[1].content) == {"productType": "ORNAMENT", "patches": [patch]}


async def test_tipo_de_produto_e_formulario_sem_mandar_token_ao_link() -> None:
    base = "/definitions/2020-09-01/productTypes"
    link = {"schema": {"link": {"resource": "https://arquivos.test/s.json", "verb": "GET"}}}
    fake = Fake(
        (base, [(200, {"productTypes": [{"name": "ORNAMENT", "displayName": "Enfeite"}]})]),
        (f"{base}/ORNAMENT", [(200, link)]),
        ("/s.json", [(200, SCHEMA)]),
    )
    amazon = fake.amazon()
    [tipo] = await amazon.search_product_types("Enfeite de mesa")
    assert tipo.name == "ORNAMENT"
    assert fake.seen[1].url.params["itemName"] == "Enfeite de mesa"
    assert await amazon.product_type_schema("ORNAMENT") == SCHEMA
    assert "x-amz-access-token" not in fake.seen[-1].headers


async def test_restricoes_e_tarifa() -> None:
    restrito = {"restrictions": [{"reasons": [{"message": "precisa de aprovação"}]}]}
    ok = {"Status": "Success", "FeesEstimate": {"TotalFeesEstimate": {"Amount": 7.485}}}
    falha = {"Status": "ClientError", "Error": {"Message": "item inválido"}}
    fees = "/products/fees/v0/listings/SKU-1/feesEstimate"
    fake = Fake(
        ("/listings/2021-08-01/restrictions", [(200, restrito)]),
        (
            fees,
            [
                (200, {"payload": {"FeesEstimateResult": ok}}),
                (200, {"payload": {"FeesEstimateResult": falha}}),
            ],
        ),
    )
    amazon = fake.amazon()
    assert await amazon.restrictions("B0X") == ["precisa de aprovação"]
    assert await amazon.fee_estimate(Decimal("49.90"), sku="SKU-1") == Decimal("7.48")
    body = json.loads(fake.seen[-1].content)["FeesEstimateRequest"]
    assert body["PriceToEstimateFees"]["ListingPrice"] == {"CurrencyCode": "BRL", "Amount": 49.9}
    with pytest.raises(AmazonError, match="item inválido"):
        await amazon.fee_estimate(Decimal("49.90"), sku="SKU-1")


def _attributes(**kw: Any) -> dict[str, list[dict[str, Any]]]:
    base: dict[str, Any] = {
        "title": "Enfeite",
        "description": "Texto",
        "bullets": ["a"],
        "brand": "Marca X",
        "sku": "SKU-1",
        "price": Decimal("49.90"),
        "quantity": 50,
        "pictures": [f"https://loja.test/{n}.jpg" for n in range(12)],
    }
    return listing_attributes(**{**base, **kw})


def test_atributos_do_anuncio() -> None:
    attrs = _attributes(dims_mm=[40, 90, 120], weight_g=85, lead_time_days=5)
    assert attrs["supplier_declared_has_product_identifier_exemption"] == [{"value": True}]
    assert attrs["purchasable_offer"][0]["our_price"][0]["schedule"][0]["value_with_tax"] == 49.9
    assert attrs["fulfillment_availability"][0]["lead_time_to_ship_max_days"] == 5
    assert attrs["item_depth_width_height"][0]["height"] == {"unit": "centimeters", "value": 12.0}
    assert "other_product_image_locator_8" in attrs
    assert "other_product_image_locator_9" not in attrs
    sem_medidas = _attributes()  # sem medida do pipeline, nada é inventado
    assert "item_depth_width_height" not in sem_medidas
    assert "item_weight" not in sem_medidas


def test_categoria_de_navegacao_em_casa() -> None:
    nodes = {"enum": ["1", "2"], "enumNames": ["Jardim > Placas", "Casa > Placas"]}
    prop = {"items": {"properties": {"value": {"type": "string", **nodes}}}}
    assert home_browse_node({"properties": {"recommended_browse_nodes": prop}}) == "2"
    assert home_browse_node(SCHEMA) is None


def test_preco_sugerido_e_medidas_no_formato_do_tipo() -> None:
    def campos(*nomes: str) -> dict[str, Any]:
        return {"items": {"properties": {n: {} for n in nomes}}}

    attrs = _attributes(dims_mm=[40, 90, 120])
    for campo in ("value", "value_with_tax"):
        schema = {
            "properties": {
                "list_price": campos("currency", campo),
                "item_length_width": campos("length", "width"),
                "item_length_width_height": campos("length", "width", "height"),
            }
        }
        pronto = fit_to_schema(schema, attrs)
        assert pronto["list_price"] == [{"currency": "BRL", campo: 49.9}]
        assert pronto["item_length_width"][0]["length"]["value"] == 12.0
        assert pronto["item_length_width"][0]["width"]["value"] == 9.0
        assert pronto["item_length_width_height"][0]["length"]["value"] == 9.0
        assert pronto["item_length_width_height"][0]["height"]["value"] == 12.0
    livre = fit_to_schema({"properties": {"list_price": {}}}, attrs)
    assert len(livre["list_price"]) == 1


def test_ajuste_ao_formulario_do_tipo() -> None:
    attrs = fit_to_schema(SCHEMA, _attributes(weight_g=85))
    assert attrs["item_name"] == [
        {"value": "Enfeite", "language_tag": "pt_BR", "marketplace_id": MARKETPLACE_BR}
    ]
    assert attrs["fulfillment_availability"] == [
        {"fulfillment_channel_code": "DEFAULT", "quantity": 50}
    ]
    assert "item_weight" not in attrs  # formato diferente neste tipo
    assert "manufacturer" not in attrs  # o tipo não tem este atributo


def test_obrigatorios_que_faltam_e_valores_digitados() -> None:
    attrs = fit_to_schema(SCHEMA, _attributes())
    assert missing_attributes(SCHEMA, attrs) == [
        {
            "name": "color",
            "title": "Cor",
            "type": "string",
            "options": [{"value": "Azul", "label": "Azul"}],
        },
        {
            "name": "batteries_required",
            "title": "Precisa de pilha?",
            "type": "boolean",
            "options": [],
        },
        {"name": "battery", "title": "battery", "type": None, "options": []},
    ]
    digitado = {
        "color": "Azul",
        "batteries_required": "false",
        "number_of_items": "2",
        "desconhecido": "x",
    }
    assert extra_attributes(SCHEMA, digitado) == {
        "color": [{"value": "Azul"}],
        "batteries_required": [{"value": False}],
        "number_of_items": [{"value": 2}],
    }
    with pytest.raises(AmazonError, match="precisa ser um número"):
        extra_attributes(SCHEMA, {"number_of_items": "dois"})
    with pytest.raises(AmazonError, match="não aceita um valor simples"):
        extra_attributes(SCHEMA, {"battery": "1"})
