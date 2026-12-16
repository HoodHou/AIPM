"""Let managers take a version off the schedule panels."""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("release_versions", sa.Column("scheduled", sa.Boolean(), server_default=sa.true(), nullable=False))


def downgrade():
    op.drop_column("release_versions", "scheduled")
