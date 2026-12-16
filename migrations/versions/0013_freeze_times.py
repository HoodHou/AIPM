"""Store the moment a version is expected to freeze."""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("release_versions", sa.Column("freezes_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("release_versions", "freezes_at")
