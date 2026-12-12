"""Zera a senha do painel (e, com --mfa, o autenticador). Chamado por ops/admin-password.sh."""

import asyncio
import sys

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from print3d_api.config import get_settings
from print3d_api.services import access


async def main(mfa: bool) -> None:
    engine = create_async_engine(get_settings().database_url)
    async with AsyncSession(engine) as session:
        await access.reset(session, mfa=mfa)
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main("--mfa" in sys.argv[1:]))
