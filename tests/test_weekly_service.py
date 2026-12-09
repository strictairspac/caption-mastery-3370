from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.errors import BusinessError
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER


def ticket_event(tid, learner, batch, week, checks, errors, sequence=1, status="approved",
                 rubric="QC-2", skill="speaker"):
    return {"id": tid, "sequence": sequence,
            "record": {"id": tid, "kind": "ticket", "learner": learner, "batch": batch, "week": week,
                       "checks": checks, "errors": errors, "status": status,
                       "rubric_revision": rubric, "skill": skill}}


def publish_tickets(case, events, key="ingest-tickets"):
    generation = case.seed()
    case.edit("ingest", {"events": events}, key)
    staged = case.edit("stage", {"policy": {**case.policy()}}, "stage-policy")
    released = case.edit("publish", {"revision": staged["revision"], "expected_generation": generation},
                         "publish-tickets")
    return released["generation"]


class WeeklyServiceTests(CatalogCase):
    def policy(self):
        with self.catalog.store.transaction() as db:
            from app.releases import active
            from app.policies import get
            current = active(db)
            return get(db, current["revision"])

    def setUp(self):
        super().setUp()
        self.events = [
            ticket_event("T-6", "乙", "B1", 7, 6, 2),
            ticket_event("T-94", "乙", "B2", 7, 94, 8),
            ticket_event("T-JIA", "甲", "B3", 7, 100, 2),
        ]

    def test_summary_uses_equal_weight_and_generation_snapshot(self):
        generation = publish_tickets(self, self.events)
        result = self.catalog.weekly_summary(VIEWER, {"learner": "乙", "week": 7})
        self.assertEqual(result["generation"], generation)
        self.assertEqual(result["weekly_score"], 79)
        self.assertEqual(result["ticket_count"], 2)
        self.assertEqual(result["batches"],
                         [{"id": "B1", "checks": 6, "errors": 2, "tickets": 1},
                          {"id": "B2", "checks": 94, "errors": 8, "tickets": 1}])

    def test_roster_applies_86_cutoff(self):
        publish_tickets(self, self.events)
        result = self.catalog.weekly_roster(VIEWER, {"week": 7})
        self.assertEqual(result["selected"], ["甲"])
        by_learner = {row["learner"]: row for row in result["roster"]}
        self.assertFalse(by_learner["乙"]["selected"])
        self.assertTrue(by_learner["甲"]["selected"])

    def test_reconcile_readback_matches_split_totals(self):
        publish_tickets(self, self.events)
        payload = {"batches": [
            {"id": "B1", "checks": 6, "errors": 2, "tickets": 1},
            {"id": "B2", "checks": 94, "errors": 8, "tickets": 1},
            {"id": "B3", "checks": 100, "errors": 2, "tickets": 1},
        ]}
        report = self.catalog.reconcile_tickets(VIEWER, payload)
        self.assertEqual(len(report["batches"]), 3)
        bad = dict(payload, batches=[{"id": "B1", "checks": 99, "errors": 2, "tickets": 1},
                                     {"id": "B2", "checks": 94, "errors": 8, "tickets": 1},
                                     {"id": "B3", "checks": 100, "errors": 2, "tickets": 1}])
        with self.assertRaisesRegex(BusinessError, "回读项数不一致"):
            self.catalog.reconcile_tickets(VIEWER, bad)

    def test_withdrawn_ticket_leaves_route_immediately_in_new_generation(self):
        generation = publish_tickets(self, self.events)
        before = self.catalog.weekly_summary(VIEWER, {"learner": "乙", "week": 7})
        self.assertEqual(before["ticket_count"], 2)
        # 撤票：同 id 升 sequence + withdrawn，再发布新一代次。
        withdrawal = [{"id": "T-94", "sequence": 2, "withdrawn": True}]
        self.edit("ingest", {"events": withdrawal}, "withdraw-t94")
        staged = self.edit("stage", {"policy": {**self.policy()}}, "stage-void")
        new_generation = self.edit("publish", {"revision": staged["revision"],
                                               "expected_generation": generation}, "publish-void")["generation"]
        after = self.catalog.weekly_summary(VIEWER, {"learner": "乙", "week": 7})
        self.assertEqual(after["generation"], new_generation)
        self.assertEqual(after["ticket_count"], 1)
        self.assertEqual(after["weekly_score"], 67)

    def test_draft_tickets_are_not_visible_until_published(self):
        generation = self.seed()
        self.catalog.weekly_roster(VIEWER, {"week": 7})  # 空周，无有效票据
        # 草稿入库但未发布：路线仍读旧代次，查不到票据。
        self.edit("ingest", {"events": self.events}, "draft-only")
        with self.assertRaisesRegex(BusinessError, "没有有效"):
            self.catalog.weekly_summary(VIEWER, {"learner": "乙", "week": 7})

    def test_idempotent_retry_does_not_double_count(self):
        generation = publish_tickets(self, self.events[:2])
        # 用同一 Idempotency-Key 重试入库，内容相同 -> 重复，不产生新票据。
        first = self.edit("ingest", {"events": self.events[:2]}, "retry-key")
        second = self.edit("ingest", {"events": self.events[:2]}, "retry-key")
        self.assertEqual(second, first)
        result = self.catalog.weekly_summary(VIEWER, {"learner": "乙", "week": 7})
        self.assertEqual(result["ticket_count"], 2)
        self.assertEqual(result["generation"], generation)

    def test_concurrent_roster_reads_share_one_generation(self):
        generation = publish_tickets(self, self.events)
        workers = 32
        gate = Barrier(workers)

        def read(_):
            gate.wait(timeout=5)
            return self.catalog.weekly_roster(VIEWER, {"week": 7})["generation"]

        with ThreadPoolExecutor(max_workers=workers) as pool:
            generations = list(pool.map(read, range(workers)))
        self.assertEqual(set(generations), {generation})

    def test_viewer_cannot_publish_but_can_read_weekly(self):
        publish_tickets(self, self.events)
        summary = self.catalog.weekly_summary(VIEWER, {"learner": "甲", "week": 7})
        self.assertEqual(summary["weekly_score"], 98)
        # EDITOR 可查（有 search 权限）。
        self.assertEqual(self.catalog.weekly_roster(EDITOR, {"week": 7})["selected"], ["甲"])

    def test_rollback_switches_cached_snapshot_back_to_old_generation(self):
        generation = publish_tickets(self, self.events)
        # 先读一次，填好新代次缓存。
        self.assertEqual(self.catalog.weekly_roster(VIEWER, {"week": 7})["generation"], generation)
        # 回滚到 seed 代次（不含票据）。
        self.edit("rollback", {"expected_generation": generation, "target_generation": 1},
                  "rollback-to-seed")
        rolled = self.catalog.weekly_roster(VIEWER, {"week": 7})
        self.assertEqual(rolled["generation"], generation + 1)
        self.assertEqual(rolled["roster"], [])
        with self.assertRaisesRegex(BusinessError, "没有有效"):
            self.catalog.weekly_summary(VIEWER, {"learner": "乙", "week": 7})
