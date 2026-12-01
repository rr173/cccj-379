"""单元与集成测试（仅标准库 unittest）。

运行：python3 -m unittest discover -s tests -v

题页正文固定为 PAGE_V1，三处公式文字依次是：
    第 0 处  引导句
    第 1 处  第 1 问
    第 2 处  第 2 问
题项 q1 覆盖第 1 处引用，q2 覆盖第 2 处引用。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import grading, submissions  # noqa: E402
from app.api import serve  # noqa: E402
from app.demo import (F1_TEXT, F2_TEXT, ITEM_Q1_QUOTE, ITEM_Q2_QUOTE,  # noqa: E402
                      PAGE_V1, REGION_Q1, REGION_Q2, build_demo)
from app.errors import ApiError  # noqa: E402
from app.identity import locate, normalize, occurrences  # noqa: E402
from app.model import Principal  # noqa: E402

STU = Principal("stu-lin", "student")
REV_A = Principal("rev-a", "reviewer")
REV_B = Principal("rev-b", "reviewer")
LEAD = Principal("lead-c", "lead")
COURSE = Principal("course", "course")
MOCK = Principal("mock-audit", "mock")

Q1_CITE = {"quote": F1_TEXT, "occurrence": 1}
Q2_CITE = {"quote": F1_TEXT, "occurrence": 2}
CITES = [Q1_CITE, Q2_CITE]


def make_page(repo, text=None, citations=None, items=None):
    text = text or PAGE_V1
    sub = submissions.create_submission(repo, STU, "测试提交")
    f1 = submissions.register_formula(repo, STU, sub.id, F1_TEXT, "F1")
    page = submissions.create_page(
        repo, STU, sub.id, "题页", text,
        citations=[{"formula": f1.id, **c} for c in (citations or CITES)],
        items=items or [
            {"id": "q1", "max_score": 10, "quote": ITEM_Q1_QUOTE, "region": REGION_Q1},
            {"id": "q2", "max_score": 10, "quote": ITEM_Q2_QUOTE, "region": REGION_Q2},
        ])
    return sub, f1, page


def revise(repo, sub, f1, page, text, citations=None, note="更正"):
    return submissions.revise_page(
        repo, STU, sub.id, page.id, text,
        [{"formula": f1.id, **c} for c in (citations or CITES)], note)


def review(repo, sub, page, principal, q1=8, q2=7, basis="FAR_eff = FAR_base"):
    return grading.submit_review(repo, principal, sub.id, page.id, 1, [
        {"item": "q1", "score": q1,
         "deductions": [{"points": 10 - q1, "reason": "依据不足",
                         "span": {"quote": "面积修正项的含义"}}],
         "basis": [{"quote": basis}]},
        {"item": "q2", "score": q2,
         "deductions": [{"points": 10 - q2, "reason": "依据不足",
                         "span": {"quote": "建筑面积上限"}}],
         "basis": [{"quote": basis}]},
    ])


def statuses(repo, page, version):
    return {
        item: [r["status"] for r in grading.item_status_for_reviewer(
            repo, LEAD, page.submission_id, page.id, item, version)["reviews"]]
        for item in ("q1", "q2")
    }


def reasons(repo, page, item, version):
    rows = grading.item_status_for_reviewer(
        repo, LEAD, page.submission_id, page.id, item, version)["reviews"]
    return [{r["kind"] for r in row["reasons"]} for row in rows]


class IdentityTest(unittest.TestCase):
    def test_positions_are_codepoints(self):
        text = "😀a中b"                       # 4 个码点；UTF-8 9 字节，UTF-16 5 码元
        span = locate(text, "中")
        self.assertEqual((span.start, span.end), (2, 3))
        self.assertEqual(len(text), 4)

    def test_position_drift_keeps_span_identity(self):
        a = locate("甲方应提交图纸。", "图纸")
        b = locate("前置说明：甲方应提交图纸。", "图纸")
        self.assertNotEqual((a.start, a.end), (b.start, b.end))
        self.assertEqual(a.sid, b.sid)

    def test_occurrence_disambiguates_repeats(self):
        text = normalize(F1_TEXT) + " 与 " + normalize(F1_TEXT)
        hits = occurrences(text, F1_TEXT)
        self.assertEqual(len(hits), 2)
        self.assertNotEqual(hits[0].sid, hits[1].sid)

    def test_alias_is_not_identity(self):
        repo = build_demo()
        sub, _, _ = make_page(repo)
        with self.assertRaises(ApiError) as ctx:
            submissions.register_formula(repo, STU, sub.id, F1_TEXT + "  ", "F9")
        self.assertEqual(ctx.exception.code, "formula_exists")

    def test_empty_formula_rejected(self):
        repo = build_demo()
        sub = submissions.create_submission(repo, STU, "x")
        with self.assertRaises(ApiError):
            submissions.register_formula(repo, STU, sub.id, "   ", "F1")


class FormulaIdentityTest(unittest.TestCase):
    def test_lookalike_formula_gets_distinct_identity(self):
        repo = build_demo()
        sub, f1, _ = make_page(repo)
        f2 = submissions.register_formula(repo, STU, sub.id, F2_TEXT, "F2")
        self.assertNotEqual(f1.id, f2.id)

    def test_shared_formula_across_pages(self):
        repo = build_demo()
        sub, f1, _ = make_page(repo)
        page2 = submissions.create_page(
            repo, STU, sub.id, "第二张题页", "请用 " + F1_TEXT + " 估算。",
            [{"formula": f1.id, "quote": F1_TEXT, "occurrence": 0}],
            [{"id": "r1", "max_score": 5, "quote": "请用"}])
        self.assertEqual(page2.latest.citations[0].fid, f1.id)

    def test_citation_overlap_rejected(self):
        repo = build_demo()
        sub = submissions.create_submission(repo, STU, "x")
        f1 = submissions.register_formula(repo, STU, sub.id, F1_TEXT, "F1")
        with self.assertRaises(ApiError) as ctx:
            submissions.create_page(
                repo, STU, sub.id, "p", PAGE_V1,
                # 第 1 问里的公式引用，与把“公式”两字也圈入的更大引用相交
                [{"formula": f1.id, "quote": F1_TEXT, "occurrence": 1},
                 {"formula": f1.id, "quote": "公式 " + F1_TEXT, "occurrence": 1}],
                [{"id": "q", "max_score": 5, "quote": ITEM_Q1_QUOTE}])
        self.assertEqual(ctx.exception.code, "citation_overlap")


class ReviewAnchorTest(unittest.TestCase):
    def test_review_must_target_latest_version(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        revise(repo, sub, f1, page, PAGE_V1.replace("本题涉及公式", "本题给出公式"))
        with self.assertRaises(ApiError) as ctx:
            grading.submit_review(repo, REV_A, sub.id, page.id, 1, [
                {"item": "q1", "score": 8}])
        self.assertEqual(ctx.exception.code, "stale_version")

    def test_deduction_span_must_exist_in_reviewed_version(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        with self.assertRaises(ApiError) as ctx:
            grading.submit_review(repo, REV_A, sub.id, page.id, 1, [
                {"item": "q1", "score": 8,
                 "deductions": [{"points": 2, "reason": "r",
                                 "span": {"quote": "这句话不存在"}}]}])
        self.assertEqual(ctx.exception.code, "quote_not_found")

    def test_deduction_requires_position_and_reason(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        with self.assertRaises(ApiError) as ctx:
            grading.submit_review(repo, REV_A, sub.id, page.id, 1, [
                {"item": "q1", "score": 8,
                 "deductions": [{"points": 2, "reason": "r"}]}])
        self.assertEqual(ctx.exception.code, "deduction_span_required")

    def test_deduction_sum_bounded_by_max_minus_score(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        with self.assertRaises(ApiError) as ctx:
            grading.submit_review(repo, REV_A, sub.id, page.id, 1, [
                {"item": "q1", "score": 9,
                 "deductions": [{"points": 5, "reason": "r",
                                 "span": {"quote": "面积修正项的含义"}}]}])
        self.assertEqual(ctx.exception.code, "deduction_exceeds_score")

    def test_score_out_of_range(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        with self.assertRaises(ApiError) as ctx:
            grading.submit_review(repo, REV_A, sub.id, page.id, 1, [
                {"item": "q1", "score": 11}])
        self.assertEqual(ctx.exception.code, "score_out_of_range")


class FreezeTest(unittest.TestCase):
    def test_unrelated_edit_keeps_both_items_valid(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A)
        revise(repo, sub, f1, page, PAGE_V1.replace("本题涉及公式", "本题给出公式"))
        self.assertEqual(statuses(repo, page, 2), {"q1": ["valid"], "q2": ["valid"]})

    def test_retarget_one_item_freezes_only_that_item(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        f2 = submissions.register_formula(repo, STU, sub.id, F2_TEXT, "F2")
        review(repo, sub, page, REV_A)
        text = PAGE_V1.replace("第 2 问：请用同一公式 " + F1_TEXT,
                               "第 2 问：请用上述公式 " + F2_TEXT)
        submissions.revise_page(
            repo, STU, sub.id, page.id, text,
            [{"formula": f1.id, **Q1_CITE},
             {"formula": f2.id, "quote": F2_TEXT, "occurrence": 0}], "换公式")
        self.assertEqual(statuses(repo, page, 2), {"q1": ["valid"], "q2": ["frozen"]})
        self.assertEqual(reasons(repo, page, "q2", 2), [{"citation_touched"}])

    def test_edit_inside_basis_text_freezes(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A)      # 依据抄录了 FAR_eff = FAR_base
        new_formula = F1_TEXT.replace("FAR_base", "FAR_net")
        text = PAGE_V1.replace(F1_TEXT, new_formula)
        revise(repo, sub, f1, page, text,
               [{"quote": new_formula, "occurrence": 1},
                {"quote": new_formula, "occurrence": 2}])
        self.assertEqual(statuses(repo, page, 2), {"q1": ["frozen"], "q2": ["frozen"]})
        self.assertIn("text_change", reasons(repo, page, "q1", 2)[0])

    def test_insertion_at_span_edge_does_not_freeze(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A)
        revise(repo, sub, f1, page, "注意：" + PAGE_V1,
               [{"quote": F1_TEXT, "occurrence": i} for i in (1, 2)])
        self.assertEqual(statuses(repo, page, 2), {"q1": ["valid"], "q2": ["valid"]})

    def test_anchor_drift_does_not_freeze(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A)
        # 页眉只推后位置，不动任何字句
        revise(repo, sub, f1, page, "（页眉）\n" + PAGE_V1,
               [{"quote": F1_TEXT, "occurrence": i} for i in (1, 2)])
        self.assertEqual(statuses(repo, page, 2), {"q1": ["valid"], "q2": ["valid"]})

    def test_formula_revision_freezes(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A)
        # 规范化相同（仅空格差异）不算新修订
        with self.assertRaises(ApiError) as ctx:
            submissions.revise_formula(repo, STU, sub.id, f1.id, F1_TEXT + "  ", "空格")
        self.assertEqual(ctx.exception.code, "no_change")
        new_formula = F1_TEXT.replace("k_area)", "k_area/2)")
        f1 = submissions.revise_formula(repo, STU, sub.id, f1.id, new_formula, "修正口径")
        # 修订后题页正文本身没动，但同一位置的引用已指向新修订版：
        # 先验证公式修订、正文不变时评分冻结（version 号变化）
        same_text = submissions.revise_page(
            repo, STU, sub.id, page.id, PAGE_V1,
            [{"formula": f1.id, **Q1_CITE}, {"formula": f1.id, **Q2_CITE}],
            "只更新引用快照")
        self.assertEqual(same_text.no, 2)
        frozen = reasons(repo, page, "q1", 2)[0]
        self.assertIn("formula_revision", frozen)

    def test_other_pages_citation_does_not_freeze(self):
        """同一公式在另一题页的引用被改指，不应冻结本题页的评分。"""
        repo = build_demo()
        sub, f1, page = make_page(repo)
        f2 = submissions.register_formula(repo, STU, sub.id, F2_TEXT, "F2")
        page2 = submissions.create_page(
            repo, STU, sub.id, "另一题页", "另题用 " + F2_TEXT + " 计算。",
            [{"formula": f2.id, "quote": F2_TEXT, "occurrence": 0}],
            [{"id": "r1", "max_score": 5, "quote": "另题用"}])
        review(repo, sub, page, REV_A)
        revise(repo, sub, f1, page, PAGE_V1.replace("本题涉及公式", "本题给出公式"),
               [{"quote": F1_TEXT, "occurrence": i} for i in (1, 2)])
        self.assertEqual(statuses(repo, page, 2), {"q1": ["valid"], "q2": ["valid"]})
        self.assertIsNotNone(page2)


class PublishGateTest(unittest.TestCase):
    def test_single_review_cannot_publish(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A)
        with self.assertRaises(ApiError) as ctx:
            grading.publish(repo, COURSE, sub.id, [{"page": page.id}])
        self.assertEqual(ctx.exception.code, "unsupported_item")
        self.assertEqual(sub.results, {})

    def test_two_reviews_by_same_person_count_as_one(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A)
        grading.submit_review(repo, REV_A, sub.id, page.id, 1, [
            {"item": "q1", "score": 9, "basis": [{"quote": "FAR_eff"}]},
            {"item": "q2", "score": 9, "basis": [{"quote": "FAR_eff"}]}])
        with self.assertRaises(ApiError) as ctx:
            grading.publish(repo, COURSE, sub.id, [{"page": page.id}])
        self.assertEqual(ctx.exception.code, "unsupported_item")

    def test_two_distinct_agreeing_reviews_publish(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A, 8, 7)
        review(repo, sub, page, REV_B, 8, 7)
        pub = grading.publish(repo, COURSE, sub.id, [{"page": page.id}])
        self.assertEqual(len(pub.result_ids), 2)
        for result in sub.results.values():
            self.assertEqual(result.support, "double")

    def test_disagreement_requires_adjudication(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        ra = review(repo, sub, page, REV_A, 8, 7)
        rb = review(repo, sub, page, REV_B, 8, 4)
        with self.assertRaises(ApiError) as ctx:
            grading.publish(repo, COURSE, sub.id, [{"page": page.id}])
        self.assertEqual(ctx.exception.code, "unsupported_item")
        grading.adjudicate(repo, LEAD, sub.id, page.id, "q2", 1, 6,
                           "取中间口径", based_on=[ra.id, rb.id])
        grading.publish(repo, COURSE, sub.id, [{"page": page.id}])
        q2 = [r for r in sub.results.values() if r.item_id == "q2"][0]
        self.assertEqual(q2.score, 6)
        self.assertEqual(q2.support, "adjudicated_conflict")

    def test_batch_is_all_or_nothing(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A, 8, 8)
        review(repo, sub, page, REV_B, 8, 8)
        # 删掉 q2 的第二份评分，制造“q1 可发、q2 仅一份”的混合批次
        for r in sub.reviews.values():
            if r.reviewer_id == "rev-b":
                r.items.pop("q2", None)
        with self.assertRaises(ApiError) as ctx:
            grading.publish(repo, COURSE, sub.id, [{"page": page.id}])
        self.assertEqual(ctx.exception.code, "unsupported_item")
        self.assertEqual(sub.results, {})
        self.assertEqual(sub.publications, [])

    def test_frozen_review_cannot_support_publish(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        f2 = submissions.register_formula(repo, STU, sub.id, F2_TEXT, "F2")
        review(repo, sub, page, REV_A, 8, 8)
        review(repo, sub, page, REV_B, 8, 8)
        text = PAGE_V1.replace("第 2 问：请用同一公式 " + F1_TEXT,
                               "第 2 问：请用上述公式 " + F2_TEXT)
        submissions.revise_page(
            repo, STU, sub.id, page.id, text,
            [{"formula": f1.id, **Q1_CITE},
             {"formula": f2.id, "quote": F2_TEXT, "occurrence": 0}], "换公式")
        with self.assertRaises(ApiError) as ctx:
            grading.publish(repo, COURSE, sub.id, [{"page": page.id, "version": 2}])
        self.assertEqual(ctx.exception.code, "unsupported_item")
        self.assertEqual(sub.results, {})

    def test_explicit_review_must_be_valid(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        ra = review(repo, sub, page, REV_A, 8, 7)
        review(repo, sub, page, REV_B, 8, 7)
        with self.assertRaises(ApiError) as ctx:
            grading.publish(repo, COURSE, sub.id,
                            [{"page": page.id,
                              "items": {"q1": {"reviews": [ra.id]}}}])
        self.assertEqual(ctx.exception.code, "insufficient_reviews")

    def test_adjudication_must_be_version_bound(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        ra = review(repo, sub, page, REV_A, 8, 7)
        review(repo, sub, page, REV_B, 8, 4)
        grading.adjudicate(repo, LEAD, sub.id, page.id, "q2", 1, 6,
                           "x", based_on=[ra.id])
        revise(repo, sub, f1, page, PAGE_V1 + "\n补充：地块 C 同法。")
        # 新版本上仍只有一份 q2 评分，且 v1 的裁决不能挪用
        with self.assertRaises(ApiError) as ctx:
            grading.publish(repo, COURSE, sub.id, [{"page": page.id, "version": 2}])
        self.assertEqual(ctx.exception.code, "unsupported_item")

    def test_adjudication_requires_basis(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        with self.assertRaises(ApiError) as ctx:
            grading.adjudicate(repo, LEAD, sub.id, page.id, "q2", 1, 6, "x",
                               based_on=["RV-9999"])
        self.assertEqual(ctx.exception.code, "unknown_basis_review")


class RecheckTest(unittest.TestCase):
    def _published(self, repo):
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A, 8, 7)
        review(repo, sub, page, REV_B, 8, 7)
        grading.publish(repo, COURSE, sub.id, [{"page": page.id}])
        return sub, f1, page

    def test_revision_opens_recheck_and_preserves_history(self):
        repo = build_demo()
        sub, f1, page = self._published(repo)
        old = {r.item_id: r for r in sub.results.values()}
        revise(repo, sub, f1, page, PAGE_V1.replace("本题涉及公式", "本题给出公式"))
        cases = grading.open_rechecks(repo, COURSE, sub.id, page.id)
        self.assertEqual({c.item_id for c in cases}, {"q1", "q2"})
        for result in old.values():
            self.assertEqual(result.score, 8 if result.item_id == "q1" else 7)
            self.assertIsNone(result.superseded_by)

    def test_republishing_published_item_is_refused(self):
        repo = build_demo()
        sub, f1, page = self._published(repo)
        revise(repo, sub, f1, page, PAGE_V1.replace("本题涉及公式", "本题给出公式"))
        with self.assertRaises(ApiError) as ctx:
            grading.publish(repo, COURSE, sub.id, [{"page": page.id, "version": 2}])
        self.assertEqual(ctx.exception.code, "requires_recheck")

    def test_recheck_needs_explicit_materials(self):
        repo = build_demo()
        sub, f1, page = self._published(repo)
        revise(repo, sub, f1, page, PAGE_V1.replace("本题涉及公式", "本题给出公式"))
        case = grading.open_rechecks(repo, COURSE, sub.id, page.id)[0]
        with self.assertRaises(ApiError) as ctx:
            grading.resolve_recheck(repo, COURSE, sub.id, case.id, 8, "x", {})
        self.assertEqual(ctx.exception.code, "materials_required")
        with self.assertRaises(ApiError) as ctx:
            grading.resolve_recheck(repo, COURSE, sub.id, case.id, 8, "x",
                                    {page.id: 99})
        self.assertEqual(ctx.exception.code, "not_found")
        with self.assertRaises(ApiError) as ctx:
            grading.resolve_recheck(repo, COURSE, sub.id, case.id, 8, "x",
                                    {"PG-9999": 1})
        self.assertEqual(ctx.exception.code, "foreign_material")

    def test_recheck_decision_records_materials_and_support(self):
        repo = build_demo()
        sub, f1, page = self._published(repo)
        revise(repo, sub, f1, page, PAGE_V1.replace("本题涉及公式", "本题给出公式"))
        case = grading.open_rechecks(repo, COURSE, sub.id, page.id)[0]
        out = grading.resolve_recheck(repo, COURSE, sub.id, case.id, 8,
                                      "沿用双评", {page.id: 2})
        self.assertEqual(case.status, "closed")
        self.assertEqual(out["result"].materials, {page.id: 2})
        self.assertEqual(case.decision["materials"], {page.id: 2})
        self.assertEqual(out["result"].support, "recheck_double")
        self.assertEqual(out["result"].supersedes, case.result_id)

    def test_recheck_old_result_kept_and_new_supersedes(self):
        repo = build_demo()
        sub, f1, page = self._published(repo)
        old = grading._current_result(sub, page.id, "q1")
        revise(repo, sub, f1, page, PAGE_V1.replace("本题涉及公式", "本题给出公式"))
        case = [c for c in grading.open_rechecks(repo, COURSE, sub.id, page.id)
                if c.item_id == "q1"][0]
        out = grading.resolve_recheck(repo, COURSE, sub.id, case.id, 9,
                                      "复核后加分", {page.id: 2})
        self.assertEqual(old.score, 8, "历史成绩不被改写")
        self.assertEqual(old.superseded_by, out["result"].id)
        self.assertEqual(out["result"].score, 9)
        self.assertEqual(out["result"].version, 2)

    def test_recheck_without_valid_support_refused(self):
        repo = build_demo()
        sub, f1, page = self._published(repo)
        f2 = submissions.register_formula(repo, STU, sub.id, F2_TEXT, "F2")
        old = {r.item_id: r for r in sub.results.values()}
        text = PAGE_V1.replace("第 2 问：请用同一公式 " + F1_TEXT,
                               "第 2 问：请用上述公式 " + F2_TEXT)
        submissions.revise_page(
            repo, STU, sub.id, page.id, text,
            [{"formula": f1.id, **Q1_CITE},
             {"formula": f2.id, "quote": F2_TEXT, "occurrence": 0}], "换公式")
        cases = {c.item_id: c for c in
                 grading.open_rechecks(repo, COURSE, sub.id, page.id)}
        # q2 的两份旧评分在 v2 上都冻结了，且没有绑定 v2 的裁决
        with self.assertRaises(ApiError) as ctx:
            grading.resolve_recheck(repo, COURSE, sub.id, cases["q2"].id, 7,
                                    "无支撑", {page.id: 2})
        self.assertEqual(ctx.exception.code, "recheck_unsupported")
        # q1 不受影响，可以直接按双评复审
        grading.resolve_recheck(repo, COURSE, sub.id, cases["q1"].id, 8,
                                "q1 不受影响", {page.id: 2})
        self.assertTrue(old["q1"].superseded_by is not None)
        self.assertIsNone(old["q2"].superseded_by)


class VisibilityTest(unittest.TestCase):
    def test_public_view_hides_review_text_and_reviewer(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        ra = grading.submit_review(repo, REV_A, sub.id, page.id, 1, [
            {"item": "q1", "score": 8,
             "deductions": [{"points": 2, "reason": "内部评语",
                             "span": {"quote": "面积修正项的含义"}}],
             "basis": [{"quote": "FAR_eff = FAR_base"}]}])
        grading.submit_review(repo, REV_B, sub.id, page.id, 1, [
            {"item": "q1", "score": 8, "basis": [{"quote": "FAR_eff"}]}])
        grading.publish(repo, COURSE, sub.id,
                        [{"page": page.id, "only": ["q1"]}])
        public = grading.public_result(sub, sub.id, LEAD)
        blob = json.dumps(public, ensure_ascii=False)
        for secret in (ra.reviewer_id, "rev-b", "内部评语",
                       "面积修正项的含义", "FAR_eff = FAR_base", "RV-"):
            self.assertNotIn(secret, blob)
        self.assertIn("q1", blob)

    def test_student_cannot_read_review_text(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        with self.assertRaises(ApiError) as ctx:
            grading.reviewer_view(repo, STU, sub.id, page.id)
        self.assertEqual(ctx.exception.status, 403)

    def test_mock_account_can_read_review_text(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A)
        view = grading.reviewer_view(repo, MOCK, sub.id, page.id)
        self.assertEqual(view["version"], 1)
        self.assertEqual(len(view["reviews"]), 1)
        self.assertTrue(view["citations"])

    def test_public_view_shows_recheck_status_not_review_text(self):
        repo = build_demo()
        sub, f1, page = make_page(repo)
        review(repo, sub, page, REV_A)
        review(repo, sub, page, REV_B)
        grading.publish(repo, COURSE, sub.id, [{"page": page.id}])
        revise(repo, sub, f1, page, PAGE_V1.replace("本题涉及公式", "本题给出公式"))
        grading.open_rechecks(repo, COURSE, sub.id, page.id)
        public = grading.public_result(sub, sub.id, STU)
        self.assertTrue(all(r["recheck"]["open"] for r in public["results"]))
        self.assertTrue(all(r["status"] == "recheck_open" for r in public["results"]))


class HTTPTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = build_demo()
        cls.httpd = serve(cls.repo, "127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def call(self, method, path, body=None, token="tok-stu-lin"):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def _new_scenario(self):
        status, sub = self.call("POST", "/submissions", {"title": "HTTP 端到端"})
        self.assertEqual(status, 201)
        sid = sub["submission"]
        status, f1 = self.call("POST", "/submissions/%s/formulas" % sid,
                               {"text": F1_TEXT, "display": "F1"})
        self.assertEqual(status, 201)
        status, page = self.call("POST", "/submissions/%s/pages" % sid, {
            "title": "题页", "text": PAGE_V1,
            "citations": [
                {"formula": f1["formula"], "quote": F1_TEXT, "occurrence": 1},
                {"formula": f1["formula"], "quote": F1_TEXT, "occurrence": 2}],
            "items": [
                {"id": "q1", "max_score": 10, "quote": ITEM_Q1_QUOTE,
                 "region": REGION_Q1},
                {"id": "q2", "max_score": 10, "quote": ITEM_Q2_QUOTE,
                 "region": REGION_Q2}],
        })
        self.assertEqual(status, 201)
        return sid, f1["formula"], page["page"]

    def test_end_to_end_over_http(self):
        sid, fid, pid = self._new_scenario()
        for token in ("tok-rev-a", "tok-rev-b"):
            status, body = self.call("POST", "/submissions/%s/reviews" % sid, {
                "page": pid, "version": 1,
                "items": [{"item": "q1", "score": 8,
                           "basis": [{"quote": "FAR_eff"}]},
                          {"item": "q2", "score": 7,
                           "basis": [{"quote": "FAR_eff"}]}],
            }, token=token)
            self.assertEqual(status, 201, body)
        status, pub = self.call("POST", "/submissions/%s/publications" % sid,
                                {"items": [{"page": pid}]}, token="tok-course")
        self.assertEqual(status, 201, pub)
        status, public = self.call("GET", "/public/submissions/%s" % sid,
                                   token="tok-mock-audit")
        self.assertEqual(status, 200)
        self.assertEqual(len(public["results"]), 2)

    def test_public_cannot_see_review_text(self):
        sid, fid, pid = self._new_scenario()
        status, _ = self.call("GET",
                              "/submissions/%s/pages/%s/review-text" % (sid, pid),
                              token="tok-stu-lin")
        self.assertEqual(status, 403)
        status, view = self.call(
            "GET", "/submissions/%s/pages/%s/review-text" % (sid, pid),
            token="tok-mock-audit")
        self.assertEqual(status, 200)
        self.assertEqual(view["text"], PAGE_V1)

    def test_unauthorized(self):
        status, body = self.call("GET", "/public/submissions/SUB-0001", token=None)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_student_forbidden_from_reviewing(self):
        sid, fid, pid = self._new_scenario()
        status, _ = self.call("POST", "/submissions/%s/reviews" % sid, {
            "page": pid, "version": 1, "items": [{"item": "q1", "score": 8}]},
            token="tok-stu-lin")
        self.assertEqual(status, 403)

    def test_other_student_cannot_read_submission(self):
        self.repo.add_account("stu-wang", "student", "王同学")
        sid, fid, pid = self._new_scenario()
        status, body = self.call("GET", "/submissions/%s" % sid,
                                 token="tok-stu-wang")
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "forbidden")

    def test_status_query_string_is_parsed(self):
        sid, fid, pid = self._new_scenario()
        for token in ("tok-rev-a", "tok-rev-b"):
            self.call("POST", "/submissions/%s/reviews" % sid, {
                "page": pid, "version": 1,
                "items": [{"item": "q1", "score": 8,
                           "basis": [{"quote": "FAR_eff"}]}]}, token=token)
        status, body = self.call(
            "GET",
            "/submissions/%s/pages/%s/items/q1/status?target_version=1" % (sid, pid),
            token="tok-lead-c")
        self.assertEqual(status, 200)
        self.assertEqual([r["status"] for r in body["reviews"]],
                         ["valid", "valid"])

    def test_bad_target_version(self):
        sid, fid, pid = self._new_scenario()
        status, body = self.call(
            "GET",
            "/submissions/%s/pages/%s/items/q1/status?target_version=abc"
            % (sid, pid), token="tok-lead-c")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "bad_version")

    def test_unknown_route(self):
        status, body = self.call("GET", "/nope", token="tok-course")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "no_route")


if __name__ == "__main__":
    unittest.main()
