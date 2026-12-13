"""Amazon Selling Partner API (SP-API): token LWA, conta, tipo de produto, restrições, anúncio
e estimativa de tarifa.

Formatos conferidos nos modelos OpenAPI oficiais (github.com/amzn/selling-partner-api-models) e
em developer-docs.amazon.com/sp-api:
- token: POST api.amazon.com/auth/o2/token (grant_type=refresh_token), válido por 1 hora;
- chamadas: cabeçalho `x-amz-access-token`;
- anúncio: Listings Items v2021-08-01; `mode=VALIDATION_PREVIEW` valida sem publicar nada;
- limite de uso: HTTP 429, repetir com espera crescente (`x-amzn-RateLimit-Limit` = req/s).

Nenhuma operação daqui traz dados pessoais de compradores. A tarifa vem da API (estimativa) ou da
tabela de tarifas: nunca do código.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import quote

import httpx

LWA_URL = "https://api.amazon.com/auth/o2/token"
# O Brasil é atendido pela região América do Norte (us-east-1)
ENDPOINT_NA = "https://sellingpartnerapi-na.amazon.com"
MARKETPLACE_BR = "A2Q3Y263D00KWC"
LOCALE_BR = "pt_BR"
CURRENCY_BR = "BRL"
GENERIC_BRAND_BR = "Genérico"  # produto sem marca, como a Amazon Brasil mostra na isenção
PRODUCT_URL_BR = "https://www.amazon.com.br/dp/"
USER_AGENT = "print3d/1.0 (Language=Python)"
SKU_MAX = 40  # limite do SKU do vendedor na Amazon
MAX_EXTRA_PHOTOS = 8  # other_product_image_locator_1..8
MAX_TRIES = 4
MAX_WAIT = 8.0
TOKEN_MARGIN = 60

# enviados em mais de um formato: vale o primeiro que o tipo de produto aceita
SINGLE_FORMAT = ("list_price",)

Attributes = dict[str, list[dict[str, Any]]]


class AmazonError(Exception):
    def __init__(self, message: str, *, code: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Participation:
    marketplace_id: str
    store_name: str
    participating: bool
    suspended: bool


@dataclass(frozen=True)
class ProductType:
    name: str
    display_name: str


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    severity: str  # ERROR | WARNING | INFO
    attributes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Submission:
    status: str  # ACCEPTED | INVALID | VALID (só na validação)
    issues: tuple[Issue, ...]
    asin: str | None

    @property
    def ok(self) -> bool:
        return self.status in ("ACCEPTED", "VALID")

    @property
    def errors(self) -> list[str]:
        return [i.message for i in self.issues if i.severity == "ERROR"]


class AmazonProvider(Protocol):
    """O que a operação usa da Amazon (a implementação real é `SellingPartner`)."""

    async def participations(self) -> list[Participation]: ...

    async def search_product_types(self, item_name: str) -> list[ProductType]: ...

    async def product_type_schema(self, product_type: str) -> dict[str, Any]: ...

    async def restrictions(self, asin: str) -> list[str]: ...

    async def put_listing(
        self, sku: str, product_type: str, attributes: Attributes, *, validate_only: bool
    ) -> Submission: ...

    async def patch_listing(
        self,
        sku: str,
        product_type: str,
        patches: list[dict[str, Any]],
        *,
        validate_only: bool,
    ) -> Submission: ...

    async def get_listing(self, sku: str) -> dict[str, Any] | None: ...

    async def fee_estimate(
        self, price: Decimal, *, sku: str | None = None, asin: str | None = None
    ) -> Decimal: ...


def _json(res: httpx.Response) -> dict[str, Any]:
    try:
        data = res.json() if res.content else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def parse_issues(raw: Any) -> tuple[Issue, ...]:
    return tuple(
        Issue(
            code=str(i.get("code", "")),
            message=str(i.get("message", "")),
            severity=str(i.get("severity", "ERROR")),
            attributes=tuple(str(a) for a in i.get("attributeNames") or ()),
        )
        for i in raw or []
    )


def _submission(data: dict[str, Any], marketplace: str) -> Submission:
    asin = next(
        (
            str(i["asin"])
            for i in data.get("identifiers") or []
            if i.get("asin") and i.get("marketplaceId", marketplace) == marketplace
        ),
        None,
    )
    return Submission(str(data.get("status", "")), parse_issues(data.get("issues")), asin)


class SellingPartner:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        seller_id: str,
        *,
        endpoint: str = ENDPOINT_NA,
        marketplace: str = MARKETPLACE_BR,
        locale: str = LOCALE_BR,
        currency: str = CURRENCY_BR,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._id = client_id
        self._secret = client_secret
        self._refresh = refresh_token
        self._seller = seller_id
        self._endpoint = endpoint.rstrip("/")
        self._market = marketplace
        self._locale = locale
        self._currency = currency
        self._client = client
        self._sleep = sleep
        self._clock = clock
        self._token: tuple[str, float] | None = None
        self._schemas: dict[str, dict[str, Any]] = {}  # reaproveitado numa prévia em lote

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        client = self._client or httpx.AsyncClient(timeout=30)
        try:
            return await client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise AmazonError(f"Amazon fora do ar: {type(exc).__name__}") from exc
        finally:
            if self._client is None:
                await client.aclose()

    # --- Token (Login with Amazon) -----------------------------------------------------------
    async def access_token(self) -> str:
        if self._token and self._token[1] > self._clock():
            return self._token[0]
        res = await self._send(
            "POST",
            LWA_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh,
                "client_id": self._id,
                "client_secret": self._secret,
            },
        )
        data = _json(res)
        token = data.get("access_token")
        if res.status_code >= 400 or not token:
            code = str(data.get("error", ""))
            hint = {
                "invalid_client": "Client ID ou Client Secret incorretos, ou segredo vencido "
                "(ele vale 180 dias)",
                "invalid_grant": "Refresh Token inválido: autorize o aplicativo de novo no "
                "Seller Central",
            }.get(code, code or f"resposta {res.status_code}")
            raise AmazonError(f"login recusado ({hint})", code=code, status=res.status_code)
        ttl = int(data.get("expires_in", 3600)) - TOKEN_MARGIN
        self._token = (str(token), self._clock() + ttl)
        return str(token)

    # --- Chamada -----------------------------------------------------------------------------
    @staticmethod
    def _wait(res: httpx.Response, attempt: int) -> float:
        backoff = float(2**attempt)
        try:
            rate = float(res.headers.get("x-amzn-RateLimit-Limit", ""))
        except ValueError:
            rate = 0.0
        return min(max(backoff, 1 / rate if rate > 0 else 0.0), MAX_WAIT)

    async def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        headers = {"x-amz-access-token": await self.access_token(), "user-agent": USER_AGENT}
        url = f"{self._endpoint}{path}"
        res = await self._send(method, url, headers=headers, **kwargs)
        for attempt in range(MAX_TRIES - 1):
            if res.status_code != 429:
                break
            await self._sleep(self._wait(res, attempt))
            res = await self._send(method, url, headers=headers, **kwargs)
        data = _json(res)
        if res.status_code < 400:
            return data
        errors = data.get("errors") or []
        first = errors[0] if errors else {}
        code = str(first.get("code", ""))
        if res.status_code == 429:
            message = "limite de chamadas da Amazon atingido: tente de novo em alguns minutos"
        elif res.status_code in (401, 403):
            message = (
                "acesso negado: confira as permissões do aplicativo e autorize de novo no "
                f"Seller Central ({first.get('message') or code or res.status_code})"
            )
        else:
            message = "; ".join(
                " ".join(str(e[k]) for k in ("message", "details") if e.get(k)) for e in errors
            )
            message = message or f"a Amazon respondeu {res.status_code}"
        raise AmazonError(message, code=code, status=res.status_code)

    # --- Conta -------------------------------------------------------------------------------
    async def participations(self) -> list[Participation]:
        data = await self._call("GET", "/sellers/v1/marketplaceParticipations")
        return [
            Participation(
                marketplace_id=str(p["marketplace"]["id"]),
                store_name=str(p.get("storeName", "")),
                participating=bool(p["participation"]["isParticipating"]),
                suspended=bool(p["participation"]["hasSuspendedListings"]),
            )
            for p in data.get("payload") or []
        ]

    # --- Tipo de produto ---------------------------------------------------------------------
    async def search_product_types(self, item_name: str) -> list[ProductType]:
        """Tipos de produto que a Amazon recomenda para o título."""
        data = await self._call(
            "GET",
            "/definitions/2020-09-01/productTypes",
            params={
                "itemName": item_name,
                "marketplaceIds": self._market,
                "locale": self._locale,
                "searchLocale": self._locale,
            },
        )
        return [
            ProductType(str(t["name"]), str(t.get("displayName") or t["name"]))
            for t in data.get("productTypes") or []
        ]

    async def product_type_schema(self, product_type: str) -> dict[str, Any]:
        """JSON Schema do tipo: a definição traz só um link para o arquivo (sem o nosso token)."""
        if product_type in self._schemas:
            return self._schemas[product_type]
        data = await self._call(
            "GET",
            f"/definitions/2020-09-01/productTypes/{quote(product_type, safe='')}",
            params={
                "sellerId": self._seller,
                "marketplaceIds": self._market,
                "requirements": "LISTING",
                "requirementsEnforced": "ENFORCED",
                "locale": self._locale,
            },
        )
        url = str(((data.get("schema") or {}).get("link") or {}).get("resource") or "")
        if not url.startswith("https://"):
            raise AmazonError("a Amazon não devolveu o formulário deste tipo de produto")
        res = await self._send("GET", url)
        schema = _json(res)
        if res.status_code >= 400 or "properties" not in schema:
            raise AmazonError("não consegui baixar o formulário deste tipo de produto")
        self._schemas[product_type] = schema
        return schema

    # --- Restrições --------------------------------------------------------------------------
    async def restrictions(self, asin: str) -> list[str]:
        """Motivos que impedem esta conta de vender o ASIN (vazio = liberado)."""
        data = await self._call(
            "GET",
            "/listings/2021-08-01/restrictions",
            params={
                "asin": asin,
                "conditionType": "new_new",
                "sellerId": self._seller,
                "marketplaceIds": self._market,
                "reasonLocale": self._locale,
            },
        )
        return [
            str(reason.get("message", "restrito"))
            for r in data.get("restrictions") or []
            for reason in r.get("reasons") or [{}]
        ]

    # --- Anúncio -----------------------------------------------------------------------------
    def _item(self, sku: str) -> str:
        return f"/listings/2021-08-01/items/{quote(self._seller, safe='')}/{quote(sku, safe='')}"

    def _submit_params(self, validate_only: bool) -> dict[str, str]:
        params = {
            "marketplaceIds": self._market,
            "issueLocale": self._locale,
            "includedData": "issues",
        }
        if not validate_only:
            return params
        # a Amazon só aceita pedir o ASIN na validação; no envio real ele vem em get_listing
        return {**params, "mode": "VALIDATION_PREVIEW", "includedData": "issues,identifiers"}

    async def put_listing(
        self, sku: str, product_type: str, attributes: Attributes, *, validate_only: bool
    ) -> Submission:
        """Cria (ou substitui por inteiro) o anúncio do SKU."""
        data = await self._call(
            "PUT",
            self._item(sku),
            params=self._submit_params(validate_only),
            json={
                "productType": product_type,
                "requirements": "LISTING",
                "attributes": attributes,
            },
        )
        return _submission(data, self._market)

    async def patch_listing(
        self,
        sku: str,
        product_type: str,
        patches: list[dict[str, Any]],
        *,
        validate_only: bool,
    ) -> Submission:
        """Muda só alguns atributos: [{"op": "replace", "path": "/attributes/x", "value": []}]."""
        data = await self._call(
            "PATCH",
            self._item(sku),
            params=self._submit_params(validate_only),
            json={"productType": product_type, "patches": patches},
        )
        return _submission(data, self._market)

    async def get_listing(self, sku: str) -> dict[str, Any] | None:
        """Situação do anúncio (summaries + issues); None quando o SKU ainda não existe."""
        try:
            return await self._call(
                "GET",
                self._item(sku),
                params={
                    "marketplaceIds": self._market,
                    "issueLocale": self._locale,
                    "includedData": "summaries,issues",
                },
            )
        except AmazonError as exc:
            if exc.status == 404:
                return None
            raise

    # --- Tarifa ------------------------------------------------------------------------------
    async def fee_estimate(
        self, price: Decimal, *, sku: str | None = None, asin: str | None = None
    ) -> Decimal:
        """Tarifa total estimada pela Amazon, com envio pelo vendedor."""
        kind, value = ("items", asin) if asin else ("listings", sku)
        if not value:
            raise ValueError("informe sku ou asin")
        data = await self._call(
            "POST",
            f"/products/fees/v0/{kind}/{quote(value, safe='')}/feesEstimate",
            json={
                "FeesEstimateRequest": {
                    "MarketplaceId": self._market,
                    "IsAmazonFulfilled": False,
                    "PriceToEstimateFees": {
                        "ListingPrice": {"CurrencyCode": self._currency, "Amount": float(price)}
                    },
                    "Identifier": value,
                }
            },
        )
        result = (data.get("payload") or {}).get("FeesEstimateResult") or {}
        total = (result.get("FeesEstimate") or {}).get("TotalFeesEstimate") or {}
        if result.get("Status") != "Success" or total.get("Amount") is None:
            message = (result.get("Error") or {}).get("Message") or "sem estimativa"
            raise AmazonError(f"tarifa: {message}")
        return Decimal(str(total["Amount"])).quantize(Decimal("0.01"))


# --- Montagem do anúncio (funções puras) -----------------------------------------------------
def listing_attributes(
    *,
    title: str,
    description: str,
    bullets: list[str],
    brand: str,
    sku: str,
    price: Decimal,
    quantity: int,
    pictures: list[str],
    lead_time_days: int | None = None,
    dims_mm: list[float] | None = None,
    weight_g: float | None = None,
    material: str | None = None,
    units: int = 1,
    currency: str = CURRENCY_BR,
    locale: str = LOCALE_BR,
) -> Attributes:
    """Atributos que sabemos preencher. Medidas e peso só entram quando vieram do pipeline 3D."""
    stock: dict[str, Any] = {"fulfillment_channel_code": "DEFAULT", "quantity": quantity}
    if lead_time_days:
        stock["lead_time_to_ship_max_days"] = lead_time_days
    out: Attributes = {
        "item_name": [{"value": title}],
        "brand": [{"value": brand}],
        "manufacturer": [{"value": brand}],
        # peça de fabricação própria, sem código de barras: exige a isenção de GTIN aprovada
        "supplier_declared_has_product_identifier_exemption": [{"value": True}],
        "condition_type": [{"value": "new_new"}],
        "product_description": [{"value": description}],
        "bullet_point": [{"value": b} for b in bullets],
        "model_number": [{"value": sku}],
        "part_number": [{"value": sku}],
        "country_of_origin": [{"value": "BR"}],
        "purchasable_offer": [
            {
                "currency": currency,
                "our_price": [{"schedule": [{"value_with_tax": float(price)}]}],
            }
        ],
        "fulfillment_availability": [stock],
        # preço sugerido = preço de venda (sem "de/por" inventado); o formato muda com o tipo
        "list_price": [
            {"currency": currency, "value_with_tax": float(price)},
            {"currency": currency, "value": float(price)},
        ],
        "unit_count": [
            {"value": float(units), "type": {"value": "Unidade", "language_tag": locale}}
        ],
    }
    if material:
        out["material"] = [{"value": material}]
    if weight_g:
        out["item_weight"] = [{"unit": "grams", "value": round(float(weight_g), 1)}]
    if dims_mm and len(dims_mm) == 3:
        x, y, z = (round(float(d) / 10, 1) for d in dims_mm)
        out["item_depth_width_height"] = [
            {
                "width": {"unit": "centimeters", "value": max(x, y)},
                "depth": {"unit": "centimeters", "value": min(x, y)},
                "height": {"unit": "centimeters", "value": z},
            }
        ]
        # comprimento x largura: peça em pé (placa, crucifixo) usa a altura como comprimento
        big, mid, _ = sorted((x, y, z), reverse=True)
        out["item_length_width"] = [
            {
                "length": {"unit": "centimeters", "value": big},
                "width": {"unit": "centimeters", "value": mid},
            }
        ]
        out["item_length_width_height"] = [
            {
                "length": {"unit": "centimeters", "value": max(x, y)},
                "width": {"unit": "centimeters", "value": min(x, y)},
                "height": {"unit": "centimeters", "value": z},
            }
        ]
        out["item_dimensions"] = out["item_length_width_height"]
        out["item_length_width_thickness"] = [
            {
                "length": {"unit": "centimeters", "value": big},
                "width": {"unit": "centimeters", "value": mid},
                "thickness": {"unit": "centimeters", "value": min(x, y, z)},
            }
        ]
    if pictures:
        out["main_product_image_locator"] = [{"media_location": pictures[0]}]
    for n, url in enumerate(pictures[1 : MAX_EXTRA_PHOTOS + 1], start=1):
        out[f"other_product_image_locator_{n}"] = [{"media_location": url}]
    return {k: v for k, v in out.items() if v}


def _fields(schema: dict[str, Any], name: str) -> dict[str, Any] | None:
    """Campos de um atributo no formulário; None = o tipo não tem o atributo."""
    prop = (schema.get("properties") or {}).get(name)
    if not isinstance(prop, dict):
        return None
    items = prop.get("items")
    return (items.get("properties") or {}) if isinstance(items, dict) else {}


def fit_to_schema(
    schema: dict[str, Any],
    attributes: Attributes,
    *,
    marketplace: str = MARKETPLACE_BR,
    locale: str = LOCALE_BR,
) -> Attributes:
    """Deixa só o que o tipo de produto aceita e completa loja e idioma onde ele pede."""
    out: Attributes = {}
    for name, values in attributes.items():
        fields = _fields(schema, name)
        if fields is None:
            continue
        rows: list[dict[str, Any]] = []
        for value in values:
            if fields and any(k not in fields for k in value):
                continue  # formato diferente neste tipo: melhor omitir que mandar errado
            row = dict(value)
            if "language_tag" in fields:
                row["language_tag"] = locale
            if "marketplace_id" in fields or not fields:
                row["marketplace_id"] = marketplace
            rows.append(row)
        if rows:
            out[name] = rows[:1] if name in SINGLE_FORMAT else rows
    return out


def _value_spec(fields: dict[str, Any]) -> tuple[str | None, list[dict[str, str]]]:
    """(tipo, opções) do campo `value`; tipo None = atributo composto, sem valor simples."""
    spec = fields.get("value")
    if not isinstance(spec, dict):
        return None, []
    kind = spec.get("type")
    options: list[dict[str, str]] = []
    for part in (spec, *(spec.get("anyOf") or ())):
        kind = kind or part.get("type")
        if part.get("enum"):
            names = part.get("enumNames") or part["enum"]
            options = [
                {"value": str(v), "label": str(n)}
                for v, n in zip(part["enum"], names, strict=False)
            ]
    return str(kind or "string"), options


def missing_attributes(schema: dict[str, Any], attributes: Attributes) -> list[dict[str, Any]]:
    """Obrigatórios do tipo que ainda não temos, com as opções que a Amazon aceita."""
    out: list[dict[str, Any]] = []
    for name in schema.get("required") or []:
        if name in attributes:
            continue
        kind, options = _value_spec(_fields(schema, name) or {})
        title = ((schema.get("properties") or {}).get(name) or {}).get("title") or name
        out.append({"name": name, "title": str(title), "type": kind, "options": options})
    return out


def home_browse_node(schema: dict[str, Any]) -> str | None:
    """Categoria de navegação dentro de Casa, quando o tipo obriga a escolher uma."""
    _, options = _value_spec(_fields(schema, "recommended_browse_nodes") or {})
    return next((o["value"] for o in options if o["label"].startswith("Casa >")), None)


def extra_attributes(schema: dict[str, Any], values: dict[str, str]) -> Attributes:
    """Valores digitados no painel → formato da Amazon (número/sim-não conforme o tipo)."""
    out: Attributes = {}
    for name, raw in values.items():
        text = raw.strip()
        fields = _fields(schema, name)
        if not text or fields is None:
            continue
        kind, _ = _value_spec(fields)
        if kind is None:
            raise AmazonError(f"o atributo {name} não aceita um valor simples")
        value: Any = text
        try:
            if kind == "boolean":
                value = text.lower() in ("true", "sim", "1")
            elif kind == "integer":
                value = int(text)
            elif kind == "number":
                value = float(text.replace(",", "."))
        except ValueError as exc:
            raise AmazonError(f"o atributo {name} precisa ser um número") from exc
        out[name] = [{"value": value}]
    return out
