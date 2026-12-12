"""Login do painel: senha forte, validade de 1 ano e segundo fator."""

import asyncio
import base64
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from print3d_api.models import IntegrationSetting
from print3d_api.services import access, integrations
from print3d_core.security import TokenVault

FIRST = "senha-inicial"
STRONG = "Painel#Seguro2026"


class FakeSession:
    """Só o que o serviço usa: get/add/delete/flush/commit em memória."""

    def __init__(self) -> None:
        self.rows: dict[str, IntegrationSetting] = {}

    async def get(self, _model: Any, key: str) -> IntegrationSetting | None:
        return self.rows.get(key)

    def add(self, row: Any) -> None:
        if isinstance(row, IntegrationSetting):
            self.rows[row.key] = row

    async def delete(self, row: IntegrationSetting) -> None:
        self.rows.pop(row.key)

    async def flush(self) -> None: ...
    async def commit(self) -> None: ...


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> FakeSession:
    vault = TokenVault(TokenVault.generate_key())
    monkeypatch.setattr(integrations, "vault", lambda: vault)
    monkeypatch.setenv("ADMIN_PASSWORD", FIRST)
    return FakeSession()


def login(db: FakeSession, **kw: Any) -> dict[str, Any]:
    return asyncio.run(access.login(db, **kw))  # type: ignore[arg-type]


def code_for(secret: str, shift: int = 0) -> str:
    return access.totp(secret, int(time.time() // 30) + shift)


def enroll(db: FakeSession) -> str:
    out = login(db, password=FIRST, new_password=STRONG)
    assert out["step"] == "enroll"
    assert out["qr"].startswith("data:image/svg+xml")
    secret: str = out["secret"]
    assert login(db, password=STRONG, code=code_for(secret, -1)) == {"step": "ok"}
    return secret


def test_totp_confere_com_a_rfc_6238() -> None:
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert access.totp(secret, 59 // 30) == "287082"
    assert access.totp(secret, 1111111109 // 30) == "081804"


def test_primeiro_acesso_obriga_senha_nova_e_autenticador(db: FakeSession) -> None:
    assert login(db, password=FIRST) == {"step": "new_password"}
    secret = enroll(db)
    with pytest.raises(access.AccessDenied):  # a senha do .env não vale mais
        login(db, password=FIRST)
    assert login(db, password=STRONG) == {"step": "code"}
    code = code_for(secret)
    assert login(db, password=STRONG, code=code) == {"step": "ok"}
    with pytest.raises(access.AccessDenied):  # código não vale duas vezes
        login(db, password=STRONG, code=code)


def test_codigo_errado_nao_liga_o_autenticador(db: FakeSession) -> None:
    secret = login(db, password=FIRST, new_password=STRONG)["secret"]
    wrong = f"{(int(code_for(secret)) + 1) % 1_000_000:06d}"
    with pytest.raises(access.AccessDenied):
        login(db, password=STRONG, code=wrong)
    assert access.TOTP_KEY not in db.rows
    assert login(db, password=STRONG)["step"] == "enroll"


def test_senha_vence_em_um_ano_e_pede_codigo_antes(db: FakeSession) -> None:
    secret = enroll(db)
    old = datetime.now(UTC) - timedelta(days=366)
    db.rows[access.SET_AT_KEY].value = old.isoformat()
    assert login(db, password=STRONG) == {"step": "code"}
    assert login(db, password=STRONG, new_password="Outra#Senha2027") == {"step": "code"}
    code = code_for(secret)
    assert login(db, password=STRONG, code=code) == {"step": "new_password"}
    with pytest.raises(access.WeakPassword):
        login(db, password=STRONG, code=code, new_password=STRONG)
    assert login(db, password=STRONG, code=code, new_password="Outra#Senha2027")["step"] == "ok"


@pytest.mark.parametrize("weak", ["Curta#1", "semmaiuscula#1", "SemNumero####", "SemSimbolo1234"])
def test_recusa_senha_fraca(db: FakeSession, weak: str) -> None:
    with pytest.raises(access.WeakPassword):
        login(db, password=FIRST, new_password=weak)


def test_nada_fica_em_texto_puro_no_banco(db: FakeSession) -> None:
    secret = enroll(db)
    stored = " ".join(r.value for r in db.rows.values())
    assert STRONG not in stored
    assert secret not in stored


def test_zerar_com_mfa_volta_ao_primeiro_acesso(db: FakeSession) -> None:
    enroll(db)
    asyncio.run(access.reset(db, mfa=True))  # type: ignore[arg-type]
    assert login(db, password=FIRST) == {"step": "new_password"}


def test_robo_nao_faz_login(client: Any) -> None:
    r = client.post(
        "/v1/admin/access/login", json={"password": "x"}, headers={"x-robot-token": "rb_x"}
    )
    assert r.status_code in (401, 503)
