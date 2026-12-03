"""Persist immutable farmer calculation snapshots; no seeded comparisons."""
from alembic import op
import sqlalchemy as sa

revision='0008'
down_revision='0007'
branch_labels=None
depends_on=None


def upgrade():
    op.create_table('crop_calculation_runs',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('harvest_id',sa.Integer(),sa.ForeignKey('harvests.id'),nullable=False),
        sa.Column('entered_by',sa.Integer(),sa.ForeignKey('users.id'),nullable=False),
        sa.Column('created_at',sa.DateTime(),nullable=False),
        sa.Column('basis_hash',sa.String(64),nullable=False),
        sa.Column('result',sa.JSON(),nullable=False))


def downgrade():
    op.drop_table('crop_calculation_runs')
