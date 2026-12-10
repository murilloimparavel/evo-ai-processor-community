"""PostgreSQL-backed replay and concurrent consumption tests."""
import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

spec = importlib.util.spec_from_file_location('dispatch_claims_test', Path(__file__).parents[2] / 'src/services/knowledge_runtime/dispatch_claims.py')
claims_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(claims_module)


def test_storage_failure_does_not_consume_or_allow_execution():
    class BrokenDatabase:
        def execute(self, *_args, **_kwargs):
            raise RuntimeError('storage unavailable')

    with pytest.raises(RuntimeError, match='storage unavailable'):
        claims_module.consume_dispatch(BrokenDatabase(), {
            'jti': str(uuid4()), 'account_scope': 'test',
            'bot_id': str(uuid4()), 'event_id': str(uuid4()), 'request_sha256': 'a' * 64,
        })


def test_concurrent_replay_and_new_grant_for_same_event():
    url = os.getenv('KNOWLEDGE_TEST_DATABASE_URL')
    if not url:
        pytest.skip('requires dedicated PostgreSQL test database with dispatch migration')
    engine = create_engine(url)
    claims = {'jti': str(uuid4()), 'account_scope': 'test-' + uuid4().hex,
              'bot_id': str(uuid4()), 'event_id': str(uuid4()), 'request_sha256': 'a' * 64}
    def attempt():
        with Session(engine) as db:
            return claims_module.consume_dispatch(db, claims)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: attempt(), range(8)))
    assert results.count(True) == 1
    with Session(engine) as db:
        assert claims_module.consume_dispatch(db, {**claims, 'jti': str(uuid4())}) is False
        assert claims_module.consume_dispatch(db, {**claims, 'jti': str(uuid4()), 'event_id': str(uuid4())}) is True
    engine.dispose()
