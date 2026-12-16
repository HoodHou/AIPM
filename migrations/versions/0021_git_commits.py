"""Track read-only Git dev commits alongside SVN commits."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "git_commits",
        sa.Column("sha", sa.Text, primary_key=True),
        sa.Column("seq", sa.BigInteger, sa.Identity(), nullable=False),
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
    op.create_index("git_commits_by_seq", "git_commits", ["seq"], unique=True)
    op.create_index("git_commits_by_committed_at", "git_commits", ["committed_at"])


def downgrade():
    op.drop_index("git_commits_by_committed_at", table_name="git_commits")
    op.drop_index("git_commits_by_seq", table_name="git_commits")
    op.drop_table("git_commits")
