"""TikTok Shop na operação: conectar a loja e receber os pedidos pagos (webhook + busca).

Mesmas regras dos outros marketplaces: sem contato fora da plataforma; comissão vem da tabela
de tarifas (canal "tiktok"), nunca do código. O webhook é verificado pela assinatura (HMAC com o
app secret) e o pedido é relido na API do TikTok com o NOSSO token. O pedido aponta a variante
pelo SKU do vendedor (seller_sku = SKU da variante, como na planilha de cadastro).
"""

import logging
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from print3d_api.models import ChannelAccount, ChannelListing, Order, Variant
from print3d_api.schemas.orders import OrderCreate, OrderItemIn
from print3d_api.services import audit, integrations, orders
from print3d_channels.tiktok import (
    PAID_STATUSES,
    WEBHOOK_ORDER_STATUS,
    ShopTokens,
    TikTokError,
    TikTokShop,
    order_address,
    order_lines,
    verify_webhook,
)

log = logging.getLogger("print3d.tiktok")
CHANNEL = "tiktok"
STATE_TTL = 600
REFRESH_MARGIN = timedelta(minutes=30)
SYNC_DAYS = 7
_last_sync = 0.0


class TikTokServiceError(Exception):
    def __init__(self, message: str, *, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


async def _settings(session: AsyncSession) -> dict[str, str | None]:
    values = await integrations.load(session)
    keys = ("TIKTOK_APP_KEY", "TIKTOK_APP_SECRET", "PUBLIC_API_URL")
    return {k: values.get(k) or integrations.env_value(k) for k in keys}


async def client(session: AsyncSession) -> TikTokShop:
    s = await _settings(session)
    if not s["TIKTOK_APP_KEY"] or not s["TIKTOK_APP_SECRET"]:
        raise TikTokServiceError(
            "TikTok Shop não configurado: App Key e App Secret em Integrações", status=503
        )
    return TikTokShop(s["TIKTOK_APP_KEY"], s["TIKTOK_APP_SECRET"])


async def connect_url(session: AsyncSession, redis: Redis) -> str:
    tk = await client(session)
    state = secrets.token_urlsafe(24)
    await redis.set(f"print3d:tiktok:state:{state}", "1", ex=STATE_TTL)
    return tk.authorization_url(state)


async def _save(
    session: AsyncSession, tokens: ShopTokens, shop: dict[str, Any] | None = None
) -> ChannelAccount:
    vault = integrations.vault()
    if vault is None:
        raise TikTokServiceError("servidor sem FERNET_KEY: não dá para guardar tokens", status=503)
    account = await session.get(ChannelAccount, CHANNEL) or ChannelAccount(channel=CHANNEL)
    session.add(account)
    if shop is not None:
        account.external_user_id = str(shop.get("id") or "")[:40]
        account.nickname = str(shop.get("name") or tokens.seller_name or "")[:120] or None
        account.extra = {
            "cipher": shop.get("cipher"),
            "region": shop.get("region"),
            "code": shop.get("code"),
        }
    account.access_token_enc = vault.encrypt(tokens.access_token)
    account.refresh_token_enc = vault.encrypt(tokens.refresh_token)
    account.expires_at = tokens.expires_at
    account.status = "conectada"
    return account


async def finish_connect(session: AsyncSession, redis: Redis, code: str, state: str) -> str:
    if not await redis.getdel(f"print3d:tiktok:state:{state}"):
        raise TikTokServiceError("link de conexão expirado ou inválido: comece de novo no painel")
    tk = await client(session)
    tokens = await tk.exchange_code(code)
    shops = await tk.authorized_shops(tokens.access_token)
    if not shops:
        raise TikTokServiceError("o TikTok não liberou nenhuma loja para este app")
    shop = next((s for s in shops if str(s.get("region", "")).upper() == "BR"), shops[0])
    account = await _save(session, tokens, shop)
    await audit.record(
        session, actor="admin", action="tiktok_conectado", payload={"loja": account.nickname}
    )
    await session.commit()
    return account.nickname or "loja"


async def access_token(session: AsyncSession) -> tuple[str, str]:
    """(token, shop_cipher) válidos; renova antes de vencer, com trava."""
    account = await session.scalar(
        select(ChannelAccount).where(ChannelAccount.channel == CHANNEL).with_for_update()
    )
    vault = integrations.vault()
    if account is None or vault is None:
        raise TikTokServiceError("loja do TikTok Shop não conectada", status=409)
    cipher = str((account.extra or {}).get("cipher") or "")
    if account.expires_at - REFRESH_MARGIN > datetime.now(UTC):
        return vault.decrypt(account.access_token_enc), cipher
    tk = await client(session)
    try:
        tokens = await tk.refresh(vault.decrypt(account.refresh_token_enc))
    except TikTokError as exc:
        account.status = "erro"
        await session.commit()
        raise TikTokServiceError(f"reconecte a loja do TikTok Shop ({exc})", status=409) from exc
    await _save(session, tokens)
    await session.commit()
    return tokens.access_token, cipher


async def status(session: AsyncSession) -> dict[str, Any]:
    s = await _settings(session)
    account = await session.get(ChannelAccount, CHANNEL)
    return {
        "configured": bool(s["TIKTOK_APP_KEY"] and s["TIKTOK_APP_SECRET"]),
        "https_ready": bool(s["PUBLIC_API_URL"] and s["PUBLIC_API_URL"].startswith("https://")),
        "connected": account is not None and account.status == "conectada",
        "shop": account.nickname if account else None,
        "status": account.status if account else None,
        "webhook_path": "/v1/webhooks/tiktok",
        "callback_path": "/v1/channels/tiktok/callback",
    }


# --- Pedidos ---------------------------------------------------------------------------------
async def _variant_for(session: AsyncSession, seller_sku: str, sku_id: str) -> int | None:
    if sku_id:
        listing = await session.scalar(
            select(ChannelListing).where(
                ChannelListing.channel == CHANNEL, ChannelListing.external_id == f"tiktok-{sku_id}"
            )
        )
        if listing is not None:
            return listing.variant_id
    if seller_sku:
        return await session.scalar(select(Variant.id).where(Variant.sku == seller_sku))
    return None


async def import_order(session: AsyncSession, data: dict[str, Any]) -> str:
    external = str(data.get("id") or "")
    if not external:
        return "pedido sem id"
    if str(data.get("status")) not in PAID_STATUSES:
        return f"pedido {external} ainda não pago ({data.get('status')})"
    if await session.scalar(
        select(Order.id).where(Order.channel == CHANNEL, Order.external_id == external)
    ):
        return "pedido já importado"
    items = [
        OrderItemIn(
            variant_id=await _variant_for(session, line.seller_sku, line.sku_id),
            title=line.title,
            quantity=line.quantity,
            unit_price=line.unit_price,
        )
        for line in order_lines(data)
    ]
    if not items:
        return "pedido sem itens"
    order = await orders.create_order(
        session,
        OrderCreate(
            channel=CHANNEL,
            external_id=external,
            customer_id=None,  # sem contato fora da plataforma
            items=items,
            shipping_address=order_address(data),
            notes="Pedido do TikTok Shop: falar com o comprador só pelo TikTok. NF-e na série 2.",
        ),
    )
    await audit.record(
        session, actor="sistema", action="tiktok_pedido", payload={"pedido": order.number}
    )
    await session.commit()
    return f"pedido #{order.number} importado"


async def sync_orders(
    session: AsyncSession, days: int = SYNC_DAYS, *, min_interval: int = 0
) -> dict[str, Any]:
    """Busca os pedidos pagos dos últimos dias que não chegaram pelo webhook."""
    global _last_sync
    if min_interval and time.monotonic() - _last_sync < min_interval:
        return {"skipped": True}
    _last_sync = time.monotonic()
    account = await session.get(ChannelAccount, CHANNEL)
    if account is None or account.status != "conectada":
        return {"connected": False, "imported": 0}
    token, cipher = await access_token(session)
    tk = await client(session)
    since = int((datetime.now(UTC) - timedelta(days=days)).timestamp())
    imported, seen, page = 0, 0, None
    for _ in range(20):  # até 1000 pedidos por busca
        try:
            found, page = await tk.search_orders(token, cipher, {"update_time_ge": since}, page)
        except TikTokError as exc:
            raise TikTokServiceError(
                f"o TikTok recusou a busca de pedidos: {exc}", status=502
            ) from exc
        for data in found:
            seen += 1
            if str(data.get("status")) in PAID_STATUSES:
                result = await import_order(session, data)
                imported += result.endswith("importado")
        if not page:
            break
    return {"connected": True, "seen": seen, "imported": imported}


# --- Webhook ---------------------------------------------------------------------------------
async def verify(session: AsyncSession, raw: bytes, authorization: str | None) -> bool:
    s = await _settings(session)
    if not s["TIKTOK_APP_KEY"] or not s["TIKTOK_APP_SECRET"]:
        return False
    return verify_webhook(s["TIKTOK_APP_KEY"], s["TIKTOK_APP_SECRET"], raw, authorization)


async def handle_webhook(session: AsyncSession, payload: dict[str, Any]) -> str:
    account = await session.get(ChannelAccount, CHANNEL)
    if account is None or (
        payload.get("shop_id") and str(payload.get("shop_id")) != account.external_user_id
    ):
        return "ignorada: loja diferente"
    if payload.get("type") != WEBHOOK_ORDER_STATUS:
        return f"ignorada: tipo {payload.get('type')}"
    data = payload.get("data") or {}
    order_id = str(data.get("order_id") or "")
    if not order_id or str(data.get("order_status")) not in PAID_STATUSES:
        return "pedido ainda não pago"
    token, cipher = await access_token(session)
    try:
        detail = await (await client(session)).order_detail(token, cipher, order_id)
    except TikTokError as exc:
        return f"falha ao ler o pedido {order_id}: {exc}"
    return await import_order(session, detail)
