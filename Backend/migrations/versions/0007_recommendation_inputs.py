"""Append-only harvest-scoped recommendation input snapshots; no seeded values."""
from alembic import op
import sqlalchemy as sa

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('recommendation_input_snapshots',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('harvest_id', sa.Integer(), sa.ForeignKey('harvests.id'), nullable=False),
        sa.Column('entered_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('context_hash', sa.String(64), nullable=False),
        sa.Column('context', sa.JSON(), nullable=False),
        sa.Column('inputs', sa.JSON(), nullable=False),
        sa.Column('validation', sa.JSON(), nullable=False))


def downgrade():
    op.drop_table('recommendation_input_snapshots')
