"""Keep skill changes proposed with deliveries."""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "skill_changes",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("item_id", sa.Text, sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("skill", sa.Text, nullable=False),
        sa.Column("file", sa.Text, nullable=False),
        sa.Column("base_digest", sa.Text),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("digest", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("author", sa.Text, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("via", sa.Text, nullable=False),
        sa.Column("agent", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.Text, nullable=False, server_default="open"),
        sa.Column("decided_by", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
        sa.CheckConstraint("status IN ('open', 'adopted', 'dismissed', 'superseded')"),
    )
    op.create_index("ix_skill_changes_status", "skill_changes", ["status"])
    op.create_index("ix_skill_changes_item_id", "skill_changes", ["item_id"])


def downgrade():
    op.drop_table("skill_changes")
