"""Painel → Mercado Livre: conectar a conta, prévia com tarifa real, anunciar e responder."""

import base64
from collections.abc import Sequence
from decimal import Decimal
from typing import Annotated, Any, Literal

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from print3d_api.db.session import get_session
from print3d_api.deps import get_queue
from print3d_api.models import ChannelAccount, ChannelListing, MarketplaceQuestion
from print3d_api.services import audit
from print3d_api.services import mercadolivre as ml
from print3d_channels.mercadolivre import MercadoLivreError

router = APIRouter(prefix="/mercadolivre", tags=["admin: mercado livre"])
Session = Annotated[AsyncSession, Depends(get_session)]
Redis = Annotated[ArqRedis, Depends(get_queue)]
ListingType = Annotated[str, Field(pattern=r"^(gold_special|gold_pro)$")]


class PreviewIn(BaseModel):
    variant_id: int
    price: Decimal = Field(gt=0, le=100_000)
    listing_type: ListingType = "gold_special"
    category_id: Annotated[str | None, Field(pattern=r"^MLB\d{1,12}$")] = None


class PublishIn(PreviewIn):
    attributes: dict[str, str] = Field(default_factory=dict, max_length=30)


class AnswerIn(BaseModel):
    text: str = Field(min_length=2, max_length=2000)


class ListingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    product_id: int
    variant_id: int
    external_id: str | None
    category_id: str | None = None
    listing_type: str | None
    price: Decimal
    status: str
    permalink: str | None
    last_error: str | None
    fee: Decimal | None
    color: str | None = None


class QuestionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    item_external_id: str | None
    product_id: int | None
    text: str
    status: str
    answer: str | None


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, ml.MLError):
        return HTTPException(exc.status, str(exc))
    return HTTPException(502, f"Mercado Livre: {exc}")


ERRORS = (ml.MLError, MercadoLivreError)


@router.get("/status")
async def get_status(session: Session) -> dict[str, Any]:
    return await ml.status(session)


@router.post("/connect")
async def connect(session: Session, redis: Redis) -> dict[str, str]:
    """Link para o dono autorizar a loja no Mercado Livre (vale 10 minutos)."""
    try:
        return {"url": await ml.connect_url(session, redis)}
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("/health")
async def health(session: Session) -> dict[str, Any]:
    """Status real de cada anúncio no ML + infrações (motivo e correção pedida)."""
    try:
        return await ml.listing_health(session)
    except ERRORS as exc:
        raise _http(exc) from exc


@router.post("/orders/sync")
async def sync_orders(session: Session, auto: bool = False) -> dict[str, Any]:
    """Importa vendas pagas dos últimos 7 dias que não chegaram pela notificação.
    auto=true (ao abrir Pedidos) só roda se a última busca tiver mais de 5 minutos."""
    try:
        return await ml.sync_orders(session, min_interval=300 if auto else 0)
    except ERRORS as exc:
        raise _http(exc) from exc


@router.delete("/account", status_code=204)
async def disconnect(session: Session) -> None:
    account = await session.get(ChannelAccount, ml.CHANNEL)
    if account is not None:
        await session.delete(account)
        await audit.record(session, actor="admin", action="ml_desconectado")
        await session.commit()


@router.post("/preview")
async def preview(payload: PreviewIn, session: Session) -> dict[str, Any]:
    try:
        return await ml.preview(
            session, payload.variant_id, payload.price, payload.listing_type, payload.category_id
        )
    except ERRORS as exc:
        raise _http(exc) from exc


@router.post("/listings", response_model=ListingOut)
async def publish(payload: PublishIn, session: Session) -> ChannelListing:
    try:
        return await ml.publish(
            session,
            payload.variant_id,
            payload.price,
            payload.listing_type,
            payload.attributes,
            payload.category_id,
        )
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("/listings", response_model=list[ListingOut])
async def listings(session: Session, product_id: int | None = None) -> Sequence[ChannelListing]:
    stmt = select(ChannelListing).where(ChannelListing.channel == ml.CHANNEL)
    if product_id:
        stmt = stmt.where(ChannelListing.product_id == product_id)
    return (await session.scalars(stmt.order_by(ChannelListing.id.desc()))).all()


@router.get("/questions", response_model=list[QuestionOut])
async def questions(session: Session) -> Sequence[MarketplaceQuestion]:
    stmt = (
        select(MarketplaceQuestion)
        .where(MarketplaceQuestion.channel == ml.CHANNEL)
        .order_by(MarketplaceQuestion.status.desc(), MarketplaceQuestion.id.desc())
        .limit(200)
    )
    return (await session.scalars(stmt)).all()


@router.post("/questions/{question_id}/answer", response_model=QuestionOut)
async def answer(question_id: int, payload: AnswerIn, session: Session) -> MarketplaceQuestion:
    try:
        return await ml.answer(session, question_id, payload.text)
    except ERRORS as exc:
        raise _http(exc) from exc


class RefreshOut(BaseModel):
    listing_id: int
    pictures: int


@router.post("/listings/{listing_id}/refresh", response_model=RefreshOut)
async def refresh(listing_id: int, session: Session) -> RefreshOut:
    """Reenvia fotos (na ordem do produto) e descrição com medidas para o anúncio."""
    try:
        return RefreshOut(**await ml.refresh_listing(session, listing_id))
    except ERRORS as exc:
        raise _http(exc) from exc


class ListingTypeIn(BaseModel):
    listing_type: ListingType


@router.put("/listings/{listing_id}/listing-type", response_model=ListingOut)
async def set_listing_type(
    listing_id: int, payload: ListingTypeIn, session: Session
) -> ChannelListing:
    """Clássico (gold_special) ou Premium (gold_pro)."""
    try:
        return await ml.set_listing_type(session, listing_id, payload.listing_type)
    except ERRORS as exc:
        raise _http(exc) from exc


class PriceIn(BaseModel):
    price: Decimal = Field(gt=0, le=Decimal("100000"))


class PriceOut(BaseModel):
    listing_id: int
    price: Decimal  # o que o Mercado Livre gravou


@router.put("/listings/{listing_id}/price", response_model=PriceOut)
async def set_price(listing_id: int, payload: PriceIn, session: Session) -> PriceOut:
    """Troca o preço do anúncio no ML (ex.: promoção)."""
    try:
        saved = await ml.set_listing_price(session, listing_id, payload.price)
    except ERRORS as exc:
        raise _http(exc) from exc
    return PriceOut(listing_id=listing_id, price=saved)


RAW_FIELDS = (
    "id", "title", "family_name", "user_product_id", "status", "sub_status", "sold_quantity",
    "catalog_listing", "catalog_product_id", "domain_id", "category_id", "tags", "listing_type_id",
)  # fmt: skip


@router.get("/listings/{listing_id}/raw")
async def raw_item(listing_id: int, session: Session) -> dict[str, Any]:
    """Campos-chave do anúncio como o ML guarda (diagnóstico de edição recusada)."""
    try:
        listing = await ml.published_listing(session, listing_id)
        token = await ml.access_token(session)
        client = await ml.client(session)
        item = await client.get(token, f"/items/{listing.external_id}")
    except ERRORS as exc:
        raise _http(exc) from exc
    return {k: item.get(k) for k in RAW_FIELDS}


class TitleIn(BaseModel):
    title: str = Field(min_length=3, max_length=60)


@router.put("/listings/{listing_id}/title")
async def set_title(listing_id: int, payload: TitleIn, session: Session) -> dict[str, Any]:
    """Troca o título no ML (correção de moderação: título e foto precisam bater)."""
    try:
        saved = await ml.set_listing_title(session, listing_id, payload.title)
    except ERRORS as exc:
        raise _http(exc) from exc
    except Exception as exc:  # diagnóstico: o painel/robô vê o motivo em vez de um 500 mudo
        raise HTTPException(500, f"{type(exc).__name__}: {str(exc)[:300]}") from exc
    return {"listing_id": listing_id, "title": saved}


class FreeShippingIn(BaseModel):
    enabled: bool = True


class FreeShippingOut(BaseModel):
    listing_id: int
    free_shipping: bool  # o que o Mercado Livre gravou


@router.put("/listings/{listing_id}/free-shipping", response_model=FreeShippingOut)
async def free_shipping(
    listing_id: int, payload: FreeShippingIn, session: Session
) -> FreeShippingOut:
    """Liga/desliga o frete grátis de um anúncio (o vendedor paga o frete)."""
    try:
        saved = await ml.set_free_shipping(session, listing_id, payload.enabled)
    except ERRORS as exc:
        raise _http(exc) from exc
    return FreeShippingOut(listing_id=listing_id, free_shipping=saved)


class StatusIn(BaseModel):
    status: Literal["active", "paused"]


class StatusOut(BaseModel):
    listing_id: int
    status: str  # o que o Mercado Livre gravou


@router.put("/listings/{listing_id}/status", response_model=StatusOut)
async def set_status(listing_id: int, payload: StatusIn, session: Session) -> StatusOut:
    """Pausa (paused) ou reativa (active) um anúncio no ML."""
    try:
        saved = await ml.set_listing_status(session, listing_id, payload.status)
    except ERRORS as exc:
        raise _http(exc) from exc
    return StatusOut(listing_id=listing_id, status=saved)


class ItemApiIn(BaseModel):
    method: Literal["GET", "POST", "PUT", "DELETE"] = "GET"
    sub: str = Field(default="", max_length=60)
    body: dict[str, Any] | list[Any] | None = None
    version: str | None = Field(default=None, max_length=40)


@router.post("/listings/{listing_id}/api")
async def item_api(listing_id: int, payload: ItemApiIn, session: Session) -> dict[str, Any]:
    """Acesso restrito do robô: atacado (preço por quantidade) e prazo de fabricação."""
    try:
        return await ml.item_api(
            session, listing_id, payload.method, payload.sub, payload.body, payload.version
        )
    except ERRORS as exc:
        raise _http(exc) from exc


class ColorIn(BaseModel):
    color: Literal[ml.COLORS]  # type: ignore[valid-type]
    image_base64: str = Field(min_length=100, max_length=8_000_000)  # JPEG da peça nessa cor


@router.post("/listings/{listing_id}/colors", response_model=ListingOut)
async def add_color(listing_id: int, payload: ColorIn, session: Session) -> ChannelListing:
    """Cria a cor no anúncio (item da mesma família, com a foto da peça nessa cor)."""
    try:
        image = base64.b64decode(payload.image_base64, validate=True)
    except ValueError as exc:
        raise HTTPException(422, "imagem inválida (base64)") from exc
    try:
        return await ml.add_color(session, listing_id, payload.color, image)
    except ERRORS as exc:
        raise _http(exc) from exc


class AttributeIn(BaseModel):
    id: str = Field(pattern=r"^[A-Z0-9_]{2,60}$")
    value_id: str | None = Field(default=None, max_length=40)
    value_name: str | None = Field(default=None, max_length=255)


class AttributesIn(BaseModel):
    attributes: list[AttributeIn] = Field(min_length=1, max_length=60)


class AttributesOut(BaseModel):
    listing_id: int
    saved: list[str]  # ids que o Mercado Livre devolveu gravados


@router.get("/listings/{listing_id}/attributes")
async def get_attributes(listing_id: int, session: Session) -> dict[str, Any]:
    """Ficha técnica do anúncio: preenchidos, faltando (com valores aceitos) e nota do ML."""
    try:
        return await ml.listing_attributes(session, listing_id)
    except ERRORS as exc:
        raise _http(exc) from exc


@router.put("/listings/{listing_id}/attributes", response_model=AttributesOut)
async def put_attributes(listing_id: int, payload: AttributesIn, session: Session) -> AttributesOut:
    """Preenche atributos da ficha técnica (os que não vierem ficam como estão)."""
    attrs = [a.model_dump(exclude_none=True) for a in payload.attributes]
    if any("value_id" not in a and "value_name" not in a for a in attrs):
        raise HTTPException(422, "cada atributo precisa de value_id ou value_name")
    try:
        saved = await ml.set_listing_attributes(session, listing_id, attrs)
    except ERRORS as exc:
        raise _http(exc) from exc
    return AttributesOut(listing_id=listing_id, saved=saved)


@router.delete("/listings/{listing_id}", response_model=ListingOut)
async def close(listing_id: int, session: Session) -> ChannelListing:
    """Encerra e apaga o anúncio no Mercado Livre (ação sem volta)."""
    try:
        return await ml.close_listing(session, listing_id)
    except ERRORS as exc:
        raise _http(exc) from exc
