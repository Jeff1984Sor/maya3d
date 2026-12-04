"""Painel → TikTok Shop: conectar a loja e trazer os pedidos pagos."""

from typing import Annotated, Any

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from print3d_api.db.session import get_session
from print3d_api.deps import get_queue
from print3d_api.models import ChannelAccount
from print3d_api.services import audit
from print3d_api.services import tiktok as tk
from print3d_channels.tiktok import TikTokError

router = APIRouter(prefix="/tiktok", tags=["admin: tiktok shop"])
Session = Annotated[AsyncSession, Depends(get_session)]
ERRORS = (tk.TikTokServiceError, TikTokError)


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, tk.TikTokServiceError):
        return HTTPException(exc.status, str(exc))
    return HTTPException(502, f"TikTok Shop: {exc}")


@router.get("/status")
async def get_status(session: Session) -> dict[str, Any]:
    return await tk.status(session)


@router.post("/connect")
async def connect(
    session: Session, redis: Annotated[ArqRedis, Depends(get_queue)]
) -> dict[str, str]:
    """Link para o dono autorizar a loja no TikTok Shop (vale 10 minutos)."""
    try:
        return {"url": await tk.connect_url(session, redis)}
    except ERRORS as exc:
        raise _http(exc) from exc


@router.post("/orders/sync")
async def sync_orders(session: Session, auto: bool = False) -> dict[str, Any]:
    """Importa vendas pagas dos últimos 7 dias que não chegaram pelo webhook.
    auto=true (ao abrir Pedidos) só roda se a última busca tiver mais de 5 minutos."""
    try:
        return await tk.sync_orders(session, min_interval=300 if auto else 0)
    except ERRORS as exc:
        raise _http(exc) from exc


@router.delete("/account", status_code=204)
async def disconnect(session: Session) -> None:
    account = await session.get(ChannelAccount, tk.CHANNEL)
    if account is not None:
        await session.delete(account)
        await audit.record(session, actor="admin", action="tiktok_desconectado")
        await session.commit()
