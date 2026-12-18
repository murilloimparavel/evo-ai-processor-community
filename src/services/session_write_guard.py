"""Cooperative PostgreSQL ownership for an entire ADK session turn.

Every participating writer takes the same nonblocking advisory lock. The
connection uses autocommit so a model call does not keep a SQL transaction open.
ADK's own revision checks remain enabled as a second line of protection.
"""
import asyncio
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import create_async_engine

from src.services.service_providers import async_db_url

session_guard_engine = create_async_engine(
    async_db_url, pool_pre_ping=True, isolation_level="AUTOCOMMIT",
    pool_size=5, max_overflow=10, pool_timeout=5,
)


class SessionBusy(Exception):
    """Another writer owns this session; retry later without starting a turn."""


@asynccontextmanager
async def _guard_connection(engine):
    try:
        connection = await engine.connect()
    except PoolTimeout as exc:
        raise SessionBusy("Session coordination capacity is exhausted") from exc
    try:
        yield connection
    finally:
        await connection.close()


@asynccontextmanager
async def session_write_guard(session_id: str, engine=None):
    engine = engine or session_guard_engine
    async with _guard_connection(engine) as connection:
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        locked = False
        try:
            try:
                locked = bool(await connection.scalar(
                    text("SELECT pg_try_advisory_lock(hashtext(:session_id))"),
                    {"session_id": session_id},
                ))
            except BaseException:
                # The server may have acquired the lock before cancellation.
                await connection.invalidate()
                raise
            if not locked:
                raise SessionBusy("Session is being processed")
            yield
        finally:
            if locked:
                # A cancelled request must never return a locked connection to
                # the pool. Invalidate it if unlocking cannot be confirmed.
                async def unlock():
                    released = await connection.scalar(
                        text("SELECT pg_advisory_unlock(hashtext(:session_id))"),
                        {"session_id": session_id},
                    )
                    if not released:
                        raise RuntimeError("Session lock was lost")
                task = asyncio.create_task(unlock())
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    try:
                        await task
                    except BaseException:
                        await connection.invalidate()
                    raise
                except BaseException:
                    await connection.invalidate()
                    raise
