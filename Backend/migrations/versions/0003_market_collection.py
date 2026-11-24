"""Durable collection attempts, leases, cooldowns and daily scheduling."""
from alembic import op
import sqlalchemy as sa

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('market_collection_runs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('provider', sa.String(32), nullable=False),
        sa.Column('status', sa.String(12), nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=False),
        sa.Column('collected_at', sa.DateTime()),
        sa.Column('finished_at', sa.DateTime()),
        sa.Column('reporting_date_min', sa.Date()),
        sa.Column('reporting_date_max', sa.Date()),
        sa.Column('import_run_id', sa.Integer(), sa.ForeignKey('market_import_runs.id')),
        sa.Column('requests', sa.Integer(), nullable=False),
        sa.Column('retries', sa.Integer(), nullable=False),
        sa.Column('pages', sa.Integer(), nullable=False),
        sa.Column('rows_fetched', sa.Integer(), nullable=False),
        sa.Column('expected_total', sa.Integer()),
        sa.Column('page_log', sa.JSON(), nullable=False),
        sa.Column('error_code', sa.String(80)),
        sa.CheckConstraint("status IN ('running','completed','skipped','failed')", name='ck_collection_status'),
        sa.CheckConstraint('requests >= 0 AND retries >= 0 AND pages >= 0 AND rows_fetched >= 0', name='ck_collection_counts'))
    op.create_index('ix_collection_provider_started', 'market_collection_runs', ['provider', 'started_at'])
    op.create_table('market_collection_state',
        sa.Column('provider', sa.String(32), primary_key=True),
        sa.Column('lease_token', sa.String(32)),
        sa.Column('lease_expires_at', sa.DateTime()),
        sa.Column('retry_not_before', sa.DateTime()),
        sa.Column('next_due_at', sa.DateTime()),
        sa.Column('last_successful_run_id', sa.Integer(), sa.ForeignKey('market_collection_runs.id')))


def downgrade():
    op.drop_table('market_collection_state')
    op.drop_index('ix_collection_provider_started', table_name='market_collection_runs')
    op.drop_table('market_collection_runs')
