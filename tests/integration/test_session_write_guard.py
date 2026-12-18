"""Run with TEST_POSTGRES_URL pointing to an isolated PostgreSQL database."""
import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from src.services.session_write_guard import SessionBusy, session_write_guard


@pytest.mark.asyncio
async def test_session_guard_coordinates_independent_connections():
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL is required")
    first = create_async_engine(url)
    second = create_async_engine(url)
    key = str(uuid4())
    try:
        async with session_write_guard(key, first):
            with pytest.raises(SessionBusy):
                async with session_write_guard(key, second):
                    pytest.fail("second writer entered")
            async with session_write_guard(str(uuid4()), second):
                pass
        async with session_write_guard(key, second):
            pass
    finally:
        await first.dispose()
        await second.dispose()


@pytest.mark.asyncio
async def test_session_guard_releases_on_cancellation():
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL is required")
    engine = create_async_engine(url)
    key = str(uuid4())
    entered = asyncio.Event()

    async def owner():
        async with session_write_guard(key, engine):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(owner())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with session_write_guard(key, engine):
            pass
    finally:
        task.cancel()
        await engine.dispose()


@pytest.mark.asyncio
async def test_adk_turn_excludes_crm_sync_until_completion(monkeypatch):
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL is required")

    from fastapi import HTTPException
    from google.adk.agents import BaseAgent
    from google.adk.events import Event
    from google.adk.runners import Runner
    from google.adk.sessions import DatabaseSessionService
    from google.genai import types
    from starlette.requests import Request
    from src.api import session_routes
    from src.schemas.schemas import SessionEventCreate
    from src.services import session_write_guard as guard_module
    from src.services.adk import agent_runner

    engine = create_async_engine(url)
    other_engine = create_async_engine(url)
    service = DatabaseSessionService(db_url=url)
    session_id = f"{uuid4()}_test-agent"
    entered, resume = asyncio.Event(), asyncio.Event()
    await service.create_session(app_name="test-agent", user_id="user", session_id=session_id)

    class PausingAgent(BaseAgent):
        async def _run_async_impl(self, ctx):
            yield Event(author=self.name, content=types.Content(
                role="model", parts=[types.Part(text="first")]
            ))
            entered.set()
            await resume.wait()
            yield Event(author=self.name, content=types.Content(
                role="model", parts=[types.Part(text="last")]
            ))

    class TestStandardRunner:
        def __init__(self, db):
            pass

        async def run_agent(self, **kwargs):
            runner = Runner(agent=PausingAgent(name="test_agent"), app_name="test-agent",
                            session_service=service)
            async for _ in runner.run_async(
                user_id="user", session_id=session_id,
                new_message=types.Content(role="user", parts=[types.Part(text="hello")]),
            ):
                pass
            return {"final_response": "last"}

    async def get_session(*args, **kwargs):
        return await service.get_session(app_name="test-agent", user_id="user", session_id=session_id)

    monkeypatch.setattr(guard_module, "session_guard_engine", engine)
    monkeypatch.setattr(agent_runner, "StandardRunner", TestStandardRunner)
    monkeypatch.setattr(session_routes, "event_lock_engine", other_engine)
    monkeypatch.setattr(session_routes, "session_service", service)
    monkeypatch.setattr(session_routes, "get_session_by_id", get_session)
    request = Request({"type": "http", "method": "POST", "path": "/events"})
    request.state.user_context = {"is_agent_bot": True}
    payload = SessionEventCreate(author="human", content="handoff", invocation_id=str(uuid4()))
    task = asyncio.create_task(agent_runner.run_agent(
        "test-agent", "conversation", "hello", service, None, session_id=session_id, user_id="user"
    ))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(HTTPException) as exc:
            await session_routes.create_session_event(session_id, payload, request, db=object())
        assert exc.value.status_code == 503
        resume.set()
        assert (await task)["final_response"] == "last"
        await session_routes.create_session_event(session_id, payload, request, db=object())
        await session_routes.create_session_event(session_id, payload, request, db=object())
        events = (await get_session()).events
        assert [event.author for event in events].count("human") == 1
    finally:
        resume.set()
        if not task.done():
            await task
        await engine.dispose()
        await other_engine.dispose()
