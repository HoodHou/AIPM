"""Allow marking one active pipeline as the team's default production flow."""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("pipelines", sa.Column("is_default", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_index(
        "one_default_pipeline", "pipelines", ["is_default"],
        unique=True, postgresql_where=sa.text("is_default"),
    )
    op.create_check_constraint("default_pipeline_must_be_active", "pipelines", "NOT is_default OR active")


def downgrade():
    op.drop_constraint("default_pipeline_must_be_active", "pipelines", type_="check")
    op.drop_index("one_default_pipeline", table_name="pipelines")
    op.drop_column("pipelines", "is_default")
