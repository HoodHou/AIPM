"""Remember which Agents each member has reached the platform with."""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def _split(agent):
    name, _, version = agent.partition("/")
    return name.strip()[:200], version.strip()[:200]


def upgrade():
    op.create_table(
        "agent_connections",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("member_id", sa.Text(), sa.ForeignKey("members.id"), nullable=False),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), server_default="", nullable=False),
        sa.Column("machine", sa.Text(), server_default="", nullable=False),
        sa.Column("client", sa.Text(), server_default="", nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("member_id", "agent", "machine", name="agent_connections_one"),
    )
    # What is already on record: claims say which machine, MCP events say when an Agent was last at work.
    bind = op.get_bind()
    rows = {}
    claims = bind.execute(sa.text(
        "SELECT member_id, agent, machine, min(started_at), max(coalesce(ended_at, started_at)) "
        "FROM work_claims WHERE agent <> '' GROUP BY member_id, agent, machine ORDER BY 5"
    ))
    for member, agent, machine, first, last in claims:
        name, version = _split(agent)
        if not name:
            continue
        row = rows.setdefault((member, name, machine.strip()[:200]), {"version": version, "first": first, "last": last})
        row["first"] = min(row["first"], first)
        if last >= row["last"]:
            row["last"], row["version"] = last, version
    events = bind.execute(sa.text(
        "SELECT actor, agent, min(at), max(at) FROM work_events "
        "WHERE via = 'mcp' AND agent <> '' AND actor IS NOT NULL GROUP BY actor, agent ORDER BY 4"
    ))
    for member, agent, first, last in events:
        name, version = _split(agent)
        if not name:
            continue
        same = [key for key in rows if key[:2] == (member, name)]
        key = max(same, key=lambda found: rows[found]["last"]) if same else (member, name, "")
        row = rows.setdefault(key, {"version": version, "first": first, "last": last})
        row["first"] = min(row["first"], first)
        if last >= row["last"]:
            row["last"], row["version"] = last, version
    table = sa.table(
        "agent_connections", sa.column("member_id"), sa.column("agent"), sa.column("version"), sa.column("machine"),
        sa.column("first_seen"), sa.column("last_seen"),
    )
    if rows:
        op.bulk_insert(table, [
            {"member_id": member, "agent": name, "machine": machine, "version": row["version"],
             "first_seen": row["first"], "last_seen": row["last"]}
            for (member, name, machine), row in rows.items()
        ])


def downgrade():
    op.drop_table("agent_connections")
