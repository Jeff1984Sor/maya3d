"""TikTok Shop Open API (Partner Center): autorização da loja, tokens, lojas autorizadas, pedidos
e verificação do webhook.

Fonte: Partner Center (partner.tiktokshop.com, páginas que exigem navegador) conferida com o SDK
EcomPHP/tiktokshop-php (Client.php, Auth.php, Webhook.php):
- autorização: https://auth.tiktok-shops.com/oauth/authorize?app_key=..&state=..
  (volta com ?code=..&state=..)
- tokens: GET https://auth.tiktok-shops.com/api/v2/token/get (grant_type=authorized_code) e
  /api/v2/token/refresh (grant_type=refresh_token)
  → {"code":0,"data":{access_token, refresh_token, ...}}
- API: https://open-api.tiktokglobalshop.com, cabeçalho x-tts-access-token,
  query app_key, timestamp,
  shop_cipher, sign. Versão no caminho (/order/202309/orders/search).
- assinatura: params (sem sign/access_token) em ordem alfabética como "chavevalor", com o caminho na
  frente e o corpo no fim (exceto GET e multipart); embrulha com o app_secret nas duas pontas;
  sign = hex(HMAC-SHA256(app_secret, texto)).
- webhook: Authorization = hex(HMAC-SHA256(app_secret, app_key + corpo cru)).
Campos do pedido são lidos com tolerância (o primeiro pedido real confere o formato).
"""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

import httpx

AUTH_HOST = "https://auth.tiktok-shops.com"
API_HOST = "https://open-api.tiktokglobalshop.com"
VERSION = "202309"
# Pedido pago e ainda válido (o que entra na produção). UNPAID/ON_HOLD/CANCELLED ficam de fora.
PAID_STATUSES = frozenset(
    {
        "AWAITING_SHIPMENT",
        "PARTIALLY_SHIPPING",
        "AWAITING_COLLECTION",
        "IN_TRANSIT",
        "DELIVERED",
        "COMPLETED",
    }
)
WEBHOOK_ORDER_STATUS = 1


class TikTokError(Exception):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ShopTokens:
    access_token: str
    refresh_token: str
    expires_at: datetime
    seller_name: str | None = None


def sign(app_secret: str, path: str, params: dict[str, Any], body: str = "") -> str:
    keys = sorted(k for k in params if k not in ("sign", "access_token") and params[k] is not None)
    text = path + "".join(f"{k}{params[k]}" for k in keys if not isinstance(params[k], list | dict))
    text = app_secret + text + body + app_secret
    return hmac.new(app_secret.encode(), text.encode(), hashlib.sha256).hexdigest()


def verify_webhook(app_key: str, app_secret: str, raw: bytes, authorization: str | None) -> bool:
    if not authorization:
        return False
    expected = hmac.new(app_secret.encode(), app_key.encode() + raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, authorization.strip())


def _expiry(value: Any, now: datetime) -> datetime:
    """`access_token_expire_in` vem como instante (epoch); segundos restantes também valem."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return now + timedelta(days=6)
    if n > 1_000_000_000:
        return datetime.fromtimestamp(n, UTC)
    return now + timedelta(seconds=max(n, 0))


class TikTokShop:
    def __init__(
        self,
        app_key: str,
        app_secret: str,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Any = time.time,
        api_host: str = API_HOST,
        auth_host: str = AUTH_HOST,
    ) -> None:
        self._key, self._secret = app_key, app_secret
        self._client = client
        self._clock = clock
        self._api, self._auth = api_host.rstrip("/"), auth_host.rstrip("/")

    def authorization_url(self, state: str) -> str:
        return f"{self._auth}/oauth/authorize?" + urlencode({"app_key": self._key, "state": state})

    async def _http(self) -> httpx.AsyncClient:
        return self._client or httpx.AsyncClient(timeout=30)

    @staticmethod
    def _json(res: httpx.Response) -> dict[str, Any]:
        try:
            data = res.json()
        except ValueError:
            raise TikTokError(f"resposta inválida do TikTok (HTTP {res.status_code})") from None
        if not isinstance(data, dict):
            raise TikTokError("resposta inválida do TikTok")
        if res.status_code >= 400 or data.get("code") not in (0, "0", None):
            raise TikTokError(
                str(data.get("message") or f"HTTP {res.status_code}"), str(data.get("code"))
            )
        return data

    async def _token(self, path: str, params: dict[str, str]) -> ShopTokens:
        http = await self._http()
        try:
            res = await http.get(
                f"{self._auth}{path}",
                params={"app_key": self._key, "app_secret": self._secret, **params},
            )
        finally:
            if self._client is None:
                await http.aclose()
        data = self._json(res).get("data") or {}
        if not data.get("access_token"):
            raise TikTokError("o TikTok não devolveu o token de acesso")
        now = datetime.fromtimestamp(self._clock(), UTC)
        return ShopTokens(
            access_token=str(data["access_token"]),
            refresh_token=str(data.get("refresh_token") or ""),
            expires_at=_expiry(data.get("access_token_expire_in"), now),
            seller_name=data.get("seller_name"),
        )

    async def exchange_code(self, code: str) -> ShopTokens:
        return await self._token(
            "/api/v2/token/get", {"auth_code": code, "grant_type": "authorized_code"}
        )

    async def refresh(self, refresh_token: str) -> ShopTokens:
        return await self._token(
            "/api/v2/token/refresh", {"refresh_token": refresh_token, "grant_type": "refresh_token"}
        )

    async def call(
        self,
        method: str,
        path: str,
        token: str,
        *,
        cipher: str | None = None,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"app_key": self._key, "timestamp": int(self._clock())}
        if cipher and not path.startswith(("/authorization/", "/seller/")):
            params["shop_cipher"] = cipher
        params.update({k: v for k, v in (query or {}).items() if v is not None})
        raw = (
            json.dumps(body, separators=(",", ":")) if body is not None and method != "GET" else ""
        )
        params["sign"] = sign(self._secret, path, params, raw)
        http = await self._http()
        try:
            res = await http.request(
                method,
                f"{self._api}{path}",
                params=params,
                content=raw.encode() if raw else None,
                headers={"x-tts-access-token": token, "content-type": "application/json"},
            )
        finally:
            if self._client is None:
                await http.aclose()
        return self._json(res).get("data") or {}

    async def authorized_shops(self, token: str) -> list[dict[str, Any]]:
        data = await self.call("GET", f"/authorization/{VERSION}/shops", token)
        return [s for s in data.get("shops") or [] if isinstance(s, dict)]

    async def search_orders(
        self, token: str, cipher: str, filters: dict[str, Any], page_token: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        data = await self.call(
            "POST",
            f"/order/{VERSION}/orders/search",
            token,
            cipher=cipher,
            query={"page_size": 50, "page_token": page_token},
            body=filters,
        )
        orders = [o for o in data.get("orders") or [] if isinstance(o, dict)]
        return orders, (data.get("next_page_token") or None)

    async def order_detail(self, token: str, cipher: str, order_id: str) -> dict[str, Any]:
        data = await self.call(
            "GET", f"/order/{VERSION}/orders", token, cipher=cipher, query={"ids": order_id}
        )
        orders = [o for o in data.get("orders") or [] if isinstance(o, dict)]
        if not orders:
            raise TikTokError(f"pedido {order_id} não encontrado no TikTok")
        return orders[0]


# --- Leitura do pedido ------------------------------------------------------------------------
def _money(value: Any) -> Decimal:
    try:
        return Decimal(str(value or 0)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal(0)


@dataclass(frozen=True)
class OrderLine:
    sku_id: str
    seller_sku: str
    title: str
    quantity: int
    unit_price: Decimal


def order_lines(order: dict[str, Any]) -> list[OrderLine]:
    """No 202309 cada `line_item` é UMA unidade: agrupa por SKU (soma as quantidades)."""
    groups: dict[str, dict[str, Any]] = {}
    for li in order.get("line_items") or []:
        if not isinstance(li, dict):
            continue
        key = str(li.get("sku_id") or li.get("seller_sku") or li.get("product_id") or li.get("id"))
        g = groups.setdefault(
            key,
            {
                "sku_id": str(li.get("sku_id") or ""),
                "seller_sku": str(li.get("seller_sku") or ""),
                "title": " - ".join(
                    str(p) for p in (li.get("product_name"), li.get("sku_name")) if p
                )[:200]
                or "item do TikTok Shop",
                "quantity": 0,
                "price": _money(li.get("sale_price") or li.get("original_price")),
            },
        )
        g["quantity"] += int(li.get("quantity") or 1)
    return [
        OrderLine(g["sku_id"], g["seller_sku"], g["title"], g["quantity"], g["price"])
        for g in groups.values()
    ]


def order_address(order: dict[str, Any]) -> dict[str, Any]:
    """Endereço no formato do pedido da loja (cep, street, number, district, city, uf) + nome/CPF
    para a nota. O TikTok manda o endereço em linhas + district_info por nível."""
    a = order.get("recipient_address") or {}
    levels: dict[str, str] = {}
    for d in a.get("district_info") or []:
        if isinstance(d, dict):
            levels[str(d.get("address_level_name") or d.get("address_level") or "").lower()] = str(
                d.get("address_name") or ""
            )
    uf = levels.get("state") or levels.get("estado") or ""
    city = levels.get("city") or levels.get("cidade") or levels.get("municipality") or ""
    district = levels.get("district") or levels.get("bairro") or levels.get("neighborhood") or ""
    return {
        "name": str(a.get("name") or "")[:120],
        "document": "".join(c for c in str(order.get("cpf") or "") if c.isdigit()),
        "cep": "".join(
            c for c in str(a.get("postal_code") or a.get("zipcode") or "") if c.isdigit()
        ),
        "street": str(a.get("address_line1") or a.get("full_address") or "")[:200],
        "number": str(a.get("address_line2") or "")[:20],
        "complement": str(a.get("address_line3") or "")[:120] or None,
        "district": district[:80],
        "city": city[:80],
        "uf": uf[:2].upper() if len(uf) == 2 else uf[:40],
    }
