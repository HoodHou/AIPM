"""Keep pipeline and skill file versions and identify the pipeline revision used by an item."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "pipeline_versions",
        sa.Column("pipeline_id", sa.Text, sa.ForeignKey("pipelines.id"), primary_key=True),
        sa.Column("revision", sa.Integer, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("steps", JSONB, nullable=False),
        sa.Column("saved_by", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
    )
    op.create_table(
        "skill_file_versions",
        sa.Column("skill", sa.Text, primary_key=True),
        sa.Column("file", sa.Text, primary_key=True),
        sa.Column("digest", sa.Text, primary_key=True),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.add_column("work_items", sa.Column("pipeline_revision", sa.Integer))

    op.execute("""
        INSERT INTO pipeline_versions (pipeline_id, revision, name, kind, description, steps, saved_by, saved_at)
        SELECT id, revision, name, kind, description, steps, CASE WHEN revision = 1 THEN created_by END, updated_at
        FROM pipelines
    """)
    op.execute("""
        UPDATE work_items i SET pipeline_revision = 1
        FROM pipelines p WHERE i.pipeline_id = p.id AND p.revision = 1
    """)

    # Prefer the revision recorded at application. For older application events without it,
    # surrounding saves bound the possible revisions. A gap may hide an edit on either side.
    op.execute("""
        WITH events AS (
            SELECT e.id, e.at, e.kind, e.item_id, COALESCE(e.data->>'pipeline', i.pipeline_id) AS pipeline_id,
                   e.data ? 'revision' AS has_revision,
                   CASE WHEN e.data->>'revision' ~ '^[1-9][0-9]{0,9}$'
                        THEN (e.data->>'revision')::bigint END AS revision
            FROM work_events e
            LEFT JOIN work_items i ON e.kind = 'pipeline.applied' AND i.id = e.item_id
            WHERE e.kind IN ('pipeline.created', 'pipeline.edited', 'pipeline.applied')
        ), bounds AS (
            SELECT *,
                   max(revision) FILTER (WHERE kind <> 'pipeline.applied') OVER (
                       PARTITION BY pipeline_id ORDER BY at, id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                   ) AS preceding_revision,
                   min(revision) FILTER (WHERE kind <> 'pipeline.applied') OVER (
                       PARTITION BY pipeline_id ORDER BY at, id ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING
                   ) AS following_revision,
                   count(*) FILTER (WHERE kind = 'pipeline.applied') OVER (PARTITION BY item_id) AS applications
            FROM events
        ), applied AS (
            SELECT b.item_id, p.id AS pipeline_id, p.revision AS current_revision,
                   CASE WHEN b.has_revision THEN b.revision
                        WHEN COALESCE(b.preceding_revision, 1) = COALESCE(b.following_revision - 1, p.revision)
                        THEN COALESCE(b.preceding_revision, 1) END AS revision
            FROM bounds b JOIN pipelines p ON p.id = b.pipeline_id
            WHERE b.kind = 'pipeline.applied' AND b.applications = 1 AND p.revision > 1
        )
        UPDATE work_items i SET pipeline_revision = a.revision
        FROM applied a
        WHERE i.id = a.item_id AND i.pipeline_id = a.pipeline_id AND i.pipeline_step IS NULL
          AND a.revision BETWEEN 1 AND a.current_revision
    """)
    op.execute("""
        UPDATE work_items step SET pipeline_revision = parent.pipeline_revision
        FROM work_items parent
        WHERE step.parent_id = parent.id AND step.pipeline_id = parent.pipeline_id
          AND step.pipeline_step IS NOT NULL AND step.pipeline_revision IS NULL
          AND parent.pipeline_step IS NULL AND parent.pipeline_revision IS NOT NULL
    """)


def downgrade():
    op.drop_column("work_items", "pipeline_revision")
    op.drop_table("skill_file_versions")
    op.drop_table("pipeline_versions")
