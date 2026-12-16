"""Add work item tags catalog (work_tags) and tags JSONB column with GIN index on work_items."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

TAG_COLORS = ("red", "amber", "blue", "violet", "teal", "green", "slate")

DEFAULT_TAGS = (
    ("缺陷/BUG", "red", "类型"),
    ("需求", "blue", "类型"),
    ("优化", "amber", "类型"),
    ("技术债", "slate", "类型"),
    ("客户端", "blue", "端侧"),
    ("服务端", "slate", "端侧"),
    ("配置", "green", "端侧"),
    ("测试", "amber", "端侧"),
)


def upgrade():
    colors = ", ".join(repr(c) for c in TAG_COLORS)
    op.create_table(
        "work_tags",
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("color", sa.Text, nullable=False, server_default="slate"),
        sa.Column("category", sa.Text, nullable=False, server_default=""),
        sa.Column("created_by", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(f"color IN ({colors})", name="valid_tag_color"),
    )
    op.add_column("work_items", sa.Column("tags", JSONB, nullable=False, server_default="[]"))
    op.create_index("work_items_by_tags", "work_items", ["tags"], postgresql_using="gin")

    conn = op.get_bind()
    stmt = sa.text(
        "INSERT INTO work_tags (name, color, category) VALUES (:name, :color, :category) "
        "ON CONFLICT (name) DO NOTHING"
    )
    for name, color, category in DEFAULT_TAGS:
        conn.execute(stmt, {"name": name, "color": color, "category": category})


def downgrade():
    op.drop_index("work_items_by_tags", table_name="work_items")
    op.drop_column("work_items", "tags")
    op.drop_table("work_tags")
