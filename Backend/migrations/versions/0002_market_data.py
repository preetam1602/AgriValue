# Market directories, observation versions and import history.
from alembic import op
import sqlalchemy as sa

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None

def upgrade():
    op.create_table('market_import_runs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('bundle_hash', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=12), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('previous_run_id', sa.Integer(), nullable=True),
    sa.Column('manifest', sa.JSON(), nullable=False),
    sa.Column('directory_snapshot', sa.JSON(), nullable=False),
    sa.Column('statistics', sa.JSON(), nullable=False),
    sa.Column('rows_seen', sa.Integer(), nullable=False),
    sa.Column('inserted_versions', sa.Integer(), nullable=False),
    sa.Column('reused_versions', sa.Integer(), nullable=False),
    sa.Column('error_type', sa.String(length=100), nullable=True),
    sa.Column('error_message', sa.Text(), nullable=True),
    sa.CheckConstraint("status != 'completed' OR rows_seen = inserted_versions + reused_versions", name='ck_market_import_reconciliation'),
    sa.CheckConstraint("status IN ('running','completed','skipped','failed')", name='ck_market_import_status'),
    sa.CheckConstraint('rows_seen >= 0 AND inserted_versions >= 0 AND reused_versions >= 0', name='ck_market_import_nonnegative'),
    sa.ForeignKeyConstraint(['previous_run_id'], ['market_import_runs.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_market_import_bundle_status', 'market_import_runs', ['bundle_hash', 'status'], unique=False)
    op.create_index('uq_market_import_completed_bundle', 'market_import_runs', ['bundle_hash'], unique=True,
                    postgresql_where=sa.text("status = 'completed'"), sqlite_where=sa.text("status = 'completed'"))
    op.create_table('commodities',
    sa.Column('id', sa.String(length=80), nullable=False),
    sa.Column('source_id', sa.String(length=32), nullable=False),
    sa.Column('names', sa.JSON(), nullable=False),
    sa.Column('details', sa.JSON(), nullable=False),
    sa.Column('last_import_run_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['last_import_run_id'], ['market_import_runs.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_commodities_source_id'), 'commodities', ['source_id'], unique=False)
    op.create_table('markets',
    sa.Column('id', sa.String(length=80), nullable=False),
    sa.Column('source_id', sa.String(length=32), nullable=False),
    sa.Column('names', sa.JSON(), nullable=False),
    sa.Column('details', sa.JSON(), nullable=False),
    sa.Column('last_import_run_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['last_import_run_id'], ['market_import_runs.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_markets_source_id'), 'markets', ['source_id'], unique=False)
    op.create_table('varieties',
    sa.Column('id', sa.String(length=80), nullable=False),
    sa.Column('commodity_id', sa.String(length=80), nullable=False),
    sa.Column('name_key', sa.Text(), nullable=False),
    sa.Column('names', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['commodity_id'], ['commodities.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('commodity_id', 'name_key', name='uq_variety_commodity_name')
    )
    op.create_index(op.f('ix_varieties_commodity_id'), 'varieties', ['commodity_id'], unique=False)
    op.create_table('price_observations',
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('record_key', sa.String(length=64), nullable=False),
    sa.Column('version_hash', sa.String(length=64), nullable=False),
    sa.Column('source_id', sa.String(length=32), nullable=False),
    sa.Column('market_id', sa.String(length=80), nullable=False),
    sa.Column('commodity_id', sa.String(length=80), nullable=False),
    sa.Column('variety_id', sa.String(length=80), nullable=False),
    sa.Column('price_date', sa.Date(), nullable=True),
    sa.Column('grade_key', sa.Text(), nullable=False),
    sa.Column('origin_key', sa.Text(), nullable=False),
    sa.Column('price_unit', sa.String(length=24), nullable=True),
    sa.Column('arrival_unit', sa.String(length=16), nullable=True),
    sa.Column('min_price', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('max_price', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('modal_price', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('arrival_quantity', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('price_checks_passed', sa.Boolean(), nullable=False),
    sa.Column('quality_flags', sa.JSON(), nullable=False),
    sa.Column('standardized_record', sa.JSON(), nullable=False),
    sa.Column('first_import_run_id', sa.Integer(), nullable=False),
    sa.CheckConstraint("arrival_unit IS NULL OR arrival_unit IN ('tonne','number','bundle')", name='ck_arrival_unit'),
    sa.CheckConstraint("price_unit IS NULL OR price_unit IN ('INR/quintal','INR/number','INR/unit','INR/bundle')", name='ck_price_unit'),
    sa.CheckConstraint('NOT price_checks_passed OR (price_date IS NOT NULL AND price_unit IS NOT NULL AND min_price IS NOT NULL AND max_price IS NOT NULL AND modal_price IS NOT NULL AND min_price > 0 AND min_price <= modal_price AND modal_price <= max_price)', name='ck_usable_price'),
    sa.ForeignKeyConstraint(['commodity_id'], ['commodities.id'], ),
    sa.ForeignKeyConstraint(['first_import_run_id'], ['market_import_runs.id'], ),
    sa.ForeignKeyConstraint(['market_id'], ['markets.id'], ),
    sa.ForeignKeyConstraint(['variety_id'], ['varieties.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('record_key', 'version_hash', name='uq_price_record_version')
    )
    op.create_index('ix_price_market_commodity_date', 'price_observations', ['market_id', 'commodity_id', 'price_date'], unique=False)
    op.create_index('ix_price_record_key', 'price_observations', ['record_key'], unique=False)
    op.create_table('market_import_rows',
    sa.Column('run_id', sa.Integer(), nullable=False),
    sa.Column('source_id', sa.String(length=32), nullable=False),
    sa.Column('source_record_number', sa.Integer(), nullable=False),
    sa.Column('observation_id', sa.String(length=64), nullable=False),
    sa.Column('source_observation_id', sa.String(length=80), nullable=False),
    sa.Column('source_record_id', sa.Text(), nullable=False),
    sa.Column('source_file_sha256', sa.String(length=64), nullable=False),
    sa.Column('source_payload_sha256', sa.String(length=64), nullable=False),
    sa.Column('raw_record', sa.JSON(), nullable=False),
    sa.Column('duplicate_in_run', sa.Boolean(), nullable=False),
    sa.Column('conflicting_in_run', sa.Boolean(), nullable=False),
    sa.CheckConstraint('source_record_number >= 2', name='ck_import_record_number'),
    sa.ForeignKeyConstraint(['observation_id'], ['price_observations.id'], ),
    sa.ForeignKeyConstraint(['run_id'], ['market_import_runs.id'], ),
    sa.PrimaryKeyConstraint('run_id', 'source_id', 'source_record_number'),
    sa.UniqueConstraint('run_id', 'source_observation_id', name='uq_import_source_observation')
    )
    op.create_index('ix_import_observation_run', 'market_import_rows', ['observation_id', 'run_id'], unique=False)

def downgrade():
    op.drop_index('ix_import_observation_run', table_name='market_import_rows')
    op.drop_table('market_import_rows')
    op.drop_index('ix_price_record_key', table_name='price_observations')
    op.drop_index('ix_price_market_commodity_date', table_name='price_observations')
    op.drop_table('price_observations')
    op.drop_index(op.f('ix_varieties_commodity_id'), table_name='varieties')
    op.drop_table('varieties')
    op.drop_index(op.f('ix_markets_source_id'), table_name='markets')
    op.drop_table('markets')
    op.drop_index(op.f('ix_commodities_source_id'), table_name='commodities')
    op.drop_table('commodities')
    op.drop_index('ix_market_import_bundle_status', table_name='market_import_runs')
    op.drop_index('uq_market_import_completed_bundle', table_name='market_import_runs')
    op.drop_table('market_import_runs')
