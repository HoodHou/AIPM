"""Let a skill proposal stand on its own, without a work item."""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("skill_changes", "item_id", existing_type=sa.Text(), nullable=True)


def downgrade():
    op.execute("DELETE FROM skill_changes WHERE item_id IS NULL")
    op.alter_column("skill_changes", "item_id", existing_type=sa.Text(), nullable=False)
