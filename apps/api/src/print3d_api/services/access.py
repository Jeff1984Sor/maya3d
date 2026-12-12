"""Acesso ao painel: senha forte com troca anual e segundo fator (TOTP, RFC 6238).

A senha do .env (ADMIN_PASSWORD) serve só para o primeiro acesso: o login obriga a criar uma
senha nova (guardada como hash scrypt, cifrado) e a ligar o aplicativo autenticador.
Perdeu a senha ou o celular? ops/admin-password.sh no servidor zera e recomeça.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import segno
from sqlalchemy.ext.asyncio import AsyncSession

from print3d_api.models import IntegrationSetting
from print3d_api.services import audit, integrations
from print3d_core.security import TokenVault

HASH_KEY = "PANEL_PASSWORD_HASH"
SET_AT_KEY = "PANEL_PASSWORD_SET_AT"
TOTP_KEY = "PANEL_TOTP_SECRET"
PENDING_KEY = "PANEL_TOTP_PENDING"
LAST_KEY = "PANEL_TOTP_LAST"  # último intervalo aceito: o mesmo código não vale duas vezes
PASSWORD_KEYS = (HASH_KEY, SET_AT_KEY)
MFA_KEYS = (TOTP_KEY, PENDING_KEY, LAST_KEY)

PASSWORD_MAX_AGE = timedelta(days=365)
MIN_LENGTH = 12
STEP_SECONDS = 30


class AccessError(Exception):
    """Configuração do servidor impede o login."""


class AccessDenied(Exception):
    """Senha ou código errado (conta para o bloqueio por tentativas)."""


class WeakPassword(Exception):
    pass


def check_strength(password: str) -> None:
    missing = []
    if len(password) < MIN_LENGTH:
        missing.append(f"ao menos {MIN_LENGTH} caracteres")
    if not any(c.islower() for c in password) or not any(c.isupper() for c in password):
        missing.append("letras maiúsculas e minúsculas")
    if not any(c.isdigit() for c in password):
        missing.append("um número")
    if not any(not c.isalnum() and not c.isspace() for c in password):
        missing.append("um caractere especial (ex.: ! @ # %)")
    if missing:
        raise WeakPassword("A senha nova precisa ter " + ", ".join(missing) + ".")


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    salt, _, _ = stored.partition("$")
    return hmac.compare_digest(hash_password(password, bytes.fromhex(salt)), stored)


def totp(secret: str, counter: int) -> str:
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def match_totp(secret: str, code: str, last: int, now: float | None = None) -> int | None:
    """Intervalo que bateu (aceita 30 s de diferença de relógio) ou None."""
    code = "".join(c for c in code if c.isdigit())
    current = int((time.time() if now is None else now) // STEP_SECONDS)
    for counter in (current, current - 1, current + 1):
        if counter > last and hmac.compare_digest(totp(secret, counter), code):
            return counter
    return None


async def _put(session: AsyncSession, key: str, value: str, vault: TokenVault | None) -> None:
    stored, secret = (vault.encrypt(value), True) if vault else (value, False)
    row = await session.get(IntegrationSetting, key)
    if row is None:
        session.add(IntegrationSetting(key=key, value=stored, secret=secret))
    else:
        row.value, row.secret = stored, secret


async def _get(session: AsyncSession, key: str, vault: TokenVault | None) -> str | None:
    # Segredo que não decifra estoura de propósito: nunca cair de volta na senha do .env.
    row = await session.get(IntegrationSetting, key)
    if row is None:
        return None
    return vault.decrypt(row.value) if vault else row.value


async def reset(session: AsyncSession, *, mfa: bool) -> None:
    for key in (*PASSWORD_KEYS, *(MFA_KEYS if mfa else ())):
        row = await session.get(IntegrationSetting, key)
        if row is not None:
            await session.delete(row)
    await audit.record(session, actor="servidor", action="acesso_zerado", payload={"mfa": mfa})
    await session.commit()


async def login(
    session: AsyncSession,
    *,
    password: str,
    code: str | None = None,
    new_password: str | None = None,
    label: str = "Painel",
) -> dict[str, Any]:
    """Um passo do login. Devolve {"step": "code" | "new_password" | "enroll" | "ok", ...}."""
    vault = integrations.vault()
    if vault is None:
        raise AccessError("servidor sem FERNET_KEY: não dá para proteger o acesso")

    stored = await _get(session, HASH_KEY, vault)
    if stored is not None:
        valid = verify_password(password, stored)
    else:
        first = integrations.env_value("ADMIN_PASSWORD")
        if not first:
            raise AccessError("Painel sem senha configurada no servidor (ADMIN_PASSWORD).")
        valid = hmac.compare_digest(password.encode(), first.encode())
    if not valid:
        raise AccessDenied("Senha incorreta.")

    # O segundo fator vem antes da troca: senha vencida sozinha não deixa ninguém criar outra.
    secret = await _get(session, TOTP_KEY, vault)
    if secret is not None:
        if not code:
            return {"step": "code"}
        last = int(await _get(session, LAST_KEY, None) or 0)
        counter = match_totp(secret, code, last)
        if counter is None:
            raise AccessDenied("Código incorreto ou já usado. Espere o próximo.")

    set_at = await _get(session, SET_AT_KEY, None)
    expired = set_at is None or (
        datetime.fromisoformat(set_at) + PASSWORD_MAX_AGE <= datetime.now(UTC)
    )
    if stored is None or expired:
        if not new_password:
            return {"step": "new_password"}
        check_strength(new_password)
        if hmac.compare_digest(new_password.encode(), password.encode()):
            raise WeakPassword("A senha nova precisa ser diferente da atual.")
        await _put(session, HASH_KEY, hash_password(new_password), vault)
        await _put(session, SET_AT_KEY, datetime.now(UTC).isoformat(), None)
        await audit.record(session, actor="admin", action="senha_painel_trocada")

    if secret is None:
        pending = await _get(session, PENDING_KEY, vault)
        if pending is None:
            pending = base64.b32encode(secrets.token_bytes(20)).decode()
            await _put(session, PENDING_KEY, pending, vault)
        found = match_totp(pending, code, 0) if code else None
        if found is None:
            await session.commit()  # a senha nova já vale, mesmo se a pessoa fechar a tela aqui
            if code:
                raise AccessDenied("Código incorreto. Confira o relógio do celular.")
            name = quote(label)
            uri = f"otpauth://totp/{name}:admin?secret={pending}&issuer={name}"
            return {
                "step": "enroll",
                "secret": pending,
                "qr": segno.make(uri, error="m").svg_data_uri(scale=5, border=4, light="white"),
            }
        counter = found
        await _put(session, TOTP_KEY, pending, vault)
        row = await session.get(IntegrationSetting, PENDING_KEY)
        if row is not None:
            await session.delete(row)
        await audit.record(session, actor="admin", action="mfa_painel_ativado")

    await _put(session, LAST_KEY, str(counter), None)
    await audit.record(session, actor="admin", action="login_painel")
    await session.commit()
    return {"step": "ok"}
