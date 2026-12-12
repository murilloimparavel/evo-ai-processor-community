"""Durable, atomic one-use claim before execution, including reissued grants."""
from sqlalchemy import JSON, bindparam, text
from sqlalchemy.orm import Session

RESPONSE_RETENTION_HOURS = 24
RESPONSE_CLEANUP_BATCH_SIZE = 500


def minimal_replay_response(response: dict) -> dict:
    """Keep only A2A delivery fields, answer text, and its authorization proof."""
    artifacts = []
    answer_saved = False
    for artifact in response.get('artifacts', []):
        artifact_id = artifact.get('artifactId')
        for part in artifact.get('parts', []):
            if not answer_saved and part.get('type') == 'text' and isinstance(part.get('text'), str):
                retained_artifact = {'parts': [{'type': 'text', 'text': part['text']}]}
                if artifact_id is not None:
                    retained_artifact['artifactId'] = artifact_id
                artifacts.append(retained_artifact)
                answer_saved = True
            elif part.get('type') == 'data':
                data = part.get('data')
                if isinstance(data, dict) and (
                    'knowledge_provenance' in data or 'terminal_handoff' in data
                ):
                    retained = {
                        key: data[key]
                        for key in ('knowledge_provenance', 'terminal_handoff')
                        if key in data
                    }
                    retained_artifact = {'parts': [{'type': 'data', 'data': retained}]}
                    if artifact_id is not None:
                        retained_artifact['artifactId'] = artifact_id
                    artifacts.append(retained_artifact)

    return {
        key: response[key]
        for key in ('id', 'contextId', 'status', 'kind')
        if key in response
    } | {'artifacts': artifacts}


def consume_dispatch(db: Session, claims: dict) -> bool:
    # Keep the event identity indefinitely so reissued grants cannot execute
    # it again. Completed responses are stored separately for a limited period.
    # A database failure must prevent agent execution.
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


def cleanup_expired_responses(db: Session, batch_size: int = RESPONSE_CLEANUP_BATCH_SIZE) -> int:
    """Clear a bounded batch of expired payloads, retaining anti-replay claims."""
    if batch_size < 1:
        raise ValueError('batch_size must be positive')
    result = db.execute(text('''
        WITH expired AS (
            SELECT ctid FROM evo_ai_knowledge_dispatch_claims
            WHERE response IS NOT NULL AND response_expires_at <= now()
            LIMIT :batch_size
            FOR UPDATE SKIP LOCKED
        )
        UPDATE evo_ai_knowledge_dispatch_claims AS claims
        SET response = NULL
        FROM expired
        WHERE claims.ctid = expired.ctid
    '''), {'batch_size': batch_size})
    db.commit()
    return result.rowcount


def completed_response(db: Session, claims: dict):
    """Load a response only for the same immutable event and request body."""
    statement = text('''
        SELECT response FROM evo_ai_knowledge_dispatch_claims
        WHERE account_scope = :account_scope AND bot_id = :bot_id AND event_id = :event_id
          AND request_sha256 = :request_sha256 AND response IS NOT NULL
          AND response_expires_at > now()
        LIMIT 1
    ''')
    response = db.execute(statement, {
        'account_scope': claims['account_scope'], 'bot_id': claims['bot_id'],
        'event_id': claims['event_id'], 'request_sha256': claims['request_sha256'],
    }).scalar_one_or_none()
    # Clear an expired payload without deleting the permanent anti-replay claim.
    db.execute(text('''
        UPDATE evo_ai_knowledge_dispatch_claims
        SET response = NULL
        WHERE account_scope = :account_scope AND bot_id = :bot_id
          AND event_id = :event_id AND request_sha256 = :request_sha256
          AND response IS NOT NULL AND response_expires_at <= now()
    '''), {
        'account_scope': claims['account_scope'], 'bot_id': claims['bot_id'],
        'event_id': claims['event_id'], 'request_sha256': claims['request_sha256'],
    })
    db.commit()
    return response


def complete_dispatch(db: Session, claims: dict, response: dict) -> None:
    """Bind the successful A2A result to the one-use dispatch claim."""
    statement = text('''
        UPDATE evo_ai_knowledge_dispatch_claims
        SET response = :response, completed_at = now(),
            response_expires_at = now() + interval '24 hours'
        WHERE grant_id = :grant_id AND request_sha256 = :request_sha256 AND response IS NULL
    ''').bindparams(bindparam('response', type_=JSON))
    updated = db.execute(statement, {
        'grant_id': claims['jti'], 'request_sha256': claims['request_sha256'],
        'response': minimal_replay_response(response),
    }).rowcount
    if updated != 1:
        db.rollback()
        raise RuntimeError('Knowledge dispatch claim was lost before completion')
    db.commit()
