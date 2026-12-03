"""Initialize measured planner statistics after the maintained-data backfill."""
from alembic import op

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == 'postgresql':
        for table in ('market_import_runs', 'market_current_observations', 'market_availability'):
            op.execute('ANALYZE ' + table)


def downgrade():
    # Statistics are planner metadata, not schema/data to undo. No indexes or
    # statistics objects were introduced; the existing tables remain unchanged.
    pass
