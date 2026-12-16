"""Planned starts in the item list and in each person's overview."""

import unittest
from datetime import date
from itertools import product
from unittest.mock import patch

from sqlalchemy.orm import Session

from hub import planning
from hub.db import database_engine
from hub.models import ITEM_STATUSES, Member, Pipeline, WorkItem
from hub.people import Actor
from tests.support import temporary_database


YESTERDAY = date(2026, 12, 2)
TODAY = date(2026, 12, 3)
TOMORROW = date(2026, 12, 4)


class StartDateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(temporary_database())

    def setUp(self):
        self.db = self.enterContext(Session(database_engine()))
        self.enterContext(patch("hub.planning.today", return_value=TODAY))
        self.manager = Actor("zhou", "周", "manager")
        self.worker = Actor("lin", "林", "member")
        for actor in (self.manager, self.worker):
            self.db.add(Member(id=actor.id, name=actor.name, role=actor.role))
        self.db.flush()

    def item(self, number, starts_on, **fields):
        self.db.add(WorkItem(id=f"TASK-{number}", title="制作", starts_on=starts_on, **fields))

    def test_work_item_start_due_by_date_and_status(self):
        expected = {}
        cases = product(ITEM_STATUSES, (YESTERDAY, TODAY, TOMORROW, None))
        for number, (status, starts_on) in enumerate(cases, 1):
            self.item(number, starts_on, status=status)
            expected[f"TASK-{number}"] = (
                starts_on.isoformat() if starts_on else None,
                status == "todo" and starts_on in (YESTERDAY, TODAY),
            )
        rows = planning.find_items(self.db, self.worker)
        self.assertEqual({row["id"]: (row["starts_on"], row["start_due"]) for row in rows}, expected)

    def test_overview_lists_due_work_by_person_date_and_number(self):
        self.db.add(Pipeline(id="P-1", name="制作流程"))
        self.db.flush()
        self.item(1, YESTERDAY, pipeline_id="P-1", assignee=self.worker.id)
        self.db.flush()
        self.item(10, TODAY, pipeline_id="P-1", pipeline_step=1, parent_id="TASK-1", assignee=self.worker.id)
        self.item(9, TODAY, assignee=self.worker.id)
        self.item(21, YESTERDAY, assignee=self.manager.id)
        self.item(3, YESTERDAY)
        self.item(4, YESTERDAY, status="draft", assignee=self.worker.id)
        self.item(5, YESTERDAY, status="doing", assignee=self.worker.id)
        self.item(6, TOMORROW, assignee=self.worker.id)
        self.item(7, None, assignee=self.worker.id)

        team = planning.overview(self.db, self.manager)["start_due"]
        mine = planning.overview(self.db, self.worker)["start_due"]
        # TASK-1 is a whole pipeline item: its date is the one people set, so it is listed along with its dated step.
        self.assertEqual([row["id"] for row in team], ["TASK-1", "TASK-3", "TASK-21", "TASK-9", "TASK-10"])
        self.assertEqual([row["id"] for row in mine], ["TASK-1", "TASK-9", "TASK-10"])
        self.assertTrue(all(row["start_due"] for row in team))

    def test_overview_returns_the_earliest_200_due_items(self):
        for number in range(1, 202):
            self.item(number, TODAY)
        self.item(202, YESTERDAY)
        rows = planning.overview(self.db, self.manager)["start_due"]
        expected = ["TASK-202"] + [f"TASK-{number}" for number in range(1, 200)]
        self.assertEqual([row["id"] for row in rows], expected)
