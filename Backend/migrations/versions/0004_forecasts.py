"""Versioned forecast evaluation reports and gated monthly prices."""
from alembic import op
import sqlalchemy as sa

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('forecast_runs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('generated_at', sa.DateTime(), nullable=False),
        sa.Column('finished_at', sa.DateTime()),
        sa.Column('status', sa.String(12), nullable=False),
        sa.Column('engine_version', sa.String(40), nullable=False),
        sa.Column('model_versions', sa.JSON(), nullable=False),
        sa.Column('policy', sa.JSON(), nullable=False),
        sa.Column('input_snapshot', sa.JSON(), nullable=False),
        sa.Column('summary', sa.JSON(), nullable=False),
        sa.Column('error_type', sa.String(100)),
        sa.CheckConstraint("status IN ('running','completed','failed')", name='ck_forecast_status'))
    op.create_table('forecast_evaluations',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('run_id', sa.Integer(), sa.ForeignKey('forecast_runs.id'), nullable=False),
        sa.Column('series_key', sa.String(64), nullable=False),
        sa.Column('series', sa.JSON(), nullable=False),
        sa.Column('eligibility', sa.JSON(), nullable=False),
        sa.Column('monthly_data', sa.JSON(), nullable=False),
        sa.Column('horizons', sa.JSON(), nullable=False))
    op.create_index('ix_forecast_evaluation_run_series', 'forecast_evaluations', ['run_id', 'series_key'], unique=True)
    op.create_index('ix_forecast_evaluations_series_key', 'forecast_evaluations', ['series_key'])
    op.create_table('forecast_points',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('evaluation_id', sa.Integer(), sa.ForeignKey('forecast_evaluations.id'), nullable=False),
        sa.Column('horizon_months', sa.Integer(), nullable=False),
        sa.Column('target_month', sa.Date(), nullable=False),
        sa.Column('model', sa.String(40), nullable=False),
        sa.Column('model_version', sa.String(80), nullable=False),
        sa.Column('point_price', sa.Numeric(24, 8), nullable=False),
        sa.Column('lower', sa.Numeric(24, 8), nullable=False),
        sa.Column('upper', sa.Numeric(24, 8), nullable=False),
        sa.CheckConstraint('horizon_months BETWEEN 1 AND 6', name='ck_forecast_horizon'),
        sa.CheckConstraint('lower > 0 AND lower <= point_price AND point_price <= upper', name='ck_forecast_prices'))
    op.create_index('ix_forecast_point_evaluation_horizon', 'forecast_points', ['evaluation_id', 'horizon_months'], unique=True)


def downgrade():
    op.drop_table('forecast_points')
    op.drop_table('forecast_evaluations')
    op.drop_table('forecast_runs')
