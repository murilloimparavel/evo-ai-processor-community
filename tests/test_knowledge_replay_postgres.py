"""PostgreSQL integration coverage for protected knowledge replay claims."""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from src.services.knowledge_runtime import dispatch_claims


@pytest.fixture
def replay_db():
    url = os.getenv('KNOWLEDGE_TEST_DATABASE_URL')
    if not url:
        pytest.skip('requires dedicated PostgreSQL test database with dispatch response migrations')
    engine = create_engine(url, pool_size=10, max_overflow=0)
    try:
        yield engine
    finally:
        engine.dispose()


def new_claims(**overrides):
    claims = {
        'jti': str(uuid4()),
        'account_scope': 'test-' + uuid4().hex,
        'bot_id': str(uuid4()),
        'event_id': str(uuid4()),
        'request_sha256': 'a' * 64,
    }
    return claims | overrides


def response(answer='cached answer'):
    return {
        'id': 'task-' + uuid4().hex,
        'contextId': 'context',
        'status': {'state': 'completed'},
        'kind': 'task',
        'history': [{'role': 'user', 'content': 'private'}],
        'artifacts': [{'parts': [
            {'type': 'text', 'text': answer},
            {'type': 'data', 'data': {'knowledge_provenance': 'proof', 'terminal_handoff': True, 'private': 'drop'}},
        ]}],
    }


def test_first_completion_is_persisted_as_minimal_response(replay_db):
    claims = new_claims()
    with Session(replay_db) as db:
        assert dispatch_claims.consume_dispatch(db, claims) is True
        dispatch_claims.complete_dispatch(db, claims, response())
        saved = dispatch_claims.completed_response(db, claims)

    assert saved['artifacts'] == [
        {'parts': [{'type': 'text', 'text': 'cached answer'}]},
        {'parts': [{'type': 'data', 'data': {'knowledge_provenance': 'proof', 'terminal_handoff': True}}]},
    ]
    assert 'history' not in saved


def test_only_one_concurrent_completion_wins(replay_db):
    claims = new_claims()
    with Session(replay_db) as db:
        assert dispatch_claims.consume_dispatch(db, claims) is True

    def complete(answer):
        with Session(replay_db) as db:
            try:
                dispatch_claims.complete_dispatch(db, claims, response(answer))
                return 'completed'
            except RuntimeError:
                return 'lost'

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(complete, [f'answer-{i}' for i in range(8)]))
    assert results.count('completed') == 1
    assert results.count('lost') == 7


def test_replay_requires_matching_account_event_and_request_hash(replay_db):
    claims = new_claims()
    with Session(replay_db) as db:
        assert dispatch_claims.consume_dispatch(db, claims) is True
        dispatch_claims.complete_dispatch(db, claims, response())

    mismatches = [
        claims | {'account_scope': 'other-account'},
        claims | {'event_id': str(uuid4())},
        claims | {'request_sha256': 'b' * 64},
    ]
    for mismatch in mismatches:
        with Session(replay_db) as db:
            assert dispatch_claims.completed_response(db, mismatch) is None
    with Session(replay_db) as db:
        assert dispatch_claims.completed_response(db, claims) is not None


def test_expired_payload_is_cleared_but_claim_remains_permanent(replay_db):
    claims = new_claims()
    with Session(replay_db) as db:
        assert dispatch_claims.consume_dispatch(db, claims) is True
        dispatch_claims.complete_dispatch(db, claims, response())
        db.execute(text('''
            UPDATE evo_ai_knowledge_dispatch_claims
            SET response_expires_at = now() - interval '1 second'
            WHERE grant_id = :grant_id
        '''), {'grant_id': claims['jti']})
        db.commit()

    with Session(replay_db) as db:
        assert dispatch_claims.completed_response(db, claims) is None
    with Session(replay_db) as db:
        row = db.execute(text('''
            SELECT response, response_expires_at
            FROM evo_ai_knowledge_dispatch_claims WHERE grant_id = :grant_id
        '''), {'grant_id': claims['jti']}).one()
        assert row.response is None
        assert row.response_expires_at is not None
        assert dispatch_claims.consume_dispatch(db, claims | {'jti': str(uuid4())}) is False
