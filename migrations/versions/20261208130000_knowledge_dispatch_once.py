"""Record knowledge dispatches once per source event and grant."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '20261208130000'
down_revision = '20260929090000'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'evo_ai_knowledge_dispatch_claims',
        sa.Column('grant_id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('account_scope', sa.String(128), nullable=False),
        sa.Column('bot_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('event_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('request_sha256', sa.String(64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.UniqueConstraint('account_scope', 'bot_id', 'event_id', name='uq_knowledge_dispatch_event'),
    )


def downgrade():
    raise RuntimeError('Dispatch claims prevent replay and cannot safely be discarded')
