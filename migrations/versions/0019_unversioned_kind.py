"""A fourth kind of version: work that ships with no release."""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("valid_version_kind", "release_versions", type_="check")
    op.create_check_constraint(
        "valid_version_kind", "release_versions", "kind IN ('release', 'hotfix', 'test', 'unversioned')"
    )


def downgrade():
    op.execute("UPDATE release_versions SET kind = 'test' WHERE kind = 'unversioned'")
    op.drop_constraint("valid_version_kind", "release_versions", type_="check")
    op.create_check_constraint("valid_version_kind", "release_versions", "kind IN ('release', 'hotfix', 'test')")
