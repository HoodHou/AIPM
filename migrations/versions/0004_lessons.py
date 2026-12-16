"""Keep lessons from work items so people doing the same pipeline step can use them."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "work_lessons",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("item_id", sa.Text, sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("pipeline_id", sa.Text, sa.ForeignKey("pipelines.id")),
        sa.Column("step_name", sa.Text, nullable=False, server_default=""),
        sa.Column("author", sa.Text, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("via", sa.Text, nullable=False),
        sa.Column("agent", sa.Text, nullable=False, server_default=""),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="open"),
        sa.Column("decided_by", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('open', 'adopted', 'dismissed')", name="valid_lesson_status"),
    )
    op.create_index("work_lessons_by_item", "work_lessons", ["item_id", "id"])
    op.create_index("work_lessons_by_step", "work_lessons", ["pipeline_id", "step_name"])


def downgrade():
    op.drop_table("work_lessons")
