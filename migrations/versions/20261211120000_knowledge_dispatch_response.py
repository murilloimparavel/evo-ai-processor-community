"""Persist completed protected dispatch responses for authorized replay only."""
from alembic import op
import sqlalchemy as sa

revision = '20261211120000'
down_revision = '20261208130000'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'evo_ai_knowledge_dispatch_claims',
        sa.Column('response', sa.JSON(), nullable=True),
    )
    op.add_column(
        'evo_ai_knowledge_dispatch_claims',
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        'evo_ai_knowledge_dispatch_claims',
        sa.Column('response_expires_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    raise RuntimeError('Completed protected dispatch responses must not be discarded')
