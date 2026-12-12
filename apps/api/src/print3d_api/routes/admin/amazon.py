"""Painel → Amazon: testar a conexão, prévia validada pela Amazon e anúncio por variante."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from print3d_api.db.session import get_session
from print3d_api.models import ChannelListing
from print3d_api.routes.admin.mercadolivre import ListingOut
from print3d_api.services import amazon as az
from print3d_channels.amazon import AmazonError

router = APIRouter(prefix="/amazon", tags=["admin: amazon"])
Session = Annotated[AsyncSession, Depends(get_session)]
ERRORS = (az.AmazonServiceError, AmazonError)


class DraftIn(BaseModel):
    variant_id: int
    price: Decimal | None = Field(default=None, gt=0, le=100_000)  # vazio = motor de preço
    product_type: Annotated[str | None, Field(pattern=r"^[A-Z0-9_]{2,60}$")] = None
    attributes: dict[str, Annotated[str, Field(max_length=500)]] = Field(
        default_factory=dict, max_length=40
    )


class BatchIn(BaseModel):
    items: list[DraftIn] = Field(min_length=1, max_length=10)


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, az.AmazonServiceError):
        return HTTPException(exc.status, str(exc))
    return HTTPException(502, f"Amazon: {exc}")


@router.get("/status")
async def status(session: Session) -> dict[str, Any]:
    return await az.status(session)


@router.post("/test")
async def check_connection(session: Session) -> dict[str, Any]:
    try:
        return await az.check_connection(session)
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("/candidates")
async def candidates(session: Session) -> list[dict[str, Any]]:
    return await az.candidates(session)


@router.post("/preview")
async def preview(payload: DraftIn, session: Session) -> dict[str, Any]:
    try:
        return await az.preview(session, **payload.model_dump())
    except ERRORS as exc:
        raise _http(exc) from exc


@router.post("/preview/batch")
async def preview_batch(payload: BatchIn, session: Session) -> list[dict[str, Any]]:
    try:
        return await az.preview_batch(session, [i.model_dump() for i in payload.items])
    except ERRORS as exc:
        raise _http(exc) from exc


@router.post("/listings", response_model=ListingOut)
async def publish(payload: DraftIn, session: Session) -> ChannelListing:
    try:
        return await az.publish(session, **payload.model_dump())
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("/listings", response_model=list[ListingOut])
async def listings(session: Session, product_id: int | None = None) -> Sequence[ChannelListing]:
    stmt = select(ChannelListing).where(ChannelListing.channel == az.CHANNEL)
    if product_id:
        stmt = stmt.where(ChannelListing.product_id == product_id)
    return (await session.scalars(stmt.order_by(ChannelListing.id.desc()))).all()


@router.post("/listings/{listing_id}/refresh", response_model=ListingOut)
async def refresh(listing_id: int, session: Session) -> ChannelListing:
    try:
        return await az.refresh(session, listing_id)
    except ERRORS as exc:
        raise _http(exc) from exc
