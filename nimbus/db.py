from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from nimbus.config import database_url

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


async def open_pool(min_size: int = 1, max_size: int = 10) -> AsyncConnectionPool:
    pool = AsyncConnectionPool(database_url(), min_size=min_size, max_size=max_size, open=False,
                               kwargs={"row_factory": dict_row, "autocommit": True})
    await pool.open(wait=True, timeout=30)
    return pool


async def init_schema(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn:
        # advisory lock: агент и домен стартуют одновременно
        await conn.execute("SELECT pg_advisory_lock(42)")
        try:
            await conn.execute(SCHEMA)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(42)")


def vec(v: list[float]) -> str:
    """Вектор в текстовом виде pgvector; в SQL приводится через ::vector."""
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
