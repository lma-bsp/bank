from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.config import settings

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

engine: AsyncEngine = create_async_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


def split_statements(sql: str) -> list[str]:
    """Split on semicolons outside dollar-quoted bodies and line comments."""
    out, buf, in_dollar = [], [], False
    for line in sql.splitlines():
        if line.lstrip().startswith("--") and not in_dollar:
            continue
        buf.append(line)
        if line.count("$$") % 2 == 1:
            in_dollar = not in_dollar
        if not in_dollar and line.rstrip().endswith(";"):
            out.append("\n".join(buf).strip())
            buf = []
    if "".join(buf).strip():
        out.append("\n".join(buf).strip())
    return out


async def apply_migrations(eng: AsyncEngine = engine) -> None:
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        async with eng.begin() as conn:
            # advisory lock so concurrent api workers do not replay at once
            await conn.execute(text("SELECT pg_advisory_xact_lock(727001)"))
            for stmt in split_statements(path.read_text()):
                await conn.exec_driver_sql(stmt)
