import asyncio
import hashlib
import importlib.util
from pathlib import Path
import sys
import time
import types
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

# Keep these contract tests independent of the large ADK dependency tree.
adk_tools = types.ModuleType('google.adk.tools')
class FunctionTool:
    def __init__(self, func):
        self.func = func
adk_tools.FunctionTool = FunctionTool
with patch.dict(sys.modules, {'google.adk.tools': adk_tools}):
    spec = importlib.util.spec_from_file_location('knowledge_runtime_test_module', Path(__file__).parents[2] / 'src/services/knowledge_runtime/retrieval.py')
    retrieval = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = retrieval
    spec.loader.exec_module(retrieval)


def test_pilot_requires_grants_and_invalid_configuration_fails_closed(monkeypatch):
    agent = '11111111-1111-4111-8111-111111111111'
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'true')
    monkeypatch.delenv('KNOWLEDGE_PROCESSOR_REQUIRED_ROOT_IDS', raising=False)
    assert retrieval.dispatch_required(agent)
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_REQUIRED_ROOT_IDS', agent)
    assert retrieval.dispatch_required(agent)
    assert not retrieval.dispatch_required('22222222-2222-4222-8222-222222222222')
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_REQUIRED_ROOT_IDS', 'not-a-uuid')
    with pytest.raises(ValueError):
        retrieval.dispatch_required(agent)


def test_signed_dispatch_is_bound_to_request_and_root_agent(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    now = int(time.time()); body = b'{"message":"hello"}'
    agent = '11111111-1111-4111-8111-111111111111'
    child_id = '22222222-2222-4222-8222-222222222222'
    claims = {'iss': 'crm', 'aud': 'processor', 'iat': now, 'exp': now + 50, 'account_scope': 'scope-a',
              'conversation_id': '33333333-3333-4333-8333-333333333333', 'event_id': '44444444-4444-4444-8444-444444444444',
              'bot_id': '55555555-5555-4555-8555-555555555555', 'jti': '66666666-6666-4666-8666-666666666666', 'root_agent_id': agent,
              'inbox_id': '77777777-7777-4777-8777-777777777777', 'contact_id': '88888888-8888-4888-8888-888888888888',
              'request_sha256': hashlib.sha256(body).hexdigest(), 'knowledge_enabled': True}
    grant = jwt.encode(claims, private, algorithm='RS256')
    monkeypatch.setenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED', 'true')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_GRANT_PUBLIC_KEY', public)
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_GRANT_ISSUER', 'crm')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_GRANT_AUDIENCE', 'processor')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_RETRIEVAL_URL', 'https://crm.example/internal/knowledge_runtime/retrieve')
    monkeypatch.setenv('KNOWLEDGE_RUNTIME_RETRIEVAL_TOKEN', 'a' * 32)
    monkeypatch.setenv('KNOWLEDGE_EXECUTOR_PRIVATE_KEY', private)
    monkeypatch.setenv('KNOWLEDGE_EXECUTOR_ISSUER', 'processor')
    received = []
    class Response:
        def raise_for_status(self): pass
        def json(self): return {'profile_revision': 3, 'results': [{'id': 'entry', 'title': 'FAQ', 'base_version': 1, 'body_sha256': 'a' * 64, 'source_updated_at': '2026-01-01T00:00:00.000000Z'}]}
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def post(self, url, content, headers):
            proof = jwt.decode(headers['X-Knowledge-Executor'], public, algorithms=['RS256'], audience='knowledge-retrieval', issuer='processor')
            assert proof['body_sha256'] == hashlib.sha256(content).hexdigest()
            assert proof['agent_id'] == agent
            received.append(headers['X-Knowledge-Grant'])
            return Response()
    monkeypatch.setattr(retrieval.httpx, 'AsyncClient', Client)
    root = retrieval.create_crm_knowledge_tool(agent).func
    child = retrieval.create_crm_knowledge_tool(child_id).func
    with retrieval.authenticated_dispatch(grant, body, agent):
        assert asyncio.run(root('piscina'))['status'] == 'success'
        assert asyncio.run(child('piscina'))['status'] == 'unavailable'
        proof = retrieval.response_proof(retrieval.current_dispatch(), 'Resposta', 'f' * 64)
        decoded = jwt.decode(proof, public, algorithms=['RS256'], audience='knowledge-response', issuer='processor')
        assert decoded['reusable'] is False
        assert decoded['profile_revision'] == 3
        assert decoded['body_sha256'] == hashlib.sha256('Resposta'.encode()).hexdigest()
        assert decoded['sources'][0]['id'] == 'entry'
        assert 'grant' not in decoded
    assert asyncio.run(root('piscina'))['status'] == 'unavailable'
    with retrieval.authenticated_dispatch(grant, b'tampered', agent):
        assert asyncio.run(root('piscina'))['status'] == 'unavailable'
    with retrieval.authenticated_dispatch(grant, body, child_id):
        assert asyncio.run(root('piscina'))['status'] == 'unavailable'
    assert received == [grant]
