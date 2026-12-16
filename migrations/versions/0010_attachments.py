"""Store work item attachments (.diff, .md, files) with 7-day post-archival expiry."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "work_attachments",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("item_id", sa.Text, sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("filename", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("content_type", sa.Text, nullable=False, server_default="application/octet-stream"),
        sa.Column("size_bytes", sa.Integer, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("storage_path", sa.Text, nullable=False),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
        sa.Column("meta", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("uploaded_by", sa.Text, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("via", sa.Text, nullable=False),
        sa.Column("agent", sa.Text, nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("purged_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("kind IN ('diff', 'markdown', 'text', 'image', 'binary')"),
    )
    op.create_index("ix_work_attachments_item_id", "work_attachments", ["item_id"])
    op.create_index("ix_work_attachments_expires_at", "work_attachments", ["expires_at"])
    op.create_index("ix_work_attachments_purged_at", "work_attachments", ["purged_at"])


def downgrade():
    op.drop_table("work_attachments")
