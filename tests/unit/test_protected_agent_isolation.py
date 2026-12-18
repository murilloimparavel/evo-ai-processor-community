import asyncio
import hashlib
import uuid

import pytest
from google.adk.agents import LlmAgent
from google.adk.tools import FunctionTool
from src.services.adk.runners.standard_runner import _isolate_protected_agent
from src.services.knowledge_runtime import retrieval


def search_crm_knowledge(query: str):
    return query


def unrelated_tool(query: str):
    return query


def test_protected_agent_keeps_only_knowledge_tool_and_removes_callbacks():
    agent = LlmAgent(name='test_agent', model='test-model', instruction='instruction',
                     tools=[FunctionTool(search_crm_knowledge), FunctionTool(unrelated_tool)],
                     before_agent_callback=lambda context: None)
    digest = _isolate_protected_agent(agent)
    assert len(digest) == 64
    assert [tool.name for tool in agent.tools] == ['search_crm_knowledge']
    assert agent.before_agent_callback is None


def test_protected_agent_rejects_subagents_and_missing_tool():
    child = LlmAgent(name='child', model='test-model', instruction='x')
    parent = LlmAgent(name='parent', model='test-model', instruction='x', sub_agents=[child],
                      tools=[FunctionTool(search_crm_knowledge)])
    with pytest.raises(ValueError):
        _isolate_protected_agent(parent)
    with pytest.raises(ValueError):
        _isolate_protected_agent(LlmAgent(name='empty', model='test-model', instruction='x'))


def test_protected_agent_without_enabled_claim_keeps_isolation_without_tools():
    agent = LlmAgent(name='test_agent', model='test-model', instruction='instruction',
                     tools=[FunctionTool(search_crm_knowledge), FunctionTool(unrelated_tool)],
                     before_agent_callback=lambda context: None)

    digest = _isolate_protected_agent(agent, knowledge_enabled=False)

    assert len(digest) == 64
    assert agent.tools == []
    assert agent.before_agent_callback is None


def test_tool_visibility_requires_enabled_claim_and_matching_dispatch(monkeypatch):
    agent_id = 'root-agent'
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'true')
    assert retrieval.knowledge_tool_enabled(agent_id) is False

    dispatch = retrieval.Dispatch(grant='grant', claims={'knowledge_enabled': 'true'}, root_agent_id=agent_id)
    token = retrieval._current.set(dispatch)
    try:
        assert retrieval.knowledge_tool_enabled(agent_id) is False
    finally:
        retrieval._current.reset(token)

    dispatch = retrieval.Dispatch(grant='grant', claims={'knowledge_enabled': True}, root_agent_id=agent_id)
    token = retrieval._current.set(dispatch)
    try:
        assert retrieval.knowledge_tool_enabled(agent_id) is True
        assert retrieval.knowledge_tool_enabled('different-root') is False
    finally:
        retrieval._current.reset(token)


def test_direct_tool_call_without_enabled_claim_does_not_retrieve(monkeypatch):
    agent_id = 'root-agent'
    dispatch = retrieval.Dispatch(grant='grant', claims={'knowledge_enabled': False}, root_agent_id=agent_id)
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'true')
    token = retrieval._current.set(dispatch)
    try:
        tool = retrieval.create_crm_knowledge_tool(agent_id)
        result = asyncio.run(tool.func(query='sensitive query'))
    finally:
        retrieval._current.reset(token)

    assert result == {'status': 'unavailable'}
    assert dispatch.search_called is False
    assert dispatch.invalid is False


def test_legacy_grant_without_claim_keeps_protected_context_but_exposes_no_tool(monkeypatch):
    root_id = str(uuid.uuid4())
    body = b'{}'
    now = 2**30
    claims = {
        'iss': 'crm', 'aud': 'processor', 'iat': now, 'exp': now + 60,
        'jti': str(uuid.uuid4()), 'bot_id': str(uuid.uuid4()), 'inbox_id': str(uuid.uuid4()),
        'contact_id': str(uuid.uuid4()), 'account_scope': 'account',
        'conversation_id': str(uuid.uuid4()), 'root_agent_id': root_id,
        'event_id': str(uuid.uuid4()), 'request_sha256': hashlib.sha256(body).hexdigest(),
    }
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'true')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_GRANT_PUBLIC_KEY', 'public-key')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_GRANT_ISSUER', 'crm')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_GRANT_AUDIENCE', 'processor')
    monkeypatch.setattr(retrieval.jwt, 'decode', lambda *_args, **_kwargs: claims)

    with retrieval.authenticated_dispatch('signed-grant', body, root_id) as dispatch:
        assert dispatch is not None
        assert dispatch.knowledge_enabled is False
        assert retrieval.current_dispatch() is dispatch
        assert retrieval.knowledge_tool_enabled(root_id) is False


def test_disabling_retrieval_stops_an_already_authenticated_dispatch(monkeypatch):
    agent_id = 'root-agent'
    dispatch = retrieval.Dispatch(grant='grant', claims={'exp': 2**31}, root_agent_id=agent_id)
    token = retrieval._current.set(dispatch)
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'false')
    try:
        tool = retrieval.create_crm_knowledge_tool(agent_id)
        result = asyncio.run(tool.func(query='sensitive query'))
    finally:
        retrieval._current.reset(token)

    assert result == {'status': 'unavailable'}
    assert dispatch.invalid is True
    assert dispatch.search_called is False


def test_required_root_ids_control_which_agents_require_a_grant(monkeypatch):
    root_id = str(uuid.uuid4())
    other_id = str(uuid.uuid4())
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'true')
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_REQUIRED_ROOT_IDS', root_id)

    assert retrieval.dispatch_required(root_id) is True
    assert retrieval.dispatch_required(other_id) is False

    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'false')
    assert retrieval.dispatch_required(root_id) is False


def test_enabled_dispatch_can_retrieve_and_record_provenance(monkeypatch):
    agent_id = 'root-agent'
    dispatch = retrieval.Dispatch(
        grant='grant',
        claims={
            'exp': 2**31,
            'knowledge_enabled': True,
            'account_scope': 'account',
            'conversation_id': str(uuid.uuid4()),
            'root_agent_id': agent_id,
            'event_id': str(uuid.uuid4()),
        },
        root_agent_id=agent_id,
    )
    result_entry = {
        'id': 'source-1',
        'base_version': 3,
        'body_sha256': 'a' * 64,
        'source_updated_at': '2026-12-10T00:00:00Z',
    }
    sent = {}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {'results': [result_entry], 'profile_revision': 4}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def post(self, url, content, headers):
            sent.update(url=url, content=content, headers=headers)
            return Response()

    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'true')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_RETRIEVAL_URL', 'https://example.test/internal/knowledge_runtime/retrieve')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_RETRIEVAL_TOKEN', 't' * 32)
    monkeypatch.setenv('KNOWLEDGE_EXECUTOR_ISSUER', 'processor')
    monkeypatch.setenv('KNOWLEDGE_EXECUTOR_PRIVATE_KEY', 'test-key')
    monkeypatch.setattr(retrieval.jwt, 'encode', lambda *_args, **_kwargs: 'signed-proof')
    monkeypatch.setattr(retrieval.httpx, 'AsyncClient', lambda **_kwargs: Client())
    token = retrieval._current.set(dispatch)
    try:
        tool = retrieval.create_crm_knowledge_tool(agent_id)
        result = asyncio.run(tool.func(query='approved query'))
    finally:
        retrieval._current.reset(token)

    assert result == {'status': 'success', 'results': [result_entry]}
    assert sent['url'] == 'https://example.test/internal/knowledge_runtime/retrieve'
    assert sent['headers']['X-Knowledge-Grant'] == 'grant'
    assert dispatch.search_called is True
    assert dispatch.profile_revision == 4
    assert dispatch.sources == [{
        'id': 'source-1',
        'base_version': 3,
        'body_sha256': 'a' * 64,
        'updated_at': '2026-12-10T00:00:00Z',
    }]
