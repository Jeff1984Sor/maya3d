"""Mercado Livre na operação: conectar a conta, anunciar variantes, receber pedidos e perguntas.

Regras (spec seção 2): pedido do ML nunca gera contato fora da plataforma (o pedido entra sem
cliente e sem WhatsApp); pergunta é respondida só pelo ML; tarifa vem da API do ML.
Notificações do ML não são assinadas: o que vale é o que a API do ML devolve com o NOSSO token
(conferimos conta e aplicação antes de agir).
"""

import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from print3d_api.models import (
    BrandSettings,
    ChannelAccount,
    ChannelCopy,
    ChannelListing,
    MarketplaceQuestion,
    Order,
    Product,
    Variant,
)
from print3d_api.models.brand import SINGLETON_ID
from print3d_api.schemas.orders import OrderCreate, OrderItemIn
from print3d_api.services import audit, content, integrations, media, notifications, orders
from print3d_channels.mercadolivre import (
    Category,
    MercadoLivre,
    MercadoLivreError,
    Tokens,
    authorization_url,
    free_shipping_change,
    item_payload,
    pkce_pair,
)

log = logging.getLogger("print3d.ml")
CHANNEL = "mercadolivre"
STATE_TTL = 600
REFRESH_MARGIN = timedelta(minutes=10)
LISTING_TYPES = ("gold_special", "gold_pro")  # clássico | premium
DEFAULT_STOCK = 50  # sob encomenda: estoque "virtual" do anúncio


class MLError(Exception):
    def __init__(self, message: str, *, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


async def _settings(session: AsyncSession) -> dict[str, str | None]:
    values = await integrations.load(session)
    keys = (
        "ML_CLIENT_ID",
        "ML_CLIENT_SECRET",
        "PUBLIC_API_URL",
        "PUBLIC_STORE_URL",
        "ML_MANUFACTURING_DAYS",
        "ML_FREE_SHIPPING",
    )
    return {k: values.get(k) or integrations.env_value(k) for k in keys}


async def free_shipping(session: AsyncSession) -> bool:
    """Frete grátis nos anúncios novos (Integrações → Mercado Livre)."""
    return ((await _settings(session))["ML_FREE_SHIPPING"] or "").strip().lower() == "sim"


async def manufacturing_days(session: AsyncSession) -> int | None:
    """Prazo de fabricação (Integrações → Mercado Livre); o ML aceita até 45 dias."""
    raw = ((await _settings(session))["ML_MANUFACTURING_DAYS"] or "").strip()
    days = int(raw) if raw.isdigit() else 0
    return min(days, 45) or None


async def client(session: AsyncSession) -> MercadoLivre:
    s = await _settings(session)
    if not s["ML_CLIENT_ID"] or not s["ML_CLIENT_SECRET"]:
        raise MLError(
            "Mercado Livre não configurado: App ID e chave secreta em Integrações", status=503
        )
    return MercadoLivre(s["ML_CLIENT_ID"], s["ML_CLIENT_SECRET"])


async def redirect_uri(session: AsyncSession) -> str:
    base = (await _settings(session))["PUBLIC_API_URL"]
    if not base or not base.startswith("https://"):
        raise MLError(
            "o Mercado Livre exige endereço HTTPS: preencha o endereço público da API "
            "(https://api.<domínio>) em Integrações",
            status=503,
        )
    return f"{base.rstrip('/')}/v1/channels/mercadolivre/callback"


# --- Conexão ---------------------------------------------------------------------------------
async def connect_url(session: AsyncSession, redis: Redis) -> str:
    ml_settings = await _settings(session)
    uri = await redirect_uri(session)
    await client(session)  # valida App ID/segredo antes de mandar o dono ao ML
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    await redis.set(f"print3d:ml:state:{state}", verifier, ex=STATE_TTL)
    return authorization_url(str(ml_settings["ML_CLIENT_ID"]), uri, state, challenge)


async def _save_tokens(session: AsyncSession, tokens: Tokens, nickname: str | None) -> None:
    vault = integrations.vault()
    if vault is None:
        raise MLError("servidor sem FERNET_KEY: não dá para guardar tokens", status=503)
    account = await session.get(ChannelAccount, CHANNEL)
    if account is None:
        account = ChannelAccount(channel=CHANNEL)
        session.add(account)
    account.external_user_id = tokens.user_id or account.external_user_id
    account.nickname = nickname or account.nickname
    account.access_token_enc = vault.encrypt(tokens.access_token)
    account.refresh_token_enc = vault.encrypt(tokens.refresh_token)  # uso único: sempre o novo
    account.expires_at = tokens.expires_at
    account.status = "conectada"


async def finish_connect(session: AsyncSession, redis: Redis, code: str, state: str) -> str:
    verifier = await redis.getdel(f"print3d:ml:state:{state}")
    if not verifier:
        raise MLError("link de conexão expirado ou inválido: comece de novo no painel")
    ml = await client(session)
    tokens = await ml.exchange_code(code, await redirect_uri(session), verifier.decode())
    me = await ml.me(tokens.access_token)
    await _save_tokens(session, tokens, me.get("nickname"))
    await audit.record(
        session, actor="admin", action="ml_conectado", payload={"conta": me.get("nickname")}
    )
    await session.commit()
    return str(me.get("nickname") or tokens.user_id)


async def access_token(session: AsyncSession) -> str:
    """Token válido; renova antes de vencer (com trava: o refresh token só vale uma vez)."""
    account = await session.scalar(
        select(ChannelAccount).where(ChannelAccount.channel == CHANNEL).with_for_update()
    )
    vault = integrations.vault()
    if account is None or vault is None:
        raise MLError("conta do Mercado Livre não conectada", status=409)
    if account.expires_at - REFRESH_MARGIN > datetime.now(UTC):
        return vault.decrypt(account.access_token_enc)
    ml = await client(session)
    try:
        tokens = await ml.refresh(vault.decrypt(account.refresh_token_enc))
    except MercadoLivreError as exc:
        account.status = "erro"
        await session.commit()
        raise MLError(f"reconecte a conta do Mercado Livre ({exc})", status=409) from exc
    await _save_tokens(session, tokens, None)
    await session.commit()
    return tokens.access_token


async def status(session: AsyncSession) -> dict[str, Any]:
    s = await _settings(session)
    account = await session.get(ChannelAccount, CHANNEL)
    return {
        "configured": bool(s["ML_CLIENT_ID"] and s["ML_CLIENT_SECRET"]),
        "https_ready": bool(s["PUBLIC_API_URL"] and s["PUBLIC_API_URL"].startswith("https://")),
        "pictures_ready": bool(
            s["PUBLIC_STORE_URL"] and s["PUBLIC_STORE_URL"].startswith("https://")
        ),
        "connected": account is not None and account.status == "conectada",
        "nickname": account.nickname if account else None,
        "status": account.status if account else None,
        "webhook_path": "/v1/webhooks/mercadolivre",
        "callback_path": "/v1/channels/mercadolivre/callback",
    }


# --- Anúncio ---------------------------------------------------------------------------------
async def _copy(session: AsyncSession, product: Product) -> tuple[str, str]:
    """Título/descrição: texto do ML aprovado no Redator; senão o do produto."""
    row = await session.scalar(
        select(ChannelCopy).where(
            ChannelCopy.product_id == product.id,
            ChannelCopy.channel == CHANNEL,
            ChannelCopy.status == "aprovado",
        )
    )
    if row:
        bullets = "\n".join(f"- {b}" for b in row.bullets)
        return row.title, f"{row.description}\n\n{bullets}".strip()
    return product.title, product.description or product.title


def _cm(mm: float) -> str:
    cm = round(mm / 10, 1)
    return f"{int(cm)} cm" if cm == int(cm) else f"{cm:.1f} cm".replace(".", ",")


def details_block(variant: Variant, manufacturing: int | None) -> str:
    """Bloco padrão do anúncio: medidas reais da peça, material, prazo e cuidados.
    Sem emoji: a descrição do ML só aceita texto simples."""
    lines: list[str] = []
    dims = variant.dims_mm or []
    if len(dims) == 3:
        width, depth, height = (float(d) for d in dims)
        lines += [
            "MEDIDAS (aproximadas):",
            f"- Altura: {_cm(height)}",
            f"- Largura: {_cm(max(width, depth))}",
            f"- Profundidade: {_cm(min(width, depth))}",
            "",
        ]
    lines += [
        "MATERIAL: plástico PLA impresso em 3D, acabamento fosco. Linhas finas de camada "
        "podem aparecer: são a marca do processo, não defeito.",
        (
            f"PRAZO: feito sob encomenda, em até {manufacturing} dias úteis antes do envio."
            if manufacturing
            else "PRAZO: pronta entrega."
        ),
        "CUIDADOS: limpe com pano seco ou levemente úmido. Evite sol forte e calor "
        "(carro fechado, perto do fogão): o PLA amolece acima de 55 °C.",
    ]
    return "\n".join(lines)


async def _pictures(session: AsyncSession, product_id: int) -> list[str]:
    base = (await _settings(session))["PUBLIC_STORE_URL"]
    if not base or not base.startswith("https://"):
        raise MLError("fotos no ML precisam de endereço HTTPS da loja (Integrações)")
    images = await content.images_of(session, product_id)
    if not images:
        raise MLError("envie ao menos uma foto do produto antes de anunciar")
    return [f"{base.rstrip('/')}{media.public_url(i.key)}" for i in images]


async def _variant(session: AsyncSession, variant_id: int) -> tuple[Variant, Product]:
    variant = await session.get(Variant, variant_id)
    product = await session.get(Product, variant.product_id) if variant else None
    if variant is None or product is None:
        raise MLError("variante não existe", status=404)
    if product.guardian_status != "aprovado":
        raise MLError("o Guardião não aprovou este produto: não dá para anunciar")
    return variant, product


async def _category(ml: MercadoLivre, token: str, title: str, category_id: str | None) -> Category:
    """Categoria escolhida pelo dono (quando o preditor do ML erra) ou a sugerida pelo ML."""
    if category_id:
        return Category(category_id, category_id, None)
    category = await ml.predict_category(token, title)
    if category is None:
        raise MLError("o Mercado Livre não sugeriu categoria para este título")
    return category


async def preview(
    session: AsyncSession,
    variant_id: int,
    price: Decimal,
    listing_type: str,
    category_id: str | None = None,
) -> dict[str, Any]:
    """Antes de publicar: categoria sugerida, atributos obrigatórios e tarifa REAL do ML."""
    _, product = await _variant(session, variant_id)
    token = await access_token(session)
    ml = await client(session)
    title, _ = await _copy(session, product)
    category = await _category(ml, token, title, category_id)
    fee = await ml.listing_fee(
        token, price=price, category_id=category.id, listing_type=listing_type
    )
    required = await ml.required_attributes(token, category.id)
    return {
        "title": title[:60],
        "category": {"id": category.id, "name": category.name},
        "fee": str(fee.sale_fee),
        "fee_percentage": str(fee.percentage) if fee.percentage is not None else None,
        "net": str(price - fee.sale_fee),
        "required_attributes": [{"id": a.get("id"), "name": a.get("name")} for a in required],
    }


async def publish(
    session: AsyncSession,
    variant_id: int,
    price: Decimal,
    listing_type: str,
    attributes: dict[str, str],
    category_id: str | None = None,
) -> ChannelListing:
    variant, product = await _variant(session, variant_id)
    token = await access_token(session)
    ml = await client(session)
    title, description = await _copy(session, product)
    category = await _category(ml, token, title, category_id)
    brand = await session.get(BrandSettings, SINGLETON_ID)
    attrs = {
        "BRAND": brand.name if brand else "Genérica",
        "MODEL": product.title[:60],
        **attributes,
    }
    listing = ChannelListing(
        product_id=product.id,
        variant_id=variant.id,
        channel=CHANNEL,
        category_id=category.id,
        listing_type=listing_type,
        price=price,
        status="rascunho",
    )
    session.add(listing)
    try:
        created = await ml.create_item(
            token,
            item_payload(
                title=title,
                category_id=category.id,
                price=price,
                quantity=DEFAULT_STOCK,
                listing_type=listing_type,
                pictures=await _pictures(session, product.id),
                attributes=[{"id": k, "value_name": v} for k, v in attrs.items() if v],
                user_products=await ml.is_user_products_seller(token),
                manufacturing_days=await manufacturing_days(session),
                free_shipping=await free_shipping(session),
            ),
        )
        listing.external_id = str(created["id"])
        listing.permalink = created.get("permalink")
        listing.status = "publicado"
        details = details_block(variant, await manufacturing_days(session))
        try:
            await ml.set_description(token, listing.external_id, f"{description}\n\n{details}")
        except MercadoLivreError as exc:  # o anúncio já existe: não marca erro (evita duplicar)
            listing.last_error = f"descrição recusada (use Atualizar): {exc}"[:2000]
        fee = await ml.listing_fee(
            token, price=price, category_id=category.id, listing_type=listing_type
        )
        listing.fee = fee.sale_fee
    except MercadoLivreError as exc:
        listing.status = "erro"
        listing.last_error = "; ".join([str(exc), *exc.cause])[:2000]
    await audit.record(
        session,
        actor="admin",
        action="ml_anuncio",
        entity_type="product",
        entity_id=product.id,
        decision=listing.status,
        reason=listing.last_error,
        payload={"variante": variant.id, "preco": str(price), "tipo": listing_type},
    )
    await session.commit()
    return listing


# --- Notificações ----------------------------------------------------------------------------
async def handle_notification(session: AsyncSession, payload: dict[str, Any]) -> str:
    topic = str(payload.get("topic", ""))
    resource = str(payload.get("resource", ""))
    account = await session.get(ChannelAccount, CHANNEL)
    s = await _settings(session)
    if account is None or str(payload.get("user_id")) != account.external_user_id:
        return "ignorada: conta diferente"
    if s["ML_CLIENT_ID"] and str(payload.get("application_id")) != str(s["ML_CLIENT_ID"]):
        return "ignorada: aplicação diferente"
    token = await access_token(session)
    ml = await client(session)
    if topic == "orders_v2":
        return await _import_order(session, await ml.get(token, resource))
    if topic == "questions":
        return await _save_question(session, await ml.get(token, resource))
    return f"ignorada: tópico {topic}"


async def listing_health(session: AsyncSession) -> dict[str, Any]:
    """Situação real dos anúncios no ML (status, sub_status, tags) + infrações abertas com
    motivo e o que fazer. Base para corrigir anúncios 'fora da política'."""
    account = await session.get(ChannelAccount, CHANNEL)
    if account is None:
        raise MLError("Mercado Livre não conectado", status=409)
    token = await access_token(session)
    ml = await client(session)
    rows = (
        await session.scalars(
            select(ChannelListing).where(
                ChannelListing.channel == CHANNEL,
                ChannelListing.external_id.is_not(None),
                ChannelListing.status != "encerrado",
            )
        )
    ).all()
    by_ext = {str(r.external_id): r for r in rows}
    items: list[dict[str, Any]] = []
    gate = asyncio.Semaphore(8)  # o multiget /items?ids= foi descontinuado pelo ML

    async def fetch(ext: str) -> dict[str, Any]:
        async with gate:
            try:
                return await ml.get(token, f"/items/{ext}")
            except MercadoLivreError as exc:
                return {"id": ext, "erro": str(exc)}

    bodies = await asyncio.gather(*(fetch(e) for e in by_ext))
    for body in bodies:
        ext = str(body.get("id") or "")
        if ext in by_ext:
            items.append(
                {
                    "listing_id": by_ext[ext].id,
                    "external_id": ext,
                    "title": body.get("title"),
                    "status": body.get("status"),
                    "sub_status": body.get("sub_status") or [],
                    "tags": body.get("tags") or [],
                    "price": body.get("price"),
                    "health": body.get("health"),
                }
            )
    infractions: list[dict[str, Any]] = []
    try:
        data = await ml.get(token, f"/moderations/infractions/{account.external_user_id}")
        raw = data.get("infractions") or data.get("results") or []
        for inf in raw if isinstance(raw, list) else []:
            ext = str(inf.get("element_id") or "")
            infractions.append(
                {
                    "listing_id": by_ext[ext].id if ext in by_ext else None,
                    "external_id": ext,
                    "reason": inf.get("reason"),
                    "remedy": inf.get("remedy"),
                    "status": inf.get("current_status"),
                    "sub_status": inf.get("sub_status"),
                    "date": inf.get("infraction_date"),
                    "filter": inf.get("filter_subgroup") or inf.get("name"),
                }
            )
    except MercadoLivreError as exc:
        infractions.append({"erro": str(exc)})
    return {"items": items, "infractions": infractions}


_last_sync: datetime | None = None


async def sync_orders(
    session: AsyncSession, days: int = 7, *, min_interval: int = 0
) -> dict[str, Any]:
    """Busca ativa das vendas pagas dos últimos dias (cobre notificação perdida ou que chegou
    antes do pagamento). Idempotente: pedido já importado é pulado."""
    global _last_sync
    now = datetime.now(UTC)
    if min_interval and _last_sync and (now - _last_sync).total_seconds() < min_interval:
        return {"skipped": True, "imported": []}
    _last_sync = now
    account = await session.get(ChannelAccount, CHANNEL)
    if account is None:
        raise MLError("Mercado Livre não conectado", status=409)
    token = await access_token(session)
    ml = await client(session)
    since = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000-00:00")
    imported: list[str] = []
    offset, seen = 0, 0
    while offset < 500:
        page = await ml.get(
            token,
            f"/orders/search?seller={account.external_user_id}&order.status=paid"
            f"&order.date_created.from={since}&sort=date_desc&limit=50&offset={offset}",
        )
        results = page.get("results") or []
        for data in results:
            seen += 1
            msg = await _import_order(session, data)
            if msg.endswith("importado"):
                imported.append(msg)
        total = int((page.get("paging") or {}).get("total") or 0)
        offset += 50
        if not results or offset >= total:
            break
    return {"skipped": False, "seen": seen, "imported": imported}


async def _import_order(session: AsyncSession, data: dict[str, Any]) -> str:
    external = str(data.get("id"))
    if data.get("status") != "paid":
        return f"pedido {external} ainda não pago"
    if await session.scalar(
        select(Order.id).where(Order.channel == CHANNEL, Order.external_id == external)
    ):
        return "pedido já importado"
    items: list[OrderItemIn] = []
    for line in data.get("order_items") or []:
        item_id = str((line.get("item") or {}).get("id"))
        listing = await session.scalar(
            select(ChannelListing).where(ChannelListing.external_id == item_id)
        )
        items.append(
            OrderItemIn(
                variant_id=listing.variant_id if listing else None,
                title=str((line.get("item") or {}).get("title", "item do Mercado Livre"))[:200],
                quantity=int(line.get("quantity", 1)),
                unit_price=Decimal(str(line.get("unit_price", 0))),
            )
        )
    if not items:
        return "pedido sem itens"
    order = await orders.create_order(
        session,
        OrderCreate(
            channel=CHANNEL,
            external_id=external,
            customer_id=None,  # sem contato fora da plataforma
            items=items,
            notes="Pedido do Mercado Livre: falar com o comprador só pelo ML.",
        ),
    )
    return f"pedido #{order.number} importado"


async def _save_question(session: AsyncSession, data: dict[str, Any]) -> str:
    external = str(data.get("id"))
    if await session.scalar(
        select(MarketplaceQuestion.id).where(MarketplaceQuestion.external_id == external)
    ):
        return "pergunta já registrada"
    item_id = str(data.get("item_id", ""))
    listing = await session.scalar(
        select(ChannelListing).where(ChannelListing.external_id == item_id)
    )
    question = MarketplaceQuestion(
        channel=CHANNEL,
        external_id=external,
        item_external_id=item_id,
        product_id=listing.product_id if listing else None,
        text=str(data.get("text", ""))[:2000],
        status="respondida" if data.get("status") == "ANSWERED" else "pendente",
        raw={k: data.get(k) for k in ("id", "item_id", "status", "date_created")},
    )
    session.add(question)
    await notifications.notify_owner(
        session,
        "pergunta_ml",
        f"Pergunta no Mercado Livre: “{question.text[:300]}”. Responda no painel.",
    )
    await session.commit()
    return "pergunta registrada"


async def answer(session: AsyncSession, question_id: int, text: str) -> MarketplaceQuestion:
    question = await session.get(MarketplaceQuestion, question_id)
    if question is None:
        raise MLError("pergunta não existe", status=404)
    if question.status == "respondida":
        raise MLError("pergunta já respondida")
    token = await access_token(session)
    ml = await client(session)
    try:
        await ml.answer(token, int(question.external_id), text)
    except MercadoLivreError as exc:
        raise MLError(f"o Mercado Livre recusou a resposta: {exc}") from exc
    question.status, question.answer = "respondida", text
    await audit.record(
        session, actor="admin", action="ml_pergunta_respondida", payload={"pergunta": question.id}
    )
    await session.commit()
    return question


async def refresh_listing(session: AsyncSession, listing_id: int) -> dict[str, Any]:
    """Reenvia ao ML as fotos atuais do produto (na ordem) e a descrição com o bloco de
    medidas. Devolve quantas fotos o ML gravou."""
    listing = await session.get(ChannelListing, listing_id)
    if listing is None or listing.channel != CHANNEL:
        raise MLError("anúncio não existe", status=404)
    # "erro" com external_id = anúncio criado no ML cuja descrição falhou: atualizar conserta
    if listing.status not in ("publicado", "erro") or not listing.external_id:
        raise MLError("o anúncio não está publicado", status=409)
    variant, product = await _variant(session, listing.variant_id)
    token = await access_token(session)
    ml = await client(session)
    pictures = await _pictures(session, product.id)
    _, description = await _copy(session, product)
    details = details_block(variant, await manufacturing_days(session))
    try:
        if await _is_color_copy(session, listing):  # mantém a foto colorida (e a 2ª, medidas)
            item = await ml.get(token, f"/items/{listing.external_id}")
            pictures = [p.get("secure_url") or "" for p in item.get("pictures") or []]
        else:
            item = await ml.update_item(
                token, listing.external_id, {"pictures": [{"source": u} for u in pictures[:10]]}
            )
        await ml.update_description(token, listing.external_id, f"{description}\n\n{details}")
    except MercadoLivreError as exc:
        raise MLError(f"o Mercado Livre recusou a atualização: {exc}") from exc
    listing.status, listing.last_error = "publicado", None
    await audit.record(
        session,
        actor="admin",
        action="ml_anuncio_atualizado",
        entity_type="product",
        entity_id=product.id,
        payload={"anuncio": listing.external_id, "fotos": len(pictures[:10])},
    )
    await session.commit()
    return {"listing_id": listing.id, "pictures": len(item.get("pictures") or pictures[:10])}


async def set_listing_type(
    session: AsyncSession, listing_id: int, listing_type: str
) -> ChannelListing:
    """Clássico (gold_special) ou Premium (gold_pro: 12x sem juros, mais exposição, tarifa
    maior). Atualiza a tarifa real guardada no anúncio."""
    listing = await session.get(ChannelListing, listing_id)
    if listing is None or listing.channel != CHANNEL:
        raise MLError("anúncio não existe", status=404)
    if listing.status != "publicado" or not listing.external_id:
        raise MLError("o anúncio não está publicado", status=409)
    if listing.listing_type == listing_type:
        return listing
    token = await access_token(session)
    ml = await client(session)
    try:
        # o ML às vezes já trocou o tipo (ex.: anúncios do mesmo produto); aí só sincroniza
        item = await ml.get(token, f"/items/{listing.external_id}")
        if item.get("listing_type_id") != listing_type:
            try:
                await ml.change_listing_type(token, listing.external_id, listing_type)
            except MercadoLivreError as exc:
                raise MercadoLivreError(
                    f"{exc} (hoje: {item.get('listing_type_id')}, status {item.get('status')}"
                    f"/{','.join(item.get('sub_status') or []) or '-'})"
                ) from exc
        fee = await ml.listing_fee(
            token,
            price=listing.price,
            category_id=listing.category_id or "",
            listing_type=listing_type,
        )
    except MercadoLivreError as exc:
        raise MLError(f"o Mercado Livre recusou a troca de tipo: {exc}") from exc
    previous = listing.listing_type
    listing.listing_type = listing_type
    listing.fee = fee.sale_fee
    await audit.record(
        session,
        actor="admin",
        action="ml_tipo_anuncio",
        entity_type="product",
        entity_id=listing.product_id,
        payload={"anuncio": listing.external_id, "antes": previous, "depois": listing_type},
    )
    await session.commit()
    return listing


async def set_listing_price(session: AsyncSession, listing_id: int, price: Decimal) -> Decimal:
    """Troca o preço de um anúncio publicado (promoção, ajuste). Devolve o que o ML gravou."""
    listing = await session.get(ChannelListing, listing_id)
    if listing is None or listing.channel != CHANNEL:
        raise MLError("anúncio não existe", status=404)
    if listing.status != "publicado" or not listing.external_id:
        raise MLError("o anúncio não está publicado", status=409)
    token = await access_token(session)
    ml = await client(session)
    try:
        item = await ml.update_item(token, listing.external_id, {"price": float(price)})
    except MercadoLivreError as exc:
        raise MLError(f"o Mercado Livre recusou o preço: {exc}") from exc
    saved = Decimal(str(item.get("price", price)))
    previous = listing.price
    listing.price = saved
    await audit.record(
        session,
        actor="admin",
        action="ml_preco",
        entity_type="product",
        entity_id=listing.product_id,
        payload={"anuncio": listing.external_id, "antes": str(previous), "depois": str(saved)},
    )
    await session.commit()
    return saved


async def set_free_shipping(session: AsyncSession, listing_id: int, enabled: bool) -> bool:
    """Liga/desliga o frete grátis de um anúncio publicado. Devolve o que o ML gravou."""
    listing = await session.get(ChannelListing, listing_id)
    if listing is None or listing.channel != CHANNEL:
        raise MLError("anúncio não existe", status=404)
    if listing.status != "publicado" or not listing.external_id:
        raise MLError("o anúncio não está publicado", status=409)
    token = await access_token(session)
    ml = await client(session)
    try:
        item = await ml.update_item(token, listing.external_id, free_shipping_change(enabled))
    except MercadoLivreError as exc:
        raise MLError(f"o Mercado Livre recusou o frete grátis: {exc}") from exc
    saved = bool((item.get("shipping") or {}).get("free_shipping"))
    await audit.record(
        session,
        actor="admin",
        action="ml_frete_gratis",
        entity_type="product",
        entity_id=listing.product_id,
        decision="sim" if saved else "nao",
        payload={"anuncio": listing.external_id, "pedido": enabled},
    )
    await session.commit()
    return saved


ITEM_STATUSES = ("active", "paused")


async def set_listing_status(session: AsyncSession, listing_id: int, status: str) -> str:
    """Pausa ou reativa um anúncio publicado (PUT /items/{id}). Devolve o que o ML gravou.

    Encerrar (closed) não passa por aqui: é definitivo no ML."""
    if status not in ITEM_STATUSES:
        raise MLError("status inválido: use active ou paused", status=422)
    listing = await session.get(ChannelListing, listing_id)
    if listing is None or listing.channel != CHANNEL:
        raise MLError("anúncio não existe", status=404)
    if listing.status != "publicado" or not listing.external_id:
        raise MLError("o anúncio não está publicado", status=409)
    token = await access_token(session)
    ml = await client(session)
    try:
        item = await ml.update_item(token, listing.external_id, {"status": status})
    except MercadoLivreError as exc:
        raise MLError(f"o Mercado Livre recusou a mudança de status: {exc}") from exc
    saved = str(item.get("status") or status)
    await audit.record(
        session,
        actor="admin",
        action="ml_status",
        entity_type="product",
        entity_id=listing.product_id,
        payload={"anuncio": listing.external_id, "pedido": status, "ml": saved},
    )
    await session.commit()
    return saved


# Acesso restrito do robô a partes do anúncio que o painel ainda não tem tela própria:
# preço por quantidade (atacado) e prazo de fabricação (sale_terms). Nada além disso.
ITEM_API_PATHS: dict[str, tuple[str, ...]] = {
    "": ("GET", "PUT"),
    "/prices": ("GET",),
    "/prices/price-per-quantity": ("GET", "POST", "PUT", "DELETE"),
    "/prices/standard/quantity": ("GET", "POST", "DELETE"),
    "/sale_terms": ("GET",),
}
ITEM_PUT_KEYS = {"sale_terms"}


async def item_api(
    session: AsyncSession,
    listing_id: int,
    method: str,
    sub: str,
    body: dict[str, Any] | list[Any] | None,
    version: str | None,
) -> dict[str, Any]:
    """Chama a API do ML para um anúncio publicado, só nos caminhos/métodos permitidos.
    Devolve o status e a resposta do ML (inclusive o erro, para o robô entender o formato)."""
    method = method.upper()
    if method not in ITEM_API_PATHS.get(sub, ()):
        raise MLError(f"caminho/método não permitido: {method} {sub or '/'}", status=422)
    if (
        sub == ""
        and method == "PUT"
        and not (isinstance(body, dict) and body and set(body) <= ITEM_PUT_KEYS)
    ):
        raise MLError("no anúncio só dá para alterar sale_terms por aqui", status=422)
    listing = await session.get(ChannelListing, listing_id)
    if listing is None or listing.channel != CHANNEL:
        raise MLError("anúncio não existe", status=404)
    if listing.status != "publicado" or not listing.external_id:
        raise MLError("o anúncio não está publicado", status=409)
    token = await access_token(session)
    ml = await client(session)
    path = f"/items/{listing.external_id}{sub}"
    res = await ml.item_call(token, method, path, body, version)
    result: dict[str, Any] = {"ok": res["status"] < 400, **res}
    if method != "GET":
        await audit.record(
            session,
            actor="admin",
            action="ml_item_api",
            entity_type="product",
            entity_id=listing.product_id,
            decision="sim" if result["ok"] else "nao",
            payload={"anuncio": listing.external_id, "chamada": f"{method} {sub or '/'}"},
        )
        await session.commit()
    return result


SKIP_TAGS = ("hidden", "read_only", "fixed", "others", "variation_attribute")


def _filled(attr: dict[str, Any]) -> bool:
    return bool(attr.get("value_id") or attr.get("value_name") or attr.get("values"))


async def _published(session: AsyncSession, listing_id: int) -> ChannelListing:
    listing = await session.get(ChannelListing, listing_id)
    if listing is None or listing.channel != CHANNEL:
        raise MLError("anúncio não existe", status=404)
    if listing.status != "publicado" or not listing.external_id:
        raise MLError("o anúncio não está publicado", status=409)
    return listing


published_listing = _published  # usado pelas rotas de diagnóstico


async def listing_attributes(session: AsyncSession, listing_id: int) -> dict[str, Any]:
    """Ficha técnica do anúncio: o que está preenchido, o que falta e a nota de qualidade do ML."""
    listing = await _published(session, listing_id)
    token = await access_token(session)
    ml = await client(session)
    item_id = str(listing.external_id)
    try:
        item = await ml.get(token, f"/items/{item_id}")
        category = str(item.get("category_id") or listing.category_id)
        catalog = await ml.category_attributes(token, category)
    except MercadoLivreError as exc:
        raise MLError(f"o Mercado Livre não devolveu a ficha: {exc}") from exc
    try:
        performance: dict[str, Any] | None = await ml.get(token, f"/item/{item_id}/performance")
    except MercadoLivreError:
        performance = None  # o ML ainda não calculou (404) ou não expõe para a categoria
    current = {str(a.get("id")): a for a in item.get("attributes") or []}
    missing = []
    for a in catalog:
        tags = a.get("tags") or {}
        if any(tags.get(t) for t in SKIP_TAGS) or _filled(current.get(str(a.get("id")), {})):
            continue
        missing.append(
            {
                "id": a.get("id"),
                "name": a.get("name"),
                "value_type": a.get("value_type"),
                "required": bool(tags.get("required") or tags.get("catalog_required")),
                "relevance": a.get("relevance"),
                "values": [
                    {"id": v.get("id"), "name": v.get("name")} for v in (a.get("values") or [])[:80]
                ],
                "allowed_units": [u.get("id") for u in a.get("allowed_units") or []],
                "default_unit": a.get("default_unit"),
                "hint": a.get("hint") or a.get("tooltip"),
            }
        )
    return {
        "listing_id": listing.id,
        "external_id": item_id,
        "product_id": listing.product_id,
        "variant_id": listing.variant_id,
        "category_id": category,
        "title": item.get("title"),
        "status": item.get("status"),
        # por que está pausado/encerrado (ex.: out_of_stock, moderation_penalty, deleted)
        "sub_status": item.get("sub_status") or [],
        "tags": item.get("tags") or [],
        "health": item.get("health"),
        "filled": [
            {"id": k, "name": a.get("name"), "value": a.get("value_name")}
            for k, a in current.items()
            if _filled(a)
        ],
        "missing": missing,
        "performance": performance,
    }


async def set_listing_title(session: AsyncSession, listing_id: int, title: str) -> str:
    """Troca o título do anúncio (ex.: correção pedida pela moderação). Devolve o gravado."""
    listing = await _published(session, listing_id)
    token = await access_token(session)
    ml = await client(session)
    try:
        current = await ml.get(token, f"/items/{listing.external_id}")
        # anúncio "User Products": o título é gerado pelo ML a partir de family_name
        field = "family_name" if current.get("family_name") else "title"
        tentativas: list[str] = []
        item: dict[str, Any] = {}
        try:
            item = await ml.update_item(token, str(listing.external_id), {field: title})
        except MercadoLivreError as first:
            tentativas.append(f"item.{field}: {first} {' '.join(first.cause)}")
            up = current.get("user_product_id")
            if not up:
                raise
            try:
                await ml.update_user_product(token, str(up), {"family_name": title})
            except MercadoLivreError as second:
                tentativas.append(f"user_product.family_name: {second} {' '.join(second.cause)}")
                raise MLError(
                    "o Mercado Livre recusou o título: " + " | ".join(tentativas)
                ) from second
    except MercadoLivreError as exc:
        raise MLError("; ".join([f"o Mercado Livre recusou o título: {exc}", *exc.cause])) from exc
    except MLError:
        raise
    except Exception as exc:  # resposta inesperada do ML: devolve o motivo, não um 500 mudo
        log.exception("ml: troca de título falhou")
        raise MLError(f"falha inesperada ao trocar o título: {type(exc).__name__}: {exc}") from exc
    saved = str(item.get("title") or title) if isinstance(item, dict) else title
    await audit.record(
        session,
        actor="admin",
        action="ml_titulo",
        entity_type="product",
        entity_id=listing.product_id,
        payload={"anuncio": listing.external_id, "titulo": saved},
    )
    await session.commit()
    return saved


async def set_listing_attributes(
    session: AsyncSession, listing_id: int, attributes: list[dict[str, Any]]
) -> list[str]:
    """Grava atributos da ficha técnica (o ML mantém os que não vieram). Devolve os ids gravados."""
    listing = await _published(session, listing_id)
    token = await access_token(session)
    ml = await client(session)
    try:
        item = await ml.update_item(token, str(listing.external_id), {"attributes": attributes})
    except MercadoLivreError as exc:
        raise MLError(
            "; ".join([f"o Mercado Livre recusou a ficha técnica: {exc}", *exc.cause])
        ) from exc
    sent = {str(a["id"]) for a in attributes}
    saved = [str(a.get("id")) for a in item.get("attributes") or [] if str(a.get("id")) in sent]
    await audit.record(
        session,
        actor="admin",
        action="ml_ficha_tecnica",
        entity_type="product",
        entity_id=listing.product_id,
        payload={"anuncio": listing.external_id, "atributos": attributes},
    )
    await session.commit()
    return saved


async def close_listing(session: AsyncSession, listing_id: int) -> ChannelListing:
    """Encerra o anúncio no ML e o apaga da lista do vendedor (não tem volta).

    Usa a conta conectada agora: encerre ANTES de trocar de conta.
    """
    listing = await session.get(ChannelListing, listing_id)
    if listing is None or listing.channel != CHANNEL:
        raise MLError("anúncio não existe", status=404)
    if listing.status == "encerrado":
        return listing
    if listing.external_id:
        token = await access_token(session)
        ml = await client(session)
        try:
            await ml.update_item(token, listing.external_id, {"status": "closed"})
            await ml.update_item(token, listing.external_id, {"deleted": "true"})
        except MercadoLivreError as exc:
            raise MLError(f"o Mercado Livre recusou o encerramento: {exc}") from exc
    listing.status = "encerrado"
    await audit.record(
        session,
        actor="admin",
        action="ml_anuncio_encerrado",
        entity_type="product",
        entity_id=listing.product_id,
        payload={"anuncio": listing.external_id},
    )
    await session.commit()
    return listing


async def _is_color_copy(session: AsyncSession, listing: ChannelListing) -> bool:
    """Item de cor criado por add_color: tem cor e existe um anúncio mais antigo da variante."""
    if listing.color is None:
        return False
    older = await session.scalar(
        select(ChannelListing.id).where(
            ChannelListing.channel == CHANNEL,
            ChannelListing.variant_id == listing.variant_id,
            ChannelListing.status == "publicado",
            ChannelListing.id < listing.id,
        )
    )
    return older is not None


# --- Cores (User Products: cada cor é um item da mesma família) ------------------------------
COLORS = (
    "Preto",
    "Branco",
    "Cinza",
    "Verde",
    "Azul",
    "Amarelo",
    "Laranja",
    "Vermelho",
    "Rosa",
    "Roxo",
    "Dourado",
    "Marrom",
)
COLOR_ATTR = "COLOR"
# campos que o item novo herda do original (o resto o ML calcula)
_COPY_KEYS = ("category_id", "currency_id", "buying_mode", "condition", "listing_type_id")


def _color_of(item: dict[str, Any]) -> str | None:
    for attr in item.get("attributes") or []:
        if attr.get("id") == COLOR_ATTR:
            return str(attr.get("value_name") or "") or None
    return None


def color_item_payload(
    item: dict[str, Any], color: str, picture_id: str, writable: set[str]
) -> dict[str, Any]:
    """Corpo de POST /items para a cor nova: mesma família, mesmos atributos (só os que o
    vendedor pode gravar), COLOR trocado; foto colorida primeiro + as outras fotos do original
    a partir da 2ª (medidas)."""
    attrs = [
        {
            "id": a["id"],
            **({"value_id": a["value_id"]} if a.get("value_id") else {}),
            "value_name": a.get("value_name"),
        }
        for a in item.get("attributes") or []
        if a.get("id") in writable and a.get("id") != COLOR_ATTR and _filled(a)
    ]
    attrs.append({"id": COLOR_ATTR, "value_name": color})
    pictures = [{"id": picture_id}] + [
        {"id": p["id"]} for p in (item.get("pictures") or [])[1:2] if p.get("id")
    ]
    terms = [
        {"id": t["id"], "value_name": t.get("value_name")}
        for t in item.get("sale_terms") or []
        if t.get("id") and t.get("value_name")
    ]
    shipping = item.get("shipping") or {}
    return {
        "site_id": "MLB",
        "family_name": item["family_name"],
        **{k: item[k] for k in _COPY_KEYS if item.get(k) is not None},
        "price": item["price"],
        "available_quantity": max(int(item.get("available_quantity") or 0), 1),
        "pictures": pictures,
        "attributes": attrs,
        **({"sale_terms": terms} if terms else {}),
        **(
            {"shipping": free_shipping_change(True)["shipping"]}
            if shipping.get("free_shipping")
            else {}
        ),
    }


async def add_color(
    session: AsyncSession, listing_id: int, color: str, image: bytes
) -> ChannelListing:
    """Cria a cor ``color`` do anúncio: sobe a foto colorida e publica um item da mesma família
    (o ML junta os itens da família numa página com o botão de cor). O pedido dessa cor cai na
    mesma variante, com a cor no título do item."""
    if color not in COLORS:
        raise MLError(f"cor fora da cartela: {color}")
    base = await _published(session, listing_id)
    older = await session.scalar(
        select(ChannelListing.id).where(
            ChannelListing.channel == CHANNEL,
            ChannelListing.variant_id == base.variant_id,
            ChannelListing.status == "publicado",
            ChannelListing.id < base.id,
        )
    )
    if older is not None:  # cor nova sempre a partir do anúncio original da variante
        raise MLError(f"use o anúncio original ({older}) para criar cores", status=409)
    token = await access_token(session)
    ml = await client(session)
    try:
        item = await ml.get(token, f"/items/{base.external_id}")
    except MercadoLivreError as exc:
        raise MLError(f"não consegui ler o anúncio no ML: {exc}") from exc
    if not item.get("family_name"):
        raise MLError("anúncio fora do modelo User Products: sem família para agrupar cores")
    current = _color_of(item)
    if base.color is None and current:
        base.color = current
    if current == color:
        raise MLError(f"o anúncio já é {color}")
    siblings = (
        await session.scalars(
            select(ChannelListing.color).where(
                ChannelListing.channel == CHANNEL,
                ChannelListing.variant_id == base.variant_id,
                ChannelListing.status == "publicado",
            )
        )
    ).all()
    if color in siblings:
        raise MLError(f"a cor {color} já está anunciada", status=409)
    category = str(item.get("category_id") or base.category_id)
    catalog = await ml.category_attributes(token, category)
    tags = {str(a.get("id")): (a.get("tags") or {}) for a in catalog}
    color_tags = tags.get(COLOR_ATTR)
    if color_tags is None or not (
        color_tags.get("allow_variations") or color_tags.get("variation_attribute")
    ):
        raise MLError(f"a categoria {category} não aceita cor como variação: {color_tags}")
    writable = {
        i for i, t in tags.items() if not any(t.get(s) for s in ("read_only", "fixed", "hidden"))
    }
    try:
        picture = await ml.upload_picture(token, image, f"cor-{color.lower()}.jpg")
        created = await ml.create_item(token, color_item_payload(item, color, picture, writable))
    except MercadoLivreError as exc:
        raise MLError("; ".join([f"o Mercado Livre recusou a cor: {exc}", *exc.cause])) from exc
    listing = ChannelListing(
        product_id=base.product_id,
        variant_id=base.variant_id,
        channel=CHANNEL,
        external_id=str(created["id"]),
        category_id=category,
        listing_type=base.listing_type,
        price=base.price,
        status="publicado",
        permalink=created.get("permalink"),
        fee=base.fee,
        color=color,
    )
    session.add(listing)
    try:
        text = (await ml.get(token, f"/items/{base.external_id}/description")).get("plain_text")
        if text:
            await ml.set_description(token, str(listing.external_id), str(text))
    except MercadoLivreError as exc:  # o item já existe: não desfaz
        listing.last_error = f"descrição não copiada: {exc}"[:2000]
    await audit.record(
        session,
        actor="admin",
        action="ml_cor",
        entity_type="product",
        entity_id=base.product_id,
        payload={"anuncio": base.external_id, "cor": color, "novo": listing.external_id},
    )
    await session.commit()
    return listing
