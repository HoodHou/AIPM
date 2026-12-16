"""Add pipelines: reusable production flows whose steps become the subitems of a work item."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def moment(name):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()"))


def text(name):
    return sa.Column(name, sa.Text, nullable=False, server_default="")


def upgrade():
    op.create_table(
        "pipelines",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        text("kind"),
        text("description"),
        sa.Column("steps", JSONB, nullable=False, server_default="[]"),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("revision", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_by", sa.Text, sa.ForeignKey("members.id")),
        moment("created_at"),
        moment("updated_at"),
    )
    # People and Agents refer to a pipeline by name, so two pipelines in use never share one.
    op.create_index(
        "one_active_pipeline_per_name", "pipelines", ["name"],
        unique=True, postgresql_where=sa.text("active"),
    )
    op.execute("CREATE SEQUENCE pipeline_number")
    # A parent carries the pipeline it was given; each generated subitem also carries its step number.
    op.add_column("work_items", sa.Column("pipeline_id", sa.Text, sa.ForeignKey("pipelines.id")))
    op.add_column("work_items", sa.Column("pipeline_step", sa.Integer))
    op.create_index("work_items_by_pipeline", "work_items", ["pipeline_id"])


def downgrade():
    op.drop_index("work_items_by_pipeline", table_name="work_items")
    op.drop_column("work_items", "pipeline_step")
    op.drop_column("work_items", "pipeline_id")
    op.execute("DROP SEQUENCE pipeline_number")
    op.drop_index("one_active_pipeline_per_name", table_name="pipelines")
    op.drop_table("pipelines")
