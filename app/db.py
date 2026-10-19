from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.config import settings

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
APP_ROLE = "bank_app"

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


async def apply_migrations(eng: AsyncEngine | None = None) -> None:
    """Replay every migration as the owner (BANK_DATABASE_URL_ADMIN when set), then make sure the
    runtime role exists and has exactly the table privileges the app needs."""
    owner = eng or (
        create_async_engine(settings.database_url_admin) if settings.database_url_admin else engine
    )
    try:
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            async with owner.begin() as conn:
                # advisory lock so concurrent api workers do not replay at once
                await conn.execute(text("SELECT pg_advisory_xact_lock(727001)"))
                for stmt in split_statements(path.read_text()):
                    await conn.exec_driver_sql(stmt)
        if settings.database_url_admin:
            await ensure_app_role(owner)
    finally:
        if owner is not engine and eng is None:
            await owner.dispose()


async def ensure_app_role(owner: AsyncEngine) -> None:
    """The app runs as `bank_app`: it can read and write rows but owns nothing, so it cannot drop
    a table, disable the ledger's append-only triggers or truncate postings, even if a bug lets
    someone run SQL through it. Idempotent; re-run after every migration for new tables."""
    if not settings.app_db_password:
        raise RuntimeError("BANK_APP_DB_PASSWORD is required when BANK_DATABASE_URL_ADMIN is set")
    pw = settings.app_db_password.replace("'", "''")
    async with owner.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(727003)"))
        exists = (
            await conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname=:r"), {"r": APP_ROLE})
        ).first()
        verb = "ALTER" if exists else "CREATE"
        await conn.exec_driver_sql(f"{verb} ROLE {APP_ROLE} LOGIN PASSWORD '{pw}'")
        for stmt in (
            f"GRANT CONNECT ON DATABASE {{db}} TO {APP_ROLE}",
            f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {APP_ROLE}",
            f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {APP_ROLE}",
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE "
            f"ON TABLES TO {APP_ROLE}",
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES "
            f"TO {APP_ROLE}",
        ):
            if "{db}" in stmt:
                db = (await conn.execute(text("SELECT current_database()"))).scalar_one()
                stmt = stmt.replace("{db}", f'"{db}"')
            await conn.exec_driver_sql(stmt)
