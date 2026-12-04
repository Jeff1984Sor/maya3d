import hashlib
import hmac
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from print3d_channels.tiktok import (
    TikTokError,
    TikTokShop,
    order_address,
    order_lines,
    sign,
    verify_webhook,
)

NOW = 1_700_000_000


def _client(routes: dict[str, Any], seen: list[httpx.Request]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = routes[request.url.path]
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _tk(routes: dict[str, Any], seen: list[httpx.Request]) -> TikTokShop:
    return TikTokShop("chave-app", "segredo", client=_client(routes, seen), clock=lambda: NOW)


def test_assinatura_segue_o_algoritmo() -> None:
    params = {"timestamp": NOW, "app_key": "chave-app", "shop_cipher": "C1", "sign": "x"}
    texto = (
        "segredo" + "/order/202309/orders/search" + f"app_keychave-appshop_cipherC1timestamp{NOW}"
    )
    texto += '{"a":1}' + "segredo"
    esperado = hmac.new(b"segredo", texto.encode(), hashlib.sha256).hexdigest()
    assert sign("segredo", "/order/202309/orders/search", params, '{"a":1}') == esperado


def test_webhook_verifica_app_key_mais_corpo() -> None:
    corpo = b'{"type":1}'
    assinatura = hmac.new(b"segredo", b"chave-app" + corpo, hashlib.sha256).hexdigest()
    assert verify_webhook("chave-app", "segredo", corpo, assinatura)
    assert not verify_webhook("chave-app", "segredo", corpo + b" ", assinatura)
    assert not verify_webhook("chave-app", "segredo", corpo, None)


def test_link_de_autorizacao() -> None:
    url = _tk({}, []).authorization_url("estado1")
    assert url.startswith("https://auth.tiktok-shops.com/oauth/authorize?")
    assert parse_qs(urlparse(url).query) == {"app_key": ["chave-app"], "state": ["estado1"]}


async def test_troca_do_codigo_por_token() -> None:
    seen: list[httpx.Request] = []
    tk = _tk(
        {
            "/api/v2/token/get": (
                200,
                {
                    "code": 0,
                    "data": {
                        "access_token": "AT",
                        "refresh_token": "RT",
                        "access_token_expire_in": NOW + 3600,
                        "seller_name": "Loja",
                    },
                },
            )
        },
        seen,
    )
    tokens = await tk.exchange_code("COD")
    assert tokens.access_token == "AT"
    assert tokens.refresh_token == "RT"
    assert tokens.expires_at == datetime.fromtimestamp(NOW + 3600, UTC)
    q = parse_qs(seen[0].url.query.decode())
    assert q["grant_type"] == ["authorized_code"]
    assert q["auth_code"] == ["COD"]


async def test_erro_do_tiktok_vira_excecao() -> None:
    tk = _tk({"/api/v2/token/get": (200, {"code": 36004004, "message": "invalid code"})}, [])
    with pytest.raises(TikTokError, match="invalid code"):
        await tk.exchange_code("X")


async def test_busca_de_pedidos_assina_e_manda_token_no_cabecalho() -> None:
    seen: list[httpx.Request] = []
    tk = _tk(
        {
            "/order/202309/orders/search": (
                200,
                {"code": 0, "data": {"orders": [{"id": "1"}], "next_page_token": ""}},
            )
        },
        seen,
    )
    found, page = await tk.search_orders("AT", "C1", {"update_time_ge": 1})
    assert found == [{"id": "1"}]
    assert page is None
    req = seen[0]
    assert req.headers["x-tts-access-token"] == "AT"
    q = {k: v[0] for k, v in parse_qs(req.url.query.decode()).items()}
    corpo = req.content.decode()
    assert json.loads(corpo) == {"update_time_ge": 1}
    sem_sign = {k: v for k, v in q.items() if k != "sign"}
    assert q["sign"] == sign("segredo", "/order/202309/orders/search", sem_sign, corpo)


async def test_lojas_autorizadas_sem_cipher() -> None:
    seen: list[httpx.Request] = []
    tk = _tk(
        {
            "/authorization/202309/shops": (
                200,
                {
                    "code": 0,
                    "data": {
                        "shops": [{"id": "7", "name": "Loja", "cipher": "C1", "region": "BR"}]
                    },
                },
            )
        },
        seen,
    )
    assert (await tk.authorized_shops("AT"))[0]["cipher"] == "C1"
    assert "shop_cipher" not in seen[0].url.query.decode()


def test_itens_agrupados_por_sku() -> None:
    pedido = {
        "line_items": [
            {
                "sku_id": "S1",
                "seller_sku": "VAR-1",
                "product_name": "Vaso",
                "sku_name": "Branco",
                "sale_price": "29.90",
            },
            {
                "sku_id": "S1",
                "seller_sku": "VAR-1",
                "product_name": "Vaso",
                "sku_name": "Branco",
                "sale_price": "29.90",
            },
            {
                "sku_id": "S2",
                "seller_sku": "VAR-2",
                "product_name": "Porta copos",
                "sale_price": "19",
            },
        ]
    }
    linhas = order_lines(pedido)
    assert [(li.seller_sku, li.quantity, li.unit_price) for li in linhas] == [
        ("VAR-1", 2, Decimal("29.90")),
        ("VAR-2", 1, Decimal("19.00")),
    ]
    assert linhas[0].title == "Vaso - Branco"


def test_endereco_e_cpf_para_a_nota() -> None:
    pedido = {
        "cpf": "123.456.789-09",
        "recipient_address": {
            "name": "Maria",
            "postal_code": "18000-000",
            "address_line1": "Rua A",
            "address_line2": "10",
            "district_info": [
                {"address_level_name": "State", "address_name": "SP"},
                {"address_level_name": "City", "address_name": "Sorocaba"},
                {"address_level_name": "District", "address_name": "Centro"},
            ],
        },
    }
    a = order_address(pedido)
    assert a["document"] == "12345678909"
    assert a["cep"] == "18000000"
    assert (a["street"], a["number"], a["city"], a["uf"], a["district"]) == (
        "Rua A",
        "10",
        "Sorocaba",
        "SP",
        "Centro",
    )
