"""Add members and tokens, the work item workflow, and the record of what happened."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

VERSION_STATUSES = ("planning", "developing", "frozen", "accepting", "released", "reviewed")
ITEM_STATUSES = ("draft", "todo", "doing", "checking", "reviewing", "done", "live", "shelved", "dropped")


def one_of(column, values):
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def moment(name):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()"))


def later(name):
    return sa.Column(name, sa.DateTime(timezone=True))


def text(name, default=""):
    return sa.Column(name, sa.Text, nullable=False, server_default=default)


def member(name, **options):
    return sa.Column(name, sa.Text, sa.ForeignKey("members.id"), **options)


def upgrade():
    op.create_table(
        "members",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        moment("created_at"),
        sa.CheckConstraint("role IN ('admin', 'manager', 'member')", name="valid_member_role"),
    )
    op.create_table(
        "member_tokens",
        sa.Column("digest", sa.Text, primary_key=True),
        member("member_id", nullable=False),
        text("label"),
        moment("created_at"),
        later("revoked_at"),
    )

    op.add_column("release_versions", text("batch"))
    op.add_column("release_versions", sa.Column("planned_on", sa.Date))
    op.add_column("release_versions", text("status", "planning"))
    op.add_column("release_versions", text("notes"))
    op.add_column("release_versions", later("released_at"))
    op.add_column("release_versions", member("created_by"))
    op.add_column("release_versions", moment("created_at"))
    op.create_check_constraint("valid_version_status", "release_versions", one_of("status", VERSION_STATUSES))

    # Free-text assignees from the first schema become members so the foreign key holds.
    op.execute(
        "INSERT INTO members (id, name, role) "
        "SELECT DISTINCT assignee, assignee, 'member' FROM work_items WHERE assignee IS NOT NULL"
    )
    op.create_foreign_key("work_items_assignee_fkey", "work_items", "members", ["assignee"], ["id"])
    op.add_column("work_items", sa.Column("parent_id", sa.Text, sa.ForeignKey("work_items.id")))
    for name in ("kind", "goal", "inputs", "deliverables", "acceptance", "pipeline"):
        op.add_column("work_items", text(name))
    op.add_column("work_items", sa.Column("skills", JSONB, nullable=False, server_default="[]"))
    op.add_column("work_items", sa.Column("checks", JSONB, nullable=False, server_default="[]"))
    op.add_column("work_items", text("status", "todo"))
    op.add_column("work_items", text("blocker"))
    op.add_column("work_items", member("selected_by"))
    op.add_column("work_items", later("selected_at"))
    op.add_column("work_items", member("created_by"))
    op.add_column("work_items", moment("created_at"))
    op.add_column("work_items", moment("updated_at"))
    op.create_check_constraint("valid_item_status", "work_items", one_of("status", ITEM_STATUSES))
    op.create_index("work_items_by_version", "work_items", ["version_id"])
    op.create_index("work_items_by_assignee", "work_items", ["assignee", "status"])
    op.create_index("work_items_by_parent", "work_items", ["parent_id"])
    # Numbers are never reused, so "<PREFIX>-<n>" (default "TASK-<n>") and "V-<n>" stay stable names.
    for sequence, table, prefix in (
        ("work_item_number", "work_items", "[A-Za-z][A-Za-z0-9]*"), ("release_version_number", "release_versions", "V"),
    ):
        op.execute(f"CREATE SEQUENCE {sequence}")
        op.execute(f"""
            SELECT setval('{sequence}', COALESCE(MAX(n::bigint), 1), COUNT(*) > 0)
            FROM (SELECT substring(id FROM '^{prefix}-([1-9][0-9]*)$') AS n FROM {table}) legacy
            WHERE pg_input_is_valid(n, 'bigint')
        """)

    op.create_table(
        "work_item_dependencies",
        sa.Column("item_id", sa.Text, sa.ForeignKey("work_items.id"), primary_key=True),
        sa.Column("depends_on_id", sa.Text, sa.ForeignKey("work_items.id"), primary_key=True),
        sa.CheckConstraint("item_id <> depends_on_id", name="no_self_dependency"),
    )
    op.create_table(
        "work_claims",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("item_id", sa.Text, sa.ForeignKey("work_items.id"), nullable=False),
        member("member_id", nullable=False),
        text("agent"),
        text("machine"),
        text("session"),
        moment("started_at"),
        later("ended_at"),
        text("outcome"),
    )
    op.create_index(
        "one_open_claim_per_item", "work_claims", ["item_id"],
        unique=True, postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_table(
        "work_item_revisions",
        sa.Column("item_id", sa.Text, sa.ForeignKey("work_items.id"), primary_key=True),
        sa.Column("revision", sa.Text, primary_key=True),
        member("added_by"),
        moment("added_at"),
    )
    op.create_table(
        "work_events",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        moment("at"),
        member("actor", nullable=False),
        sa.Column("via", sa.Text, nullable=False),
        text("agent"),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("item_id", sa.Text, sa.ForeignKey("work_items.id")),
        sa.Column("version_id", sa.Text, sa.ForeignKey("release_versions.id")),
        text("body"),
        sa.Column("data", JSONB, nullable=False, server_default="{}"),
    )
    op.create_index("work_events_by_item", "work_events", ["item_id", "id"])
    op.create_index("work_events_by_version", "work_events", ["version_id", "id"])
    op.create_table(
        "skill_reads",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        moment("at"),
        member("member_id", nullable=False),
        sa.Column("skill", sa.Text, nullable=False),
        sa.Column("file", sa.Text, nullable=False),
        sa.Column("digest", sa.Text, nullable=False),
        sa.Column("item_id", sa.Text, sa.ForeignKey("work_items.id")),
    )


def downgrade():
    for table in ("skill_reads", "work_events", "work_item_revisions", "work_claims", "work_item_dependencies"):
        op.drop_table(table)
    op.execute("DROP SEQUENCE release_version_number")
    op.execute("DROP SEQUENCE work_item_number")
    for index in ("work_items_by_parent", "work_items_by_assignee", "work_items_by_version"):
        op.drop_index(index, table_name="work_items")
    op.drop_constraint("valid_item_status", "work_items")
    op.drop_constraint("work_items_assignee_fkey", "work_items")
    for name in (
        "updated_at", "created_at", "created_by", "selected_at", "selected_by", "blocker", "status",
        "checks", "skills", "pipeline", "acceptance", "deliverables", "inputs", "goal", "kind", "parent_id",
    ):
        op.drop_column("work_items", name)
    op.drop_constraint("valid_version_status", "release_versions")
    for name in ("created_at", "created_by", "released_at", "notes", "status", "planned_on", "batch"):
        op.drop_column("release_versions", name)
    op.drop_table("member_tokens")
    op.drop_table("members")
