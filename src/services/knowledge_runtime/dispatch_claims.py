"""Durable, atomic one-use claim before execution, including reissued grants."""
from sqlalchemy import text
from sqlalchemy.orm import Session


def consume_dispatch(db: Session, claims: dict) -> bool:
    # Never store grant tokens, message bodies, or responses. Keep the event
    # identity indefinitely: expiry of a JWT must not allow it to be reissued
    # and executed again. A database failure must prevent agent execution.
    statement = text('''
        INSERT INTO evo_ai_knowledge_dispatch_claims (grant_id, account_scope, bot_id, event_id, request_sha256)
        VALUES (:grant_id, :account_scope, :bot_id, :event_id, :request_sha256)
        ON CONFLICT DO NOTHING RETURNING grant_id
    ''')
    accepted = db.execute(statement, {
        'grant_id': claims['jti'], 'account_scope': claims['account_scope'],
        'bot_id': claims['bot_id'], 'event_id': claims['event_id'], 'request_sha256': claims['request_sha256'],
    }).scalar_one_or_none() is not None
    db.commit()
    return accepted
