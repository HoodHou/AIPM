"""Introduce versions and the work items scheduled against them."""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "release_versions",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.CheckConstraint("kind IN ('release', 'hotfix', 'test')", name="valid_version_kind"),
    )
    op.create_table(
        "work_items",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("version_id", sa.Text, sa.ForeignKey("release_versions.id")),
        sa.Column("assignee", sa.Text),
    )


def downgrade():
    op.drop_table("work_items")
    op.drop_table("release_versions")
