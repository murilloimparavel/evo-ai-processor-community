import json
import importlib.util
import asyncio
import sys
import types
from pathlib import Path

import pytest
from src.services.knowledge_runtime import dispatch_claims


try:
    import google.adk.tools  # noqa: F401
except ImportError:
    google_module = sys.modules.setdefault('google', types.ModuleType('google'))
    adk_module = types.ModuleType('google.adk')
    tools_module = types.ModuleType('google.adk.tools')
    tools_module.FunctionTool = type('FunctionTool', (), {})
    google_module.adk = adk_module
    adk_module.tools = tools_module
    sys.modules['google.adk'] = adk_module
    sys.modules['google.adk.tools'] = tools_module

spec = importlib.util.spec_from_file_location(
    'knowledge_retrieval_under_test',
    Path(__file__).parents[1] / 'src/services/knowledge_runtime/retrieval.py',
)
retrieval = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = retrieval
spec.loader.exec_module(retrieval)


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self.payload = payload

    def json(self):
        return self.payload


class FakeClient:
    response = None
    call = None

    def __init__(self, **kwargs):
        assert kwargs == {'timeout': 10, 'follow_redirects': False}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def post(self, url, content, headers):
        self.__class__.call = (url, json.loads(content), headers)
        return self.__class__.response


@pytest.fixture
def replay_env(monkeypatch):
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'true')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_REPLAY_ENABLED', 'true')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_REPLAY_TOKEN', 'r' * 40)
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_REPLAY_CHECK_URL', 'https://crm.example/internal/knowledge_runtime/replay-check')
    monkeypatch.setattr(retrieval.httpx, 'AsyncClient', FakeClient)
    claims = {
        'jti': 'grant-jti', 'event_id': 'event-id', 'exp': 9999999999,
    }
    dispatch = retrieval.Dispatch('signed-current-grant', claims, 'root-agent')
    response = {
        'artifacts': [
            {'parts': [{'type': 'text', 'text': 'cached answer'}]},
            {'parts': [{'type': 'data', 'data': {'knowledge_provenance': 'original-response-proof'}}]},
        ]
    }
    return dispatch, response


def test_replay_sends_cached_content_and_original_proof(replay_env):
    dispatch, response = replay_env
    FakeClient.response = FakeResponse(200, {'valid': True})

    assert asyncio.run(retrieval.revalidate_replay(dispatch, response)) is True
    url, body, headers = FakeClient.call
    assert url == 'https://crm.example/internal/knowledge_runtime/replay-check'
    assert body == {'content': 'cached answer'}
    assert headers['X-Knowledge-Grant'] == 'signed-current-grant'
    assert headers['X-Knowledge-Executor'] == 'original-response-proof'
    assert headers['X-Knowledge-Replay-Token'] == 'r' * 40


@pytest.mark.parametrize('status,payload', [(403, {'valid': False}), (200, {'valid': False}), (204, None)])
def test_replay_denies_crm_non_authorization(replay_env, status, payload):
    dispatch, response = replay_env
    FakeClient.response = FakeResponse(status, payload)

    assert asyncio.run(retrieval.revalidate_replay(dispatch, response)) is False


def test_replay_fails_closed_without_crm_contract(replay_env, monkeypatch):
    dispatch, response = replay_env
    monkeypatch.delenv('KNOWLEDGE_RUNTIME_REPLAY_TOKEN')

    assert asyncio.run(retrieval.revalidate_replay(dispatch, response)) is False


def test_persisted_replay_response_excludes_history_and_customer_message():
    response = {
        'id': 'task', 'contextId': 'context', 'status': {'state': 'completed'},
        'kind': 'task', 'metadata': {'history': 'private'},
        'artifacts': [
            {'artifactId': 'answer-artifact', 'parts': [
                {'type': 'text', 'text': 'answer'},
                {'type': 'data', 'data': {'knowledge_provenance': 'proof', 'terminal_handoff': True, 'extra': 'drop'}},
                {'type': 'data', 'data': {'customer_message': 'private'}},
            ]},
            {'artifactId': 'history-artifact', 'name': 'conversation_history', 'parts': [{'type': 'text', 'text': 'private history'}]},
        ],
        'history': [{'role': 'user', 'content': 'private message'}],
    }

    persisted = dispatch_claims.minimal_replay_response(response)

    assert persisted == {
        'id': 'task', 'contextId': 'context', 'status': {'state': 'completed'},
        'kind': 'task', 'artifacts': [
            {'artifactId': 'answer-artifact', 'parts': [{'type': 'text', 'text': 'answer'}]},
            {'artifactId': 'answer-artifact', 'parts': [{'type': 'data', 'data': {'knowledge_provenance': 'proof', 'terminal_handoff': True}}]},
        ],
    }


class _Result:
    def __init__(self, value=None, rowcount=0):
        self.value = value
        self.rowcount = rowcount

    def scalar_one_or_none(self):
        return self.value


class _ExpirySession:
    def __init__(self):
        self.statements = []
        self.commits = 0

    def execute(self, statement, params=None):
        self.statements.append((str(statement), params))
        if 'SELECT response' in str(statement):
            return _Result()
        return _Result()

    def commit(self):
        self.commits += 1


def test_expired_replay_is_unavailable_and_cleanup_preserves_claim():
    db = _ExpirySession()
    claims = {'account_scope': 'account', 'bot_id': 'bot', 'event_id': 'event', 'request_sha256': 'hash'}

    assert dispatch_claims.completed_response(db, claims) is None
    cleanup = [sql for sql, _ in db.statements if 'SET response = NULL' in sql]
    assert len(cleanup) == 1
    assert 'response_expires_at <= now()' in cleanup[0]
    assert 'DELETE FROM evo_ai_knowledge_dispatch_claims' not in cleanup[0]
    assert db.commits == 1


def test_periodic_cleanup_is_bounded_and_preserves_anti_replay_claims():
    db = _ExpirySession()

    assert dispatch_claims.cleanup_expired_responses(db, batch_size=17) == 0

    sql, params = db.statements[0]
    assert 'WITH expired AS' in sql
    assert 'LIMIT :batch_size' in sql
    assert 'FOR UPDATE SKIP LOCKED' in sql
    assert 'SET response = NULL' in sql
    assert 'DELETE FROM evo_ai_knowledge_dispatch_claims' not in sql
    assert params == {'batch_size': 17}
    assert db.commits == 1


def test_periodic_cleanup_rejects_non_positive_batch_size():
    with pytest.raises(ValueError, match='batch_size must be positive'):
        dispatch_claims.cleanup_expired_responses(_ExpirySession(), batch_size=0)


def test_consume_dispatch_does_not_run_unbounded_cleanup():
    class _ClaimSession(_ExpirySession):
        def execute(self, statement, params=None):
            self.statements.append((str(statement), params))
            return _Result(value='grant')

    db = _ClaimSession()
    claims = {
        'jti': 'grant', 'account_scope': 'account', 'bot_id': 'bot',
        'event_id': 'event', 'request_sha256': 'hash',
    }

    assert dispatch_claims.consume_dispatch(db, claims) is True
    assert len(db.statements) == 1
    assert 'INSERT INTO evo_ai_knowledge_dispatch_claims' in db.statements[0][0]
    assert db.commits == 1


class _RacingCompletionSession:
    def __init__(self, rowcount):
        self.rowcount = rowcount
        self.sql = None
        self.commits = 0

    def execute(self, statement, params=None):
        self.sql = str(statement)
        return _Result(rowcount=self.rowcount)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def test_only_first_concurrent_completion_can_fill_claim():
    claims = {'jti': 'grant', 'request_sha256': 'hash'}
    response = {'artifacts': [{'parts': [{'type': 'text', 'text': 'answer'}]}]}
    first = _RacingCompletionSession(rowcount=1)
    second = _RacingCompletionSession(rowcount=0)

    dispatch_claims.complete_dispatch(first, claims, response)
    with pytest.raises(RuntimeError, match='claim was lost'):
        dispatch_claims.complete_dispatch(second, claims, response)

    assert first.commits == 1
    assert second.commits == 0
    assert 'response IS NULL' in first.sql
