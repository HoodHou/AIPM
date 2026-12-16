"""Add blocked, shelved, and dropped version statuses with reason and previous stage."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

OLD_VERSION_STATUSES = ("planning", "developing", "frozen", "accepting", "released", "reviewed")
NEW_VERSION_STATUSES = (*OLD_VERSION_STATUSES, "blocked", "shelved", "dropped")
BEFORE_RELEASE = ("planning", "developing", "frozen", "accepting")


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def upgrade():
    op.drop_constraint("valid_version_status", "release_versions", type_="check")
    op.create_check_constraint(
        "valid_version_status", "release_versions", _one_of("status", NEW_VERSION_STATUSES),
    )
    op.add_column("release_versions", sa.Column("status_reason", sa.Text, nullable=False, server_default=""))
    op.add_column("release_versions", sa.Column("previous_status", sa.Text, nullable=True))
    op.create_check_constraint(
        "valid_version_previous_status",
        "release_versions",
        f"previous_status IS NULL OR {_one_of('previous_status', BEFORE_RELEASE)}",
    )


def downgrade():
    op.execute(
        "UPDATE release_versions "
        "SET status = COALESCE(previous_status, 'planning') "
        "WHERE status IN ('blocked', 'shelved', 'dropped')"
    )
    op.drop_constraint("valid_version_previous_status", "release_versions", type_="check")
    op.drop_column("release_versions", "previous_status")
    op.drop_column("release_versions", "status_reason")
    op.drop_constraint("valid_version_status", "release_versions", type_="check")
    op.create_check_constraint(
        "valid_version_status", "release_versions", _one_of("status", OLD_VERSION_STATUSES),
    )
