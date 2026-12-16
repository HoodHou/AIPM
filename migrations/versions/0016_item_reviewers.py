"""Name the people who review a work item's delivery."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("work_items", sa.Column("reviewers", JSONB(), server_default="[]", nullable=False))


def downgrade():
    op.drop_column("work_items", "reviewers")
