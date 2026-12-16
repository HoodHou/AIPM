"""Store planned start dates for versions and work items."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("release_versions", sa.Column("starts_on", sa.Date, nullable=True))
    op.add_column("work_items", sa.Column("starts_on", sa.Date, nullable=True))


def downgrade():
    op.drop_column("work_items", "starts_on")
    op.drop_column("release_versions", "starts_on")
