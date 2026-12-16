"""Fail-closed retrieval for the authenticated root agent of an A2A dispatch."""
import contextvars
import hashlib
import json
import os
import time
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import httpx
import jwt
from google.adk.tools import FunctionTool


@dataclass
class Dispatch:
    grant: str
    claims: dict
    root_agent_id: str
    sources: list = field(default_factory=list)
    profile_revision: Optional[int] = None
    invalid: bool = False
    search_called: bool = False

    @property
    def knowledge_enabled(self) -> bool:
        # Old/rolling-upgrade grants and non-boolean values must not expose RAG.
        return self.claims.get('knowledge_enabled') is True


_current: contextvars.ContextVar[Optional[Dispatch]] = contextvars.ContextVar('knowledge_dispatch', default=None)


def _retrieval_enabled() -> bool:
    return os.getenv('KNOWLEDGE_PROCESSOR_RETRIEVAL_ENABLED') == 'true'


def dispatch_required(agent_id: str) -> bool:
    if not _retrieval_enabled():
        return False
    configured = os.getenv('KNOWLEDGE_PROCESSOR_REQUIRED_ROOT_IDS')
    if configured is None:
        return True
    identifiers = configured.split(',')
    if not 1 <= len(identifiers) <= 100:
        raise ValueError('invalid knowledge pilot configuration')
    normalized = []
    for identifier in identifiers:
        value = identifier.strip()
        if str(uuid.UUID(value)) != value or value in normalized:
            raise ValueError('invalid knowledge pilot configuration')
        normalized.append(value)
    return agent_id in normalized


@contextmanager
def authenticated_dispatch(grant: str, request_body: bytes, agent_id: str):
    """Accept only a signed, body-bound grant for the agent in the route."""
    dispatch = None
    if _retrieval_enabled() and grant:
        try:
            key = os.environ['KNOWLEDGE_RUNTIME_GRANT_PUBLIC_KEY']
            claims = jwt.decode(grant, key, algorithms=['RS256'], issuer=os.environ['KNOWLEDGE_RUNTIME_GRANT_ISSUER'],
                                audience=os.environ['KNOWLEDGE_RUNTIME_GRANT_AUDIENCE'],
                                options={'require': ['iss', 'aud', 'iat', 'exp', 'jti', 'bot_id', 'inbox_id', 'contact_id', 'account_scope', 'conversation_id',
                                                     'root_agent_id', 'event_id', 'request_sha256']})
            for identity_field in ('jti', 'bot_id', 'inbox_id', 'contact_id', 'event_id', 'conversation_id', 'root_agent_id'):
                value = claims[identity_field]
                if not isinstance(value, str) or str(uuid.UUID(value)) != value:
                    raise ValueError('invalid grant identity')
            if (claims['root_agent_id'] == agent_id and claims['request_sha256'] == hashlib.sha256(request_body).hexdigest()
                    and isinstance(claims['account_scope'], str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', claims['account_scope'])
                    and isinstance(claims['iat'], int) and isinstance(claims['exp'], int)
                    and 1 <= claims['exp'] - claims['iat'] <= 60):
                dispatch = Dispatch(grant, claims, agent_id)
        except (KeyError, jwt.PyJWTError, ValueError, TypeError):
            pass
    reset = _current.set(dispatch)
    try:
        yield dispatch
    finally:
        _current.reset(reset)


def current_dispatch() -> Optional[Dispatch]:
    return _current.get()


def knowledge_tool_enabled(agent_id: str) -> bool:
    dispatch = _current.get()
    return bool(_retrieval_enabled() and dispatch and dispatch.root_agent_id == agent_id and dispatch.knowledge_enabled)


def response_proof(dispatch: Dispatch, content: str, config_sha256: str) -> str:
    """Sign delivery evidence; conservative answers cannot re-enter history."""
    if not _retrieval_enabled() or dispatch.invalid or len(dispatch.sources) > 100 or not re.fullmatch(r'[0-9a-f]{64}', config_sha256):
        raise ValueError('incomplete provenance')
    now = int(time.time())
    if now >= dispatch.claims['exp']:
        raise ValueError('expired dispatch')
    fields = ('account_scope', 'conversation_id', 'inbox_id', 'contact_id', 'bot_id', 'root_agent_id', 'event_id', 'request_sha256')
    proof = {key: dispatch.claims[key] for key in fields}
    proof.update(iss=os.environ['KNOWLEDGE_EXECUTOR_ISSUER'], aud='knowledge-response', iat=now,
                 exp=min(now + 30, dispatch.claims['exp']), jti=str(uuid.uuid4()), agent_id=dispatch.root_agent_id,
                 config_sha256=config_sha256, body_sha256=hashlib.sha256(content.encode()).hexdigest(),
                 profile_revision=dispatch.profile_revision or 0, sources=dispatch.sources,
                 tool_categories=['search_crm_knowledge'] if dispatch.search_called else [], reusable=False)
    return jwt.encode(proof, os.environ['KNOWLEDGE_EXECUTOR_PRIVATE_KEY'], algorithm='RS256')


async def revalidate_replay(dispatch: Dispatch, response: dict) -> bool:
    """Ask CRM to revalidate a completed response before returning it again.

    Missing configuration, malformed cached evidence, or any CRM error denies
    replay. The CRM endpoint validates the cached response proof against current
    access and source state without creating a message or provenance record.
    """
    try:
        if (not _retrieval_enabled() or dispatch.invalid
                or os.getenv('KNOWLEDGE_RUNTIME_REPLAY_ENABLED') != 'true'):
            return False
        artifacts = response['artifacts']
        proofs = [
            part['data']['knowledge_provenance']
            for artifact in artifacts
            for part in artifact.get('parts', [])
            if part.get('type') == 'data'
            and isinstance(part.get('data'), dict)
            and 'knowledge_provenance' in part['data']
        ]
        if len(proofs) != 1 or not isinstance(proofs[0], str):
            return False
        contents = [
            part['text']
            for artifact in artifacts
            for part in artifact.get('parts', [])
            if part.get('type') == 'text' and isinstance(part.get('text'), str)
        ]
        if len(contents) != 1:
            return False
        url = os.environ['KNOWLEDGE_RUNTIME_REPLAY_CHECK_URL']
        parsed = urlparse(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path != '/internal/knowledge_runtime/replay-check'):
            return False
        token = os.environ['KNOWLEDGE_RUNTIME_REPLAY_TOKEN']
        if len(token) < 32:
            return False
        body = json.dumps({'content': contents[0]}, separators=(',', ':')).encode()
        headers = {
            'Content-Type': 'application/json', 'X-Knowledge-Replay-Token': token,
            'X-Knowledge-Grant': dispatch.grant, 'X-Knowledge-Executor': proofs[0],
        }
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            result = await client.post(url, content=body, headers=headers)
        return result.status_code == 200 and result.json() == {'valid': True}
    except (KeyError, ValueError, TypeError, jwt.PyJWTError, httpx.HTTPError):
        return False


def create_crm_knowledge_tool(agent_id: str) -> FunctionTool:
    async def search_crm_knowledge(query: str) -> dict:
        """Search published CRM knowledge that is explicitly available to this agent."""
        dispatch = _current.get()
        if not dispatch or dispatch.root_agent_id != agent_id or not isinstance(query, str) or not 0 < len(query.strip()) <= 500:
            return {'status': 'unavailable'}
        # A process-level disable must stop searches even in a dispatch that
        # authenticated before the setting changed.
        if not _retrieval_enabled():
            dispatch.invalid = True
            return {'status': 'unavailable'}
        if not dispatch.knowledge_enabled:
            return {'status': 'unavailable'}
        dispatch.search_called = True
        try:
            url = os.environ['KNOWLEDGE_RUNTIME_RETRIEVAL_URL']
            parsed = urlparse(url)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path != '/internal/knowledge_runtime/retrieve':
                return {'status': 'unavailable'}
            token = os.environ['KNOWLEDGE_RUNTIME_RETRIEVAL_TOKEN']
            if len(token) < 32:
                return {'status': 'unavailable'}
            body = json.dumps({'query': query.strip(), 'limit': 5}, separators=(',', ':')).encode()
            now = int(time.time())
            expires = min(now + 20, dispatch.claims['exp'])
            if expires <= now:
                return {'status': 'unavailable'}
            proof = {key: dispatch.claims[key] for key in ('account_scope', 'conversation_id', 'root_agent_id', 'event_id')}
            proof.update(iss=os.environ['KNOWLEDGE_EXECUTOR_ISSUER'], aud='knowledge-retrieval', iat=now, exp=expires,
                         agent_id=agent_id, body_sha256=hashlib.sha256(body).hexdigest())
            signed = jwt.encode(proof, os.environ['KNOWLEDGE_EXECUTOR_PRIVATE_KEY'], algorithm='RS256')
            headers = {'Content-Type': 'application/json', 'X-Knowledge-Retrieval-Token': token,
                       'X-Knowledge-Grant': dispatch.grant, 'X-Knowledge-Executor': signed}
            async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                response = await client.post(url, content=body, headers=headers)
            response.raise_for_status()
            payload = response.json()
            results = payload['results']
            revision = payload['profile_revision']
            if not isinstance(results, list) or type(revision) is not int or revision < 0:
                raise ValueError('invalid retrieval response')
            if dispatch.profile_revision is not None and dispatch.profile_revision != revision:
                raise ValueError('access changed during execution')
            dispatch.profile_revision = revision
            for entry in results:
                source = {'id': entry['id'], 'base_version': entry['base_version'],
                          'body_sha256': entry['body_sha256'], 'updated_at': entry['source_updated_at']}
                if source not in dispatch.sources:
                    dispatch.sources.append(source)
            if len(dispatch.sources) > 100:
                raise ValueError('too many sources')
            return {'status': 'success', 'results': results}
        except (KeyError, ValueError, TypeError, jwt.PyJWTError, httpx.HTTPError):
            dispatch.invalid = True
            return {'status': 'unavailable'}

    return FunctionTool(func=search_crm_knowledge)
