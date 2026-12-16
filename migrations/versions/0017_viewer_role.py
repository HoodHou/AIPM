"""Add the read-only viewer member role."""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("valid_member_role", "members", type_="check")
    op.create_check_constraint("valid_member_role", "members", "role IN ('admin', 'manager', 'member', 'viewer')")


def downgrade():
    op.execute("UPDATE members SET role = 'member' WHERE role = 'viewer'")
    op.drop_constraint("valid_member_role", "members", type_="check")
    op.create_check_constraint("valid_member_role", "members", "role IN ('admin', 'manager', 'member')")
