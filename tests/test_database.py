import json
import os
import unittest
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from hub.db import SCHEMA_REVISION, database_engine, database_ready
from hub.local import ROOT
from tests.support import temporary_database


class DatabaseTests(unittest.TestCase):
    def test_readiness_revision_tracks_migrations(self):
        scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
        self.assertEqual(scripts.get_heads(), [SCHEMA_REVISION])

    def test_start_dates_round_trip_keeps_existing_version_and_item(self):
        self.enterContext(temporary_database("0005"))
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO release_versions (id, label, kind) VALUES ('V-1', '热更', 'hotfix')"))
            conn.execute(text("INSERT INTO work_items (id, title, version_id) VALUES ('TASK-1', '掉落表', 'V-1')"))

        command.upgrade(config, "0006")
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT id, label, starts_on FROM release_versions")).one(),
                             ("V-1", "热更", None))
            self.assertEqual(conn.execute(text("SELECT id, title, version_id, starts_on FROM work_items")).one(),
                             ("TASK-1", "掉落表", "V-1", None))

        command.downgrade(config, "0005")
        with engine.connect() as conn:
            for table in ("release_versions", "work_items"):
                self.assertNotIn("starts_on", [column["name"] for column in inspect(conn).get_columns(table)])
            self.assertEqual(conn.execute(text("SELECT id, label FROM release_versions")).one(), ("V-1", "热更"))
            self.assertEqual(conn.execute(text("SELECT id, title, version_id FROM work_items")).one(),
                             ("TASK-1", "掉落表", "V-1"))

    def test_kept_versions_backfill_and_downgrade(self):
        self.enterContext(temporary_database("0006"))
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO members (id, name, role) VALUES ('lin', '林', 'manager')"))
            conn.execute(text("""
                INSERT INTO pipelines (id, name, kind, description, steps, created_by, revision, updated_at)
                VALUES ('P-1', '美术', '原画', '绘制', '[{"name":"草图"}]', 'lin', 1, '2026-11-01'),
                       ('P-2', '程序', '客户端', '接入', '[{"name":"调试"}]', 'lin', 4, '2026-11-02')
            """))
            conn.execute(text("""
                INSERT INTO work_items (id, title, pipeline_id, parent_id, pipeline_step)
                VALUES ('first', '从未修改的管线', 'P-1', NULL, NULL),
                       ('first-step', '步骤', 'P-1', 'first', 1),
                       ('old', '第 1 版生成', 'P-2', NULL, NULL),
                       ('old-step', '旧步骤', 'P-2', 'old', 1),
                       ('manual', '手动子项', NULL, 'old', NULL),
                       ('gap', '缺一次修改记录', 'P-2', NULL, NULL),
                       ('recorded', '套用时记了版本', 'P-2', NULL, NULL),
                       ('recorded-step', '生成的步骤', 'P-2', 'recorded', 1),
                       ('last', '第 4 版生成', 'P-2', NULL, NULL),
                       ('unknown', '没有套用记录', 'P-2', NULL, NULL),
                       ('unknown-step', '无法确定的步骤', 'P-2', 'unknown', 1)
            """))
            # All timestamps tie in this transaction. The append order distinguishes the changes.
            events = [
                ("pipeline.created", None, 1), ("pipeline.applied", "old", None),
                ("pipeline.edited", None, 2), ("pipeline.applied", "gap", None),
                ("pipeline.applied", "recorded", 3), ("pipeline.edited", None, 4),
                ("pipeline.applied", "last", None),
            ]
            for kind, item, revision in events:
                data = {"pipeline": "P-2"}
                if revision is not None:
                    data["revision"] = revision
                conn.execute(text("""
                    INSERT INTO work_events (actor, via, kind, item_id, data)
                    VALUES ('lin', 'mcp', :kind, :item, CAST(:data AS jsonb))
                """), {"kind": kind, "item": item, "data": json.dumps(data)})

        command.upgrade(config, "0007")
        with engine.begin() as conn:
            self.assertEqual(conn.execute(text("""
                SELECT v.pipeline_id, v.revision, v.name, v.kind, v.description, v.steps, v.saved_by,
                       v.saved_at = p.updated_at, v.note
                FROM pipeline_versions v JOIN pipelines p ON v.pipeline_id = p.id ORDER BY p.id
            """)).all(), [
                ("P-1", 1, "美术", "原画", "绘制", [{"name": "草图"}], "lin", True, ""),
                ("P-2", 4, "程序", "客户端", "接入", [{"name": "调试"}], None, True, ""),
            ])
            self.assertEqual(dict(conn.execute(text("SELECT id, pipeline_revision FROM work_items")).all()), {
                "first": 1, "first-step": 1, "old": 1, "old-step": 1, "manual": None, "gap": None,
                "recorded": 3, "recorded-step": 3, "last": 4, "unknown": None, "unknown-step": None,
            })
            first_seen = conn.scalar(text("""
                INSERT INTO skill_file_versions (skill, file, digest, content)
                VALUES ('art', 'SKILL.md', '123456789abc', '画图') RETURNING first_seen
            """))
            self.assertIsNotNone(first_seen.tzinfo)

        command.downgrade(config, "0006")
        with engine.connect() as conn:
            schema = inspect(conn)
            self.assertFalse(schema.has_table("pipeline_versions"))
            self.assertFalse(schema.has_table("skill_file_versions"))
            self.assertNotIn("pipeline_revision", [c["name"] for c in schema.get_columns("work_items")])
            self.assertEqual(conn.scalar(text("SELECT count(*) FROM work_items")), 11)
            self.assertEqual(conn.scalar(text("SELECT count(*) FROM work_events")), len(events))
            self.assertEqual(conn.scalar(text("SELECT revision FROM pipelines WHERE id = 'P-2'")), 4)

    def test_downgrade_keeps_attached_revisions_and_human_events(self):
        self.enterContext(temporary_database())
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO members (id, name, role) VALUES ('lin', '林', 'member')"))
            conn.execute(text("INSERT INTO work_items (id, title) VALUES ('TASK-1', '掉落表')"))
            conn.execute(text("INSERT INTO work_item_revisions (item_id, revision) VALUES ('TASK-1', '4300')"))
            conn.execute(text("INSERT INTO svn_commits (revision) VALUES (4300)"))
            conn.execute(text("INSERT INTO work_events (actor, via, kind, item_id) VALUES "
                              "('lin', 'web', 'created', 'TASK-1'), (NULL, 'svn', 'revisions', 'TASK-1')"))

        command.downgrade(config, "0004")
        with engine.connect() as conn:
            self.assertIsNone(conn.scalar(text("SELECT to_regclass('svn_commits')")))
            self.assertEqual(conn.scalars(text("SELECT actor FROM work_events")).all(), ["lin"])
            self.assertEqual(conn.scalars(text("SELECT revision FROM work_item_revisions")).all(), ["4300"])
            with self.assertRaises(IntegrityError), conn.begin_nested():
                conn.execute(text("INSERT INTO work_events (actor, via, kind) VALUES (NULL, 'svn', 'revisions')"))
        command.upgrade(config, "head")
        self.assertTrue(database_ready())

    def test_version_statuses_round_trip(self):
        self.enterContext(temporary_database("0010"))
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO release_versions (id, label, kind, status) VALUES ('V-1', '热更', 'hotfix', 'accepting')"
            ))

        command.upgrade(config, "0011")
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE release_versions SET status = 'shelved', status_reason = '等服务端修复', "
                "previous_status = 'accepting' WHERE id = 'V-1'"
            ))
            self.assertEqual(
                conn.execute(text("SELECT status, status_reason, previous_status FROM release_versions")).one(),
                ("shelved", "等服务端修复", "accepting"),
            )
            with self.assertRaises(IntegrityError), conn.begin_nested():
                conn.execute(text("UPDATE release_versions SET status = 'bogus' WHERE id = 'V-1'"))
            with self.assertRaises(IntegrityError), conn.begin_nested():
                conn.execute(text("UPDATE release_versions SET previous_status = 'released' WHERE id = 'V-1'"))

        command.downgrade(config, "0010")
        with engine.connect() as conn:
            cols = [column["name"] for column in inspect(conn).get_columns("release_versions")]
            self.assertNotIn("status_reason", cols)
            self.assertNotIn("previous_status", cols)
            self.assertEqual(
                conn.execute(text("SELECT id, status FROM release_versions")).one(),
                ("V-1", "accepting"),
            )

    def test_tags_migration_round_trip(self):
        self.enterContext(temporary_database("0011"))
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO work_items (id, title) VALUES ('TASK-1', '测试项')"))

        command.upgrade(config, "0012")
        with engine.begin() as conn:
            seeded = conn.scalars(text("SELECT name FROM work_tags")).all()
            self.assertIn("缺陷/BUG", seeded)
            self.assertIn("客户端", seeded)
            self.assertIn("服务端", seeded)
            conn.execute(text("UPDATE work_items SET tags = '[\"缺陷/BUG\", \"客户端\"]'::jsonb WHERE id = 'TASK-1'"))
            self.assertEqual(
                conn.scalar(text("SELECT tags FROM work_items WHERE id = 'TASK-1'")),
                ["缺陷/BUG", "客户端"],
            )
            with self.assertRaises(IntegrityError), conn.begin_nested():
                conn.execute(text("INSERT INTO work_tags (name, color) VALUES ('坏颜色', 'rainbow')"))

        command.downgrade(config, "0011")
        with engine.connect() as conn:
            schema = inspect(conn)
            self.assertFalse(schema.has_table("work_tags"))
            self.assertNotIn("tags", [c["name"] for c in schema.get_columns("work_items")])

    def test_freeze_times_migration_round_trip(self):
        self.enterContext(temporary_database("0012"))
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO release_versions (id, label, kind) VALUES ('V-1', '版更', 'release')"))

        command.upgrade(config, "0013")
        with engine.begin() as conn:
            self.assertIsNone(conn.scalar(text("SELECT freezes_at FROM release_versions WHERE id = 'V-1'")))
            conn.execute(text("UPDATE release_versions SET freezes_at = '2026-12-10 18:00+08' WHERE id = 'V-1'"))
            kept = conn.scalar(text("SELECT freezes_at FROM release_versions WHERE id = 'V-1'"))
            self.assertEqual(kept.utctimetuple()[:5], (2026, 12, 10, 10, 0))

        command.downgrade(config, "0012")
        with engine.connect() as conn:
            self.assertNotIn("freezes_at", [c["name"] for c in inspect(conn).get_columns("release_versions")])

    def test_default_pipeline_migration_round_trip(self):
        self.enterContext(temporary_database("0017"))
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO pipelines (id, name, steps) VALUES ('P-1', '甲', '[]'), ('P-2', '乙', '[]')"))

        command.upgrade(config, "0018")
        with engine.begin() as conn:
            self.assertEqual(
                conn.execute(text("SELECT id, is_default FROM pipelines ORDER BY id")).all(),
                [("P-1", False), ("P-2", False)],
            )
            conn.execute(text("UPDATE pipelines SET is_default = true WHERE id = 'P-1'"))
            with self.assertRaises(IntegrityError), conn.begin_nested():
                conn.execute(text("UPDATE pipelines SET is_default = true WHERE id = 'P-2'"))
            with self.assertRaises(IntegrityError), conn.begin_nested():
                conn.execute(text("UPDATE pipelines SET active = false WHERE id = 'P-1'"))

        command.downgrade(config, "0017")
        with engine.connect() as conn:
            self.assertNotIn("is_default", [c["name"] for c in inspect(conn).get_columns("pipelines")])

    def test_schedule_listing_migration_round_trip(self):
        self.enterContext(temporary_database("0019"))
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO release_versions (id, label, kind) VALUES ('V-1', '热更', 'hotfix')"))

        command.upgrade(config, "0020")
        with engine.connect() as conn:
            self.assertIs(conn.scalar(text("SELECT scheduled FROM release_versions WHERE id = 'V-1'")), True)

        command.downgrade(config, "0019")
        with engine.connect() as conn:
            self.assertNotIn("scheduled", [c["name"] for c in inspect(conn).get_columns("release_versions")])

    def test_unversioned_kind_migration_round_trip(self):
        self.enterContext(temporary_database("0018"))
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        kept = "INSERT INTO release_versions (id, label, kind) VALUES ('V-1', '平台与工具', 'unversioned')"
        with engine.connect() as conn, self.assertRaises(IntegrityError):
            conn.execute(text(kept))

        command.upgrade(config, "0019")
        with engine.begin() as conn:
            conn.execute(text(kept))

        command.downgrade(config, "0018")
        with engine.connect() as conn:
            self.assertEqual(conn.scalar(text("SELECT kind FROM release_versions WHERE id = 'V-1'")), "test")

    @unittest.skipUnless(os.environ.get("AIPM_DATABASE_URL"), "requires a migrated local PostgreSQL database")
    def test_work_items_reference_existing_versions(self):
        self.assertTrue(database_ready())
        # The outer transaction closes without commit, even when an assertion fails.
        with database_engine().connect() as conn:
            key = uuid4().hex
            conn.execute(text("INSERT INTO release_versions VALUES (:key, 'Local check', 'test')"), {"key": key})
            add_item = text("INSERT INTO work_items (id, title, version_id) VALUES (:id, 'Check', :version)")
            conn.execute(add_item, {"id": key, "version": key})
            conn.execute(add_item, {"id": key + "-backlog", "version": None})
            with self.assertRaises(IntegrityError), conn.begin_nested():
                conn.execute(add_item, {"id": key + "-unlinked", "version": key + "-missing"})
