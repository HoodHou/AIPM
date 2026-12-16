"""Track SVN dev commits and allow the platform to attach them without a human actor."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "svn_commits",
        sa.Column("revision", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("author", sa.Text, nullable=False, server_default=""),
        sa.Column("committed_at", sa.DateTime(timezone=True)),
        sa.Column("message", sa.Text, nullable=False, server_default=""),
        sa.Column("files", sa.Integer, nullable=False, server_default="0"),
        sa.Column("mentions", JSONB, nullable=False, server_default="[]"),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
        sa.Column("ignored_by", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("ignored_at", sa.DateTime(timezone=True)),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("work_item_revisions_by_revision", "work_item_revisions", ["revision"])
    op.alter_column("work_events", "actor", nullable=True)


def downgrade():
    # The previous schema can keep attached revisions, but only records events made by a person.
    op.execute("DELETE FROM work_events WHERE actor IS NULL")
    op.alter_column("work_events", "actor", nullable=False)
    op.drop_index("work_item_revisions_by_revision", table_name="work_item_revisions")
    op.drop_table("svn_commits")
