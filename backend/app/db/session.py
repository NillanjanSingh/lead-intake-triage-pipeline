from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings

if not settings.async_database_url:
    raise RuntimeError("DATABASE_URL is not set (see backend/.env.example)")

engine = create_async_engine(
    settings.async_database_url,
    pool_pre_ping=True,  # hosted free tiers drop idle connections; revalidate before use
    pool_recycle=300,
    connect_args={
        "ssl": "require",
        # Managed poolers (PgBouncer in transaction mode) do not support prepared
        # statements; disabling the cache is harmless on a direct connection.
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
        "timeout": 30,  # allow time for a sleeping database to wake
    },
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session():
    async with SessionLocal() as session:
        yield session
