from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings

if not settings.async_database_url:
    raise RuntimeError("DATABASE_URL is not set (see backend/.env.example)")

engine = create_async_engine(
    settings.async_database_url,
    pool_pre_ping=True,  # Neon suspends idle compute; revalidate connections
    pool_recycle=300,
    connect_args={
        "ssl": "require",
        # Neon's pooled endpoint runs PgBouncer in transaction mode, which
        # does not support prepared statements.
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
        "timeout": 30,  # allow time for a suspended Neon compute to wake
    },
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session():
    async with SessionLocal() as session:
        yield session
