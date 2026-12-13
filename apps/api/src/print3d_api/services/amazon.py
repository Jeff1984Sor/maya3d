"""Amazon na operação: testar a conexão, ver a prévia de um anúncio e publicar uma variante.

A prévia usa a validação oficial da Amazon (VALIDATION_PREVIEW), que não publica nada. As travas
são as do catálogo: produto ativo, Guardião e licença aprovados. O preço é o do canal "amazon" na
tabela de tarifas, pelo motor de preço. Nenhum dado pessoal de comprador passa por aqui.
"""

import asyncio
import logging
import re
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from print3d_api.config import get_settings
from print3d_api.models import (
    ChannelCopy,
    ChannelFeeBand,
    ChannelListing,
    Design,
    Material,
    Product,
    Variant,
)
from print3d_api.services import (
    audit,
    catalog,
    content,
    integrations,
    media,
    mercadolivre,
    pricing,
    white_photo,
)
from print3d_channels.amazon import (
    GENERIC_BRAND_BR,
    MARKETPLACE_BR,
    PRODUCT_URL_BR,
    SKU_MAX,
    AmazonError,
    AmazonProvider,
    Attributes,
    ProductType,
    SellingPartner,
    Submission,
    extra_attributes,
    fit_to_schema,
    home_browse_node,
    listing_attributes,
    missing_attributes,
    parse_issues,
)
from print3d_core.pricing import money
from print3d_core.storage import LocalStorage, StorageError

log = logging.getLogger("print3d.amazon")
CHANNEL = "amazon"
DEFAULT_STOCK = 50  # sob encomenda: estoque "virtual" do anúncio
MATERIAL = "Plástico"
TITLE_MAX = 200
SIZE_IN_TITLE = re.compile(r"\d\s*cm\b", re.IGNORECASE)
UNITS = re.compile(r"(\d+)\s*(?:un|peças|pçs)", re.IGNORECASE)  # "Kit 3 un." → 3
CREDENTIALS = (
    "AMAZON_CLIENT_ID",
    "AMAZON_CLIENT_SECRET",
    "AMAZON_REFRESH_TOKEN",
    "AMAZON_SELLER_ID",
)
GTIN_EXEMPTION = "supplier_declared_has_product_identifier_exemption"


class AmazonServiceError(Exception):
    def __init__(self, message: str, *, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


async def _settings(session: AsyncSession) -> dict[str, str]:
    values = await integrations.load(session)
    keys = (*CREDENTIALS, "AMAZON_BRAND", "AMAZON_HANDLING_DAYS", "PUBLIC_STORE_URL")
    return {k: (values.get(k) or integrations.env_value(k) or "").strip() for k in keys}


async def client(session: AsyncSession) -> AmazonProvider:
    s = await _settings(session)
    if not all(s[k] for k in CREDENTIALS):
        raise AmazonServiceError(
            "Amazon não configurada: preencha Client ID, Client Secret, Refresh Token e ID do "
            "vendedor em Integrações",
            status=503,
        )
    return SellingPartner(*(s[k] for k in CREDENTIALS))


def _handling_days(s: dict[str, str]) -> int | None:
    raw = s["AMAZON_HANDLING_DAYS"]
    return (int(raw) or None) if raw.isdecimal() else None


async def shipping_cost(session: AsyncSession) -> Decimal | None:
    """Frete por venda (Delivery by Amazon), sempre embutido no preço; None = não cadastrado."""
    return (await pricing.embedded_shipping(session))[CHANNEL]


# --- Conexão ---------------------------------------------------------------------------------
async def status(session: AsyncSession) -> dict[str, Any]:
    s = await _settings(session)
    shipping = await shipping_cost(session)
    return {
        "configured": all(s[k] for k in CREDENTIALS),
        "brand": s["AMAZON_BRAND"] or GENERIC_BRAND_BR,
        "handling_days": _handling_days(s),
        "shipping_cost": str(shipping) if shipping is not None else None,
        "pictures_ready": s["PUBLIC_STORE_URL"].startswith("https://"),
    }


async def check_connection(session: AsyncSession) -> dict[str, Any]:
    """Chama a Amazon de verdade: confere as chaves e se a conta vende no Brasil."""
    accounts = await (await client(session)).participations()
    br = next((p for p in accounts if p.marketplace_id == MARKETPLACE_BR), None)
    if br is None or not br.participating:
        raise AmazonServiceError("as chaves funcionam, mas a conta não vende na Amazon Brasil")
    return {"store": br.store_name, "suspended": br.suspended}


# --- Montagem --------------------------------------------------------------------------------
async def _variant(session: AsyncSession, variant_id: int) -> tuple[Variant, Product, Design]:
    variant = await session.get(Variant, variant_id)
    product = await session.get(Product, variant.product_id) if variant else None
    design = await session.get(Design, product.design_id) if product else None
    if variant is None or product is None or design is None:
        raise AmazonServiceError("variante não existe", status=404)
    if product.guardian_status != "aprovado":
        raise AmazonServiceError("o Guardião não aprovou este produto: não dá para anunciar")
    if design.ip_status != "aprovado":
        raise AmazonServiceError("a licença do modelo 3D não está aprovada: não dá para anunciar")
    if product.status != "ativo":
        raise AmazonServiceError("o produto não está ativo: ative antes de anunciar")
    if len(variant.sku) > SKU_MAX:
        raise AmazonServiceError(f"o SKU passa de {SKU_MAX} caracteres, limite da Amazon")
    return variant, product, design


async def _texts(
    session: AsyncSession, product: Product, design: Design, variant: Variant
) -> tuple[str, str, list[str]]:
    """Título, descrição e tópicos: texto da Amazon aprovado no Redator; senão o do produto."""
    row = await session.scalar(
        select(ChannelCopy).where(
            ChannelCopy.product_id == product.id,
            ChannelCopy.channel == CHANNEL,
            ChannelCopy.status == "aprovado",
        )
    )
    title = row.title if row else product.title
    if variant.size_label and not (
        variant.size_label.lower() in title.lower() or SIZE_IN_TITLE.search(title)
    ):
        title = f"{title} {variant.size_label}"
    # prazo fica fora do texto: na Amazon ele é um campo do estoque
    facts = [
        line
        for line in mercadolivre.details_block(variant, None).split("\n")
        if not line.startswith("PRAZO:")
    ]
    parts = [(row.description if row else product.description) or product.title, "\n".join(facts)]
    parts += list(product.disclaimers or [])
    if product.attribution_required and design.attribution_text:
        parts.append(design.attribution_text)
    bullets = list(row.bullets) if row else []
    if not bullets:
        sizes = [f[2:] for f in facts if f.startswith("- ")]
        bullets = [f"Medidas aproximadas: {'; '.join(sizes)}"] if sizes else []
        bullets += [f for f in facts if f.startswith(("MATERIAL:", "CUIDADOS:"))]
    return title[:TITLE_MAX], "\n\n".join(parts), bullets


async def _facts(
    session: AsyncSession, variant: Variant, title: str, photo_color: str | None = None
) -> dict[str, str]:
    """Respostas que valem para toda peça nossa (plástico impresso, sem pilha, sem tomada). Só
    entram nos tipos que têm o campo, e o que for digitado no painel vale mais."""
    ids = [int(k) for k in (variant.grams_by_material or {})]
    rows = await session.scalars(select(Material).where(Material.id.in_(ids))) if ids else None
    names = {m.id: m.color_name for m in rows.all()} if rows else {}
    colors = list(dict.fromkeys(names[i] for i in ids if i in names))
    units = UNITS.search(variant.size_label or "")
    return {
        "color": photo_color or " e ".join(colors),  # a cor anunciada é a da foto
        "size": variant.size_label or "Único",
        "number_of_items": units[1] if units else "1",
        "model_name": title[:100],
        "department": "Unissex",
        "supplier_declared_dg_hz_regulation": "not_applicable",
        "power_source_type": "Não requer energia",
        "external_testing_certification": "Não aplicável",
        "included_components": title[:100],
        "is_assembly_required": "false",
        "is_electric": "false",
        "fabric_type": MATERIAL,
        "specific_uses_for_product": "Uso doméstico",
        "warranty_description": "Garantia legal de 90 dias contra defeito de fabricação",
        "directions": "Limpe com pano seco ou levemente úmido. Evite sol forte e calor.",
    }


def _stored_photo(key: str) -> bytes | None:
    try:
        path = LocalStorage(Path(get_settings().files_dir)).local_path(key)
        return path.read_bytes()
    except (OSError, StorageError):
        return None


def _main_photo(key: str) -> tuple[bool, str | None]:
    """(dá para usar com fundo branco?, cor da peça na foto)."""
    data = _stored_photo(key)
    white = white_photo.white_jpeg(data) if data else None
    return (True, white_photo.color_name(white)) if white else (False, None)


@dataclass(frozen=True)
class Pictures:
    urls: list[str]
    color: str | None
    blockers: tuple[str, ...]


async def _pictures(session: AsyncSession, base: str, product_id: int) -> Pictures:
    if not base.startswith("https://"):
        raise AmazonServiceError("as fotos precisam do endereço HTTPS da loja (Integrações)")
    images = await content.images_of(session, product_id)
    if not images:
        raise AmazonServiceError("envie ao menos uma foto do produto antes de anunciar")
    # a Amazon não lista WebP entre os formatos: a loja entrega a mesma foto em .jpg
    keys = [re.sub(r"\.webp$", ".jpg", i.key) for i in images]
    ok, color = await asyncio.to_thread(_main_photo, images[0].key)
    if ok:  # a principal vai em fundo branco puro, exigência da Amazon
        keys[0] = re.sub(r"\.jpg$", white_photo.SUFFIX, keys[0])
    urls = [f"{base.rstrip('/')}{media.public_url(k)}" for k in keys]
    why = "a foto principal não tem fundo liso: a Amazon exige fundo branco"
    return Pictures(urls, color, () if ok else (why,))


async def channel_quote(session: AsyncSession, variant: Variant) -> dict[str, Any]:
    """Cotação do canal "amazon" pelo motor de preço (tarifa da tabela, nunca do código)."""
    result = await catalog.quote_variant(session, variant.product_id, variant.id, [CHANNEL])
    if not result.ready:
        raise AmazonServiceError(f"sem preço calculado: {result.reason}")
    quote = next((q for q in result.quotes if q["channel"] == CHANNEL), None)
    if quote is None or not quote.get("price"):
        raise AmazonServiceError(
            'sem preço para a Amazon: cadastre a comissão do canal "amazon" em Tarifas '
            f"({(quote or {}).get('error') or 'tarifa ausente'})"
        )
    return {**quote, "cost_total": result.cost_total}


@dataclass(frozen=True)
class Money:
    """Conta do preço: preço - tarifa - frete - custo = lucro."""

    price: Decimal
    fee: Decimal | None = None
    shipping: Decimal | None = None
    profit: Decimal | None = None
    blockers: tuple[str, ...] = ()  # motivos que impedem publicar (a prévia só avisa)

    def with_fee(self, fee: Decimal) -> "Money":
        """Refaz a conta quando a Amazon estima tarifa maior que a da tabela. Menor não muda nada:
        a estimativa dela não traz a entrega, que a tabela pode embutir por faixa de preço."""
        if self.fee is None or self.profit is None:
            return replace(self, fee=fee)
        if fee <= self.fee:
            return self
        profit = self.profit + self.fee - fee
        blockers = tuple(b for b in self.blockers if b != _loss(self.profit))
        if profit < 0:
            blockers += (_loss(profit),)
        return replace(self, fee=fee, profit=profit, blockers=blockers)


def _loss(profit: Decimal) -> str:
    return f"este preço dá prejuízo de R$ {-profit} por venda"


async def _money(
    session: AsyncSession, variant: Variant, product: Product, price: Decimal | None
) -> Money:
    """Preço do motor (custo + margem + tarifa + frete) ou o informado, sem prejuízo."""
    shipping = await shipping_cost(session)
    blockers = [] if shipping is not None else ["frete da Amazon não cadastrado (Integrações)"]
    try:
        quote = await channel_quote(session, variant)
    except AmazonServiceError as exc:
        if price is None:
            raise
        # sem custo ou tarifa não dá para garantir que o preço informado cobre a venda
        return Money(price, shipping=shipping, blockers=(*blockers, str(exc)))
    if price is None:
        price = Decimal(str(quote["price"]))
        fee = Decimal(str(quote["commission"])) + Decimal(str(quote["fixed_fee"]))
    else:
        rows = await session.scalars(
            select(ChannelFeeBand).where(ChannelFeeBand.channel == CHANNEL)
        )
        bands = pricing.select_bands(rows.all(), product.category).get(CHANNEL, [])
        band = next((b for b in bands if b.contains(price)), None)
        if band is None:
            blockers.append("nenhuma faixa da tabela de Tarifas cobre este preço")
            return Money(price, shipping=shipping, blockers=tuple(blockers))
        fee = money(price * band.commission_rate) + band.fixed_fee
    if shipping is None:
        return Money(price, fee, blockers=tuple(blockers))
    profit = money(price - fee - shipping - Decimal(str(quote["cost_total"])))
    if profit < 0:
        blockers.append(_loss(profit))
    return Money(price, fee, shipping, profit, tuple(blockers))


@dataclass(frozen=True)
class Draft:
    variant: Variant
    product: Product
    title: str
    money: Money
    product_type: str
    options: list[ProductType]
    attributes: Attributes
    missing: list[dict[str, Any]]


async def _draft(
    session: AsyncSession,
    amazon: AmazonProvider,
    variant_id: int,
    price: Decimal | None,
    product_type: str | None,
    extra: dict[str, str],
) -> Draft:
    variant, product, design = await _variant(session, variant_id)
    s = await _settings(session)
    handling = _handling_days(s)
    if handling is None:  # sem isto a Amazon prometeria ao cliente o prazo padrão dela
        raise AmazonServiceError("preencha o prazo de preparo da Amazon (dias) em Integrações")
    values = await _money(session, variant, product, price)
    title, description, bullets = await _texts(session, product, design, variant)
    photos = await _pictures(session, s["PUBLIC_STORE_URL"], product.id)
    values = replace(values, blockers=(*values.blockers, *photos.blockers))
    options: list[ProductType] = []
    if not product_type:
        options = await amazon.search_product_types(title)
        if not options:
            raise AmazonServiceError(
                "a Amazon não sugeriu tipo de produto para este título: informe o tipo"
            )
        product_type = options[0].name
    schema = await amazon.product_type_schema(product_type)
    facts = await _facts(session, variant, title, photos.color)
    known = listing_attributes(
        title=title,
        description=description,
        bullets=bullets,
        brand=s["AMAZON_BRAND"] or GENERIC_BRAND_BR,
        sku=variant.sku,
        price=values.price,
        quantity=DEFAULT_STOCK,
        pictures=photos.urls,
        lead_time_days=handling,
        dims_mm=variant.dims_mm,
        weight_g=sum(float(g) for g in (variant.grams_by_material or {}).values()) or None,
        material=MATERIAL,
        units=int(facts["number_of_items"]),
    )
    answers = {**facts, **extra}
    if node := home_browse_node(schema):
        answers.setdefault("recommended_browse_nodes", node)
    attributes = fit_to_schema(schema, {**known, **extra_attributes(schema, answers)})
    return Draft(
        variant=variant,
        product=product,
        title=title,
        money=values,
        product_type=product_type,
        options=options,
        attributes=attributes,
        missing=missing_attributes(schema, attributes),
    )


async def _fee(
    amazon: AmazonProvider, price: Decimal, *, sku: str | None = None, asin: str | None = None
) -> Decimal | None:
    """Tarifa estimada pela Amazon; sem estimativa, segue sem ela."""
    try:
        return await amazon.fee_estimate(price, sku=sku, asin=asin)
    except AmazonError as exc:
        log.info("tarifa da Amazon indisponível", extra={"motivo": str(exc)})
        return None


# --- Prévia ----------------------------------------------------------------------------------
async def preview(
    session: AsyncSession,
    variant_id: int,
    *,
    price: Decimal | None = None,
    product_type: str | None = None,
    attributes: dict[str, str] | None = None,
    amazon: AmazonProvider | None = None,
) -> dict[str, Any]:
    """Monta o anúncio e pede a validação da Amazon. Não publica nem grava nada."""
    amazon = amazon or await client(session)
    d = await _draft(session, amazon, variant_id, price, product_type, attributes or {})
    check = await amazon.put_listing(
        d.variant.sku, d.product_type, d.attributes, validate_only=True
    )
    values = d.money
    warnings: list[str] = []
    if GTIN_EXEMPTION not in d.attributes:
        warnings.append("este tipo de produto não tem o campo de isenção de GTIN")
    source = "tabela"
    if check.asin:
        warnings += [f"venda restrita: {r}" for r in await amazon.restrictions(check.asin)]
        estimate = await _fee(amazon, values.price, asin=check.asin)
        if estimate is not None:
            updated = values.with_fee(estimate)
            values, source = updated, "tabela" if updated is values else "amazon"
    return {
        "variant_id": d.variant.id,
        "sku": d.variant.sku,
        "title": d.title,
        "price": str(values.price),
        "shipping": str(values.shipping) if values.shipping is not None else None,
        "profit": str(values.profit) if values.profit is not None else None,
        "fee": str(values.fee) if values.fee is not None else None,
        "fee_source": source if values.fee is not None else None,
        "product_type": d.product_type,
        "product_type_options": [asdict(o) for o in d.options],
        "valid": check.ok,
        "publishable": check.ok and not values.blockers,
        "asin": check.asin,
        "issues": [asdict(i) for i in check.issues],
        "missing": d.missing,
        "warnings": [*values.blockers, *warnings],
        "payload": {
            "productType": d.product_type,
            "requirements": "LISTING",
            "attributes": d.attributes,
        },
    }


async def preview_batch(session: AsyncSession, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prévia de várias variantes, uma por vez (limite de chamadas da Amazon) e com um só login.
    Item com problema volta com `error` e não interrompe os outros."""
    amazon = await client(session)
    out: list[dict[str, Any]] = []
    for item in items:
        try:
            out.append({**await preview(session, **item, amazon=amazon), "error": None})
        except (AmazonServiceError, AmazonError) as exc:
            out.append(
                {
                    "variant_id": item["variant_id"],
                    "valid": False,
                    "publishable": False,
                    "error": str(exc),
                }
            )
    return out


# --- Publicação ------------------------------------------------------------------------------
async def _submit(amazon: AmazonProvider, d: Draft) -> tuple[Submission | None, str | None]:
    """Valida, confere restrições e só então envia. Devolve (envio aceito, motivo da recusa)."""
    try:
        sub = await amazon.put_listing(
            d.variant.sku, d.product_type, d.attributes, validate_only=True
        )
        if sub.ok and sub.asin and (blocked := await amazon.restrictions(sub.asin)):
            return None, "venda restrita pela Amazon: " + "; ".join(blocked)
        if sub.ok and sub.asin:
            fee = await _fee(amazon, d.money.price, asin=sub.asin)
            if fee is not None and (loss := d.money.with_fee(fee).blockers):
                return None, "; ".join(loss)
        if sub.ok:
            sub = await amazon.put_listing(
                d.variant.sku, d.product_type, d.attributes, validate_only=False
            )
    except AmazonError as exc:
        return None, str(exc)
    if sub.ok:
        return sub, None
    return None, "; ".join(sub.errors) or f"a Amazon respondeu {sub.status or 'sem situação'}"


async def publish(
    session: AsyncSession,
    variant_id: int,
    *,
    price: Decimal | None = None,
    product_type: str | None = None,
    attributes: dict[str, str] | None = None,
) -> ChannelListing:
    """Valida e envia UM anúncio. O SKU é a chave: enviar de novo atualiza, nunca duplica."""
    amazon = await client(session)
    d = await _draft(session, amazon, variant_id, price, product_type, attributes or {})
    if d.money.blockers:  # nunca vender no prejuízo
        raise AmazonServiceError("; ".join(d.money.blockers))
    listing = await session.scalar(
        select(ChannelListing).where(
            ChannelListing.channel == CHANNEL, ChannelListing.variant_id == d.variant.id
        )
    )
    if listing is None:
        listing = ChannelListing(
            product_id=d.product.id,
            variant_id=d.variant.id,
            channel=CHANNEL,
            price=d.money.price,
            status="rascunho",
        )
        session.add(listing)
    sent, error = await _submit(amazon, d)
    if sent:
        listing.external_id = d.variant.sku
        listing.category_id = d.product_type[:40]
        listing.price = d.money.price
        # aceito não é publicado: a Amazon processa e a situação vem em refresh()
        listing.status = "processando"
        listing.last_error = None
        if sent.asin:
            listing.permalink = f"{PRODUCT_URL_BR}{sent.asin}"
    else:
        listing.last_error = (error or "")[:2000]
        if not listing.external_id:  # atualização recusada não derruba o anúncio que já existe
            listing.status = "erro"
    await audit.record(
        session,
        actor="admin",
        action="amazon_anuncio",
        entity_type="product",
        entity_id=d.product.id,
        decision="enviado" if sent else "recusado",
        reason=listing.last_error,
        payload={"variante": d.variant.id, "preco": str(d.money.price), "tipo": d.product_type},
    )
    await session.commit()
    return listing


async def refresh(session: AsyncSession, listing_id: int) -> ChannelListing:
    """Situação atual do anúncio na Amazon (à venda, em processamento ou com problema)."""
    listing = await session.get(ChannelListing, listing_id)
    if listing is None or listing.channel != CHANNEL or not listing.external_id:
        raise AmazonServiceError("anúncio não existe", status=404)
    amazon = await client(session)
    item = await amazon.get_listing(listing.external_id)
    if item is None:
        raise AmazonServiceError("a Amazon ainda não mostra este SKU: tente em alguns minutos")
    summary: dict[str, Any] = next(iter(item.get("summaries") or []), {})
    errors = [i.message for i in parse_issues(item.get("issues")) if i.severity == "ERROR"]
    if "BUYABLE" in (summary.get("status") or []):
        listing.status = "publicado"
    else:
        listing.status = "erro" if errors else "processando"
    listing.last_error = "; ".join(errors)[:2000] or None
    if summary.get("asin"):
        listing.permalink = f"{PRODUCT_URL_BR}{summary['asin']}"
        fee = await _fee(amazon, listing.price, sku=listing.external_id)
        listing.fee = fee if fee is not None else listing.fee
    await session.commit()
    return listing


async def candidates(session: AsyncSession) -> list[dict[str, Any]]:
    """Variantes que podem ser anunciadas: produto ativo e aprovado pelo Guardião."""
    rows = await session.execute(
        select(Variant.id, Variant.sku, Variant.size_label, Product.title)
        .join(Product, Product.id == Variant.product_id)
        .where(Product.status == "ativo", Product.guardian_status == "aprovado")
        .order_by(Product.title, Variant.id)
    )
    return [
        {"id": vid, "sku": sku, "label": " · ".join(x for x in (title, size, sku) if x)}
        for vid, sku, size, title in rows.all()
    ]
