"""Retorno de autorização dos marketplaces (o navegador do dono volta para cá)."""

from html import escape
from typing import Annotated

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from print3d_api.db.session import get_session
from print3d_api.deps import get_queue
from print3d_api.services import fiscal
from print3d_api.services import mercadolivre as ml
from print3d_api.services import shopee as sp
from print3d_api.services import tiktok as tk
from print3d_channels.mercadolivre import MercadoLivreError
from print3d_channels.shopee import ShopeeError
from print3d_channels.tiktok import TikTokError

router = APIRouter(prefix="/v1/channels", tags=["canais"])


def _page(title: str, text: str, status: int = 200) -> HTMLResponse:
    body = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{escape(title)}</title><body style='font-family:system-ui;padding:40px'>"
        f"<h2>{escape(title)}</h2><p>{escape(text)}</p></body>"
    )
    return HTMLResponse(body, status_code=status)


@router.get("/mercadolivre/callback", response_class=HTMLResponse)
async def ml_callback(
    session: Annotated[AsyncSession, Depends(get_session)],
    redis: Annotated[ArqRedis, Depends(get_queue)],
    code: Annotated[str | None, Query(max_length=200)] = None,
    state: Annotated[str | None, Query(max_length=100)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> HTMLResponse:
    if error or not code or not state:
        return _page("Conexão cancelada", "Volte ao painel e tente de novo.", 400)
    try:
        nickname = await ml.finish_connect(session, redis, code, state)
    except (ml.MLError, MercadoLivreError) as exc:
        return _page("Não deu para conectar", str(exc), 400)
    return _page("Mercado Livre conectado ✅", f"Conta {nickname}. Pode fechar esta aba.")


@router.get("/shopee/callback", response_class=HTMLResponse)
async def shopee_callback(
    session: Annotated[AsyncSession, Depends(get_session)],
    redis: Annotated[ArqRedis, Depends(get_queue)],
    code: Annotated[str | None, Query(max_length=200)] = None,
    shop_id: Annotated[str | None, Query(max_length=30, pattern=r"^\d+$")] = None,
    state: Annotated[str | None, Query(max_length=100)] = None,
) -> HTMLResponse:
    if not code or not shop_id or not state:
        return _page("Conexão cancelada", "Volte ao painel e tente de novo.", 400)
    try:
        name = await sp.finish_connect(session, redis, code, shop_id, state)
    except (sp.ShopeeServiceError, ShopeeError) as exc:
        return _page("Não deu para conectar", str(exc), 400)
    return _page("Shopee conectada ✅", f"Loja {name}. Pode fechar esta aba.")


@router.get("/tiktok/callback", response_class=HTMLResponse)
async def tiktok_callback(
    session: Annotated[AsyncSession, Depends(get_session)],
    redis: Annotated[ArqRedis, Depends(get_queue)],
    code: Annotated[str | None, Query(max_length=300)] = None,
    state: Annotated[str | None, Query(max_length=100)] = None,
) -> HTMLResponse:
    if not code or not state:
        return _page("Conexão cancelada", "Volte ao painel e tente de novo.", 400)
    try:
        name = await tk.finish_connect(session, redis, code, state)
    except (tk.TikTokServiceError, TikTokError) as exc:
        return _page("Não deu para conectar", str(exc), 400)
    return _page("TikTok Shop conectado ✅", f"Loja {name}. Pode fechar esta aba.")


@router.get("/etiqueta/{token}", response_model=None)
async def label(
    session: Annotated[AsyncSession, Depends(get_session)],
    token: Annotated[str, Path(min_length=20, max_length=400)],
) -> Response:
    """Link do e-mail da nota: etiqueta de envio do ML em PDF (token cifrado, vale 30 dias)."""
    order_id = fiscal.order_from_label_token(token)
    if order_id is None:
        return _page("Link expirado", "Peça o reenvio pelo painel (pedido → Nota fiscal).", 404)
    try:
        pdf = await fiscal.label_pdf(session, order_id)
    except fiscal.FiscalError as exc:
        return _page(
            "Etiqueta ainda não disponível",
            f"{exc}. O ML libera a etiqueta alguns minutos depois de receber a nota.",
            exc.status,
        )
    return Response(
        pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="etiqueta-{order_id}.pdf"',
            "Cache-Control": "no-store",
        },
    )
