"""Maintain winning observations and directory availability; backfill history."""
from alembic import op
import sqlalchemy as sa

from app.market_read_model_v1 import backfill_current_sql, BACKFILL_AVAILABILITY_SQL

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == 'postgresql':
        op.execute('SELECT pg_advisory_xact_lock(739118422)')
    elif not op.get_context().as_sql and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
    op.create_table('market_current_observations',
        sa.Column('observation_id', sa.String(64), sa.ForeignKey('price_observations.id'), primary_key=True),
        sa.Column('record_key', sa.String(64), nullable=False),
        sa.Column('run_id', sa.Integer(), sa.ForeignKey('market_import_runs.id'), nullable=False),
        sa.Column('source_id', sa.String(32), nullable=False),
        sa.Column('market_id', sa.String(80), sa.ForeignKey('markets.id'), nullable=False),
        sa.Column('commodity_id', sa.String(80), sa.ForeignKey('commodities.id'), nullable=False),
        sa.Column('variety_id', sa.String(80), sa.ForeignKey('varieties.id'), nullable=False),
        sa.Column('price_date', sa.Date()), sa.Column('state_key', sa.Text()), sa.Column('district_key', sa.Text()))
    op.create_table('market_availability',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('source_id', sa.String(32), nullable=False),
        sa.Column('market_id', sa.String(80), sa.ForeignKey('markets.id'), nullable=False),
        sa.Column('commodity_id', sa.String(80), sa.ForeignKey('commodities.id'), nullable=False),
        sa.Column('variety_id', sa.String(80), sa.ForeignKey('varieties.id'), nullable=False),
        sa.Column('state_key', sa.Text()), sa.Column('district_key', sa.Text()),
        sa.Column('first_date', sa.Date()), sa.Column('last_date', sa.Date()),
        sa.Column('observation_count', sa.Integer(), nullable=False))
    op.create_table('market_read_model_state',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('generation', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('rebuilt_at', sa.DateTime(), nullable=False),
        sa.Column('last_refresh_run_id', sa.Integer(), sa.ForeignKey('market_import_runs.id')),
        sa.CheckConstraint('id = 1', name='ck_market_read_model_singleton'))
    op.execute(sa.text(backfill_current_sql(connection.dialect.name)))
    op.execute(sa.text(BACKFILL_AVAILABILITY_SQL))
    op.execute("INSERT INTO market_read_model_state (id,generation,updated_at,rebuilt_at) VALUES (1,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)")
    for name, table, columns in [
        ('ix_current_record_key', 'market_current_observations', ['record_key']),
        ('ix_current_market_crop_variety', 'market_current_observations', ['market_id','commodity_id','variety_id']),
        ('ix_availability_state_source_crop', 'market_availability', ['state_key','source_id','commodity_id','market_id']),
        ('ix_availability_market_crop_variety', 'market_availability', ['market_id','commodity_id','variety_id']),
        ('ix_availability_crop_market', 'market_availability', ['commodity_id','market_id']),
        ('ix_availability_state_district', 'market_availability', ['state_key','district_key','source_id','market_id']),
    ]:
        op.create_index(name, table, columns)


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('SELECT pg_advisory_xact_lock(739118422)')
    op.drop_table('market_read_model_state')
    op.drop_table('market_availability')
    op.drop_table('market_current_observations')
