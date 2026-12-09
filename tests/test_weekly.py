from unittest import TestCase

from app.domain.weekly import reconcile_batches, select_learners, summarize_week, valid_tickets


def ticket(tid, learner="乙", batch="B1", week=1, checks=10, errors=1, status="approved",
           rubric="QC-2", skill="speaker"):
    return {"id": tid, "kind": "ticket", "learner": learner, "batch": batch, "week": week,
            "checks": checks, "errors": errors, "status": status,
            "rubric_revision": rubric, "skill": skill}


# 业务样例：6 项错 2、94 项错 8。
SHORT = dict(ticket("T-6", checks=6, errors=2))
LONG = dict(ticket("T-94", batch="B2", checks=94, errors=8))


class WeeklyScoreTests(TestCase):
    def test_each_ticket_is_scored_independently_then_averaged_equally(self):
        # 6 项错 2 -> 67 分；94 项错 8 -> 91 分（四舍五入口径）。
        result = summarize_week([SHORT, LONG], "乙", 1)
        self.assertEqual([row["score"] for row in result["tickets"]], [67, 91])
        # 等权平均：(67 + 91 + 1)//2 = 79，而非按 100 项 10 错合并的 90 分。
        self.assertEqual(result["weekly_score"], 79)
        self.assertEqual(result["ticket_count"], 2)
        self.assertEqual(result["total_checks"], 100)
        self.assertEqual(result["total_errors"], 10)

    def test_equal_weight_blocks_the_item_pooled_admission_flip(self):
        # 业务现象：接口拆票时只认 94 项错 8 那张（91 分入选），
        # 换成按 100 项 10 错合并又得 90 分，准入随拆法变。
        interface_recognizes_only_long = summarize_week([LONG], "乙", 1)["weekly_score"]
        merged_pool = summarize_week([ticket("T-ALL", checks=100, errors=10)], "乙", 1)["weekly_score"]
        equal_weight = summarize_week([SHORT, LONG], "乙", 1)["weekly_score"]
        self.assertTrue(interface_recognizes_only_long >= 86)  # 91，旧接口会误入选
        self.assertTrue(merged_pool >= 86)                      # 90，合并口径仍入选
        self.assertFalse(equal_weight >= 86)                    # 79，每张票据独立等权，不入选

    def test_split_invariance_holds_when_pieces_have_equal_accuracy(self):
        # 等权模型可证明的拆票不变量：各片正确率相同时，拆票与合票分数严格相等。
        merged = [ticket("T-ALL", checks=100, errors=10)]
        pieces = [ticket("T-1", checks=50, errors=5),
                  ticket("T-2", batch="B2", checks=30, errors=3),
                  ticket("T-3", batch="B3", checks=20, errors=2)]
        self.assertEqual(summarize_week(merged, "乙", 1)["weekly_score"],
                         summarize_week(pieces, "乙", 1)["weekly_score"])

    def test_long_ticket_does_not_outweigh_short_ticket(self):
        # 一张 1000 项满分长票据 + 一张 6 项错 2 的短票据，应各占一半权重。
        rows = [ticket("BIG", checks=1000, errors=0), SHORT]
        result = summarize_week(rows, "乙", 1)
        self.assertEqual(result["weekly_score"], (100 + 67 + 1) // 2)

    def test_only_valid_approved_tickets_are_covered(self):
        rows = [SHORT, dict(LONG, status="voided"),
                dict(ticket("T-OTHER", learner="甲", batch="B3"), checks=10, errors=0),
                dict(ticket("T-OLD", batch="B3", week=2), checks=10, errors=0)]
        effective = valid_tickets(rows, "乙", 1)
        self.assertEqual([row["id"] for row in effective], ["T-6"])

    def test_withdrawal_removes_ticket_from_weekly_score_immediately(self):
        before = summarize_week([SHORT, LONG], "乙", 1)
        self.assertEqual(before["ticket_count"], 2)
        withdrawn_rows = [SHORT, dict(LONG, status="voided")]
        after = summarize_week(withdrawn_rows, "乙", 1)
        self.assertEqual(after["ticket_count"], 1)
        self.assertEqual(after["weekly_score"], 67)

    def test_rubric_revision_mismatch_is_excluded(self):
        rows = [SHORT, dict(LONG, rubric_revision="QC-3")]
        result = summarize_week(rows, "乙", 1, rubric_revision="QC-2")
        self.assertEqual([row["id"] for row in result["tickets"]], ["T-6"])

    def test_empty_week_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "没有有效"):
            summarize_week([dict(SHORT, status="voided")], "乙", 1)


class BatchReconcileTests(TestCase):
    def test_consistent_batch_readback_matches_split_totals(self):
        batches = [{"id": "B1", "checks": 6, "errors": 2, "tickets": 1},
                   {"id": "B2", "checks": 94, "errors": 8, "tickets": 1}]
        report = reconcile_batches([SHORT, LONG], batches)
        self.assertTrue(all(item["consistent"] for item in report.values()))
        self.assertEqual(report["B2"], {"id": "B2", "checks": 94, "errors": 8, "tickets": 1,
                                        "consistent": True})

    def test_same_batch_split_into_several_tickets_still_tallies(self):
        pieces = [ticket("P1", batch="B1", checks=6, errors=2),
                  ticket("P2", batch="B1", checks=44, errors=4),
                  ticket("P3", batch="B1", checks=50, errors=4)]
        # 同批拆 3 张，项数合计 100、错项 10。
        report = reconcile_batches(pieces, [{"id": "B1", "checks": 100, "errors": 10, "tickets": 3}])
        self.assertEqual(report["B1"]["tickets"], 3)

    def test_mismatched_item_count_is_rejected(self):
        bad = [{"id": "B1", "checks": 7, "errors": 2, "tickets": 1},
               {"id": "B2", "checks": 94, "errors": 8, "tickets": 1}]
        with self.assertRaisesRegex(ValueError, "回读项数不一致"):
            reconcile_batches([SHORT, LONG], bad)

    def test_mismatched_ticket_count_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "票据张数不一致"):
            reconcile_batches([SHORT, LONG],
                              [{"id": "B1", "checks": 6, "errors": 2, "tickets": 2},
                               {"id": "B2", "checks": 94, "errors": 8, "tickets": 1}])

    def test_missing_and_orphan_batches_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "缺少回读总数"):
            reconcile_batches([SHORT, LONG], [{"id": "B1", "checks": 6, "errors": 2, "tickets": 1}])
        with self.assertRaisesRegex(ValueError, "没有任何票据"):
            reconcile_batches([SHORT], [{"id": "B1", "checks": 6, "errors": 2, "tickets": 1},
                                        {"id": "B9", "checks": 1, "errors": 0, "tickets": 1}])

    def test_errors_cannot_exceed_checks(self):
        with self.assertRaisesRegex(ValueError, "错项数"):
            reconcile_batches([ticket("X", checks=5, errors=6)],
                              [{"id": "B1", "checks": 5, "errors": 6, "tickets": 1}])


class RosterTests(TestCase):
    def test_cutoff_excludes_scores_below_86(self):
        rows = [
            ticket("E1", learner="甲", checks=100, errors=2),   # 98 分，入选
            SHORT, LONG,                                          # 乙等权 80 分，不入选
            ticket("E3", learner="丙", batch="B3", checks=100, errors=13),  # 87 分，入选
        ]
        result = select_learners(rows, 1, cutoff=86)
        roster = {row["learner"]: row for row in result["roster"]}
        self.assertFalse(roster["乙"]["selected"])
        self.assertTrue(roster["甲"]["selected"])
        self.assertTrue(roster["丙"]["selected"])
        self.assertEqual(result["selected"], ["丙", "甲"])

    def test_boundary_score_86_is_selected(self):
        rows = [ticket("E", learner="丁", checks=100, errors=14)]  # 86 分
        result = select_learners(rows, 1, cutoff=86)
        self.assertEqual(result["selected"], ["丁"])

    def test_voided_tickets_do_not_appear_in_roster(self):
        rows = [dict(ticket("E", learner="甲", checks=100, errors=2), status="voided")]
        result = select_learners(rows, 1)
        self.assertEqual(result["roster"], [])
        self.assertEqual(result["selected"], [])
