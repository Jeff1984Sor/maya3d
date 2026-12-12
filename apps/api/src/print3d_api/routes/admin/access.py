"""Login do painel (senha + segundo fator). Só o servidor do painel chama: robô não entra."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from print3d_api.db.session import get_session
from print3d_api.security import require_panel
from print3d_api.services import access

router = APIRouter(prefix="/access", tags=["admin: acesso"], dependencies=[Depends(require_panel)])


class LoginIn(BaseModel):
    password: str = Field(max_length=200)
    code: str | None = Field(default=None, max_length=12)
    new_password: str | None = Field(default=None, max_length=200)


class LoginOut(BaseModel):
    step: str
    secret: str | None = None
    qr: str | None = None


@router.post("/login", response_model=LoginOut)
async def login(
    payload: LoginIn, session: Annotated[AsyncSession, Depends(get_session)]
) -> LoginOut:
    try:
        result = await access.login(
            session,
            password=payload.password,
            code=payload.code,
            new_password=payload.new_password,
        )
    except access.AccessDenied as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except access.WeakPassword as exc:
        raise HTTPException(422, str(exc)) from exc
    except access.AccessError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return LoginOut(**result)
