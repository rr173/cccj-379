"""演示数据：一个完整走通全流程的场景。

学员林同学提交一份建筑设计题页，两题共用同一指数公式 ``FAR_eff``。

时间线
------
1. 登记公式 F1（``FAR_eff = FAR_base * (1 - k_area)``）。
2. 提交题页 v1，两题各引用 F1 一次；F1 的引用文字在题页中出现两次。
3. 评阅员 A、B 对 v1 写评分：
   * A：题 1 依据引用公式行文 ``FAR_eff = FAR_base``；
   * B：题 1 同样 8 分；题 2 与 A 分数不同。
4. 课程组发布 → 题 1 走双评（同分），题 2 因两人不同分，必须裁决。
5. 首席评阅 C 裁决题 2 → 可以发布。
6. 学员只改了题页开头一句与一个错字，发 v2（保留两次公式引用）。
   → 依据没被碰，题 1、题 2 的两份评分都继续有效（题 1 可继续双评）。
7. 学员又登记了一个“长得一样”的公式 F2，并把题 2 的引用改指 F2，发 v3。
   → 题 2 的评分依据引用的是 F1，而同一位置的引用改指了 F2，题 2 的评分冻结。
8. 课程组对题页 v3 只能开定向复评；复评决定明确使用 v3 的题页与 F1 的修订版材料，
   旧成绩保留为历史记录，不被改写。
"""

from __future__ import annotations

from .errors import ApiError
from .model import Principal
from .store import Repository
from . import grading, submissions

F1_TEXT = "FAR_eff = FAR_base * (1 - k_area)"
F2_TEXT = "FAR_eff = FAR_base * (1 - k_floor)"   # 长得很像，但面积口径不同

PAGE_V1 = (
    "本题涉及公式 " + F1_TEXT + " 的适用条件，并比较地块 A 与地块 B。\n"
    "第 1 问：请说明公式 " + F1_TEXT + " 的适用条件，并指出面积修正项的含义。\n"
    "第 2 问：请用同一公式 " + F1_TEXT + " 估算地块 B 的建筑面积上限。"
)

# 题项锚点放在每句末尾，且不包含会在相邻题目中重复出现的字词：换字后仍能稳定定位。
ITEM_Q1_QUOTE = "并指出面积修正项的含义。"
ITEM_Q2_QUOTE = "估算地块 B 的建筑面积上限。"
# 题项正文范围：只有落在本题范围内的公式引用被改动，才冻结本题的评分。
REGION_Q1 = "第 1 问：请说明公式 " + F1_TEXT + " 的适用条件，并指出面积修正项的含义。"
REGION_Q2 = "第 2 问：请用同一公式 " + F1_TEXT + " 估算地块 B 的建筑面积上限。"


def build_demo() -> Repository:
    repo = Repository()
    repo.add_account("stu-lin", "student", "林同学")
    repo.add_account("rev-a", "reviewer", "评阅员 A")
    repo.add_account("rev-b", "reviewer", "评阅员 B")
    repo.add_account("lead-c", "lead", "首席评阅 C")
    repo.add_account("course", "course", "课程组")
    repo.add_account("mock-audit", "mock", "模拟账号（审计）")
    return repo


def run_demo(repo: Repository) -> dict:
    """在给定仓库上跑完整场景，返回关键产物，便于示例与测试复用。"""
    stu = Principal("stu-lin", "student")
    rev_a = Principal("rev-a", "reviewer")
    rev_b = Principal("rev-a".replace("a", "b"), "reviewer")
    lead = Principal("lead-c", "lead")
    course = Principal("course", "course")
    out: dict = {}

    sub = submissions.create_submission(repo, stu, "2026 秋 建筑设计（一）作业点评")
    f1 = submissions.register_formula(repo, stu, sub.id, F1_TEXT, "F1")
    f2 = submissions.register_formula(repo, stu, sub.id, F2_TEXT, "F2")
    out["submission"] = sub.id
    out["f1"], out["f2"] = f1.id, f2.id

    page = submissions.create_page(
        repo, stu, sub.id, "地块容积率题页", PAGE_V1,
        citations=[
            {"formula": f1.id, "quote": F1_TEXT, "occurrence": 2},
            {"formula": f1.id, "quote": F1_TEXT, "occurrence": 0},
        ],
        items=[
            {"id": "q1", "label": "适用条件", "max_score": 10,
             "quote": ITEM_Q1_QUOTE, "region": REGION_Q1},
            {"id": "q2", "label": "地块 B 估算", "max_score": 10,
             "quote": ITEM_Q2_QUOTE, "region": REGION_Q2},
        ])
    out["page"] = page.id

    review_a = grading.submit_review(repo, rev_a, sub.id, page.id, 1, [
        {"item": "q1", "score": 8,
         "deductions": [{"points": 2, "reason": "漏了覆土厚度限制",
                         "span": {"quote": "面积修正项的含义"}}],
         "basis": [{"quote": "FAR_eff = FAR_base"}]},
        {"item": "q2", "score": 7,
         "deductions": [{"points": 3, "reason": "上限未按退线折减",
                         "span": {"quote": "建筑面积上限"}}],
         "basis": [{"quote": "FAR_eff = FAR_base"}]},
    ], note="整体概念清楚")
    review_b = grading.submit_review(repo, rev_b, sub.id, page.id, 1, [
        {"item": "q1", "score": 8,
         "deductions": [{"points": 2, "reason": "面积修正项解释不到位",
                         "span": {"quote": "面积修正项的含义"}}],
         "basis": [{"quote": "FAR_eff = FAR_base"}]},
        {"item": "q2", "score": 5,
         "deductions": [{"points": 5, "reason": "把上限当成计容面积",
                         "span": {"quote": "估算地块 B"}}],
         "basis": [{"quote": "FAR_eff = FAR_base"}]},
    ], note="题 2 结论偏保守")
    out["reviews"] = {"a": review_a.id, "b": review_b.id}

    # 题 1 双评同分可发；题 2 两人不同分且无裁决 → 整批拒绝。
    try:
        grading.publish(repo, course, sub.id, [{"page": page.id, "version": 1}])
        out["first_publish"] = "unexpected_success"
    except ApiError as exc:
        out["first_publish"] = exc.code

    adj = grading.adjudicate(
        repo, lead, sub.id, page.id, "q2", 1, 6.0,
        "两份评分差 2 分；A 的折减口径正确，取 6 分。",
        based_on=[review_a.id, review_b.id])
    out["adjudication"] = adj.id

    pub1 = grading.publish(repo, course, sub.id, [{"page": page.id, "version": 1}])
    out["publication1"] = pub1.id
    out["results_v1"] = {
        item_id: {"score": _result_for(sub, page.id, item_id).score,
                  "support": _result_for(sub, page.id, item_id).support}
        for item_id in ("q1", "q2")
    }

    # v2：只改开头引导句，两处公式引用与两题依据原样保留。
    v2_text = PAGE_V1.replace("本题涉及公式", "本题给出公式")
    v2 = submissions.revise_page(
        repo, stu, sub.id, page.id, v2_text,
        citations=[
            {"formula": f1.id, "quote": F1_TEXT, "occurrence": 0},
            {"formula": f1.id, "quote": F1_TEXT, "occurrence": 2},
        ], note="修正开头引导句的措辞", reason="revision")
    out["v2"] = v2.no
    out["status_v2"] = {
        item: [r["status"] for r in grading.item_status_for_reviewer(
            repo, lead, sub.id, page.id, item, 2)["reviews"]]
        for item in ("q1", "q2")}

    # v3：题 2 的第二次引用改指“长得一样”的 F2。
    v3_text = v2_text.replace(
        "请用同一公式 " + F1_TEXT, "请用上述公式 " + F2_TEXT)
    v3 = submissions.revise_page(
        repo, stu, sub.id, page.id, v3_text,
        citations=[
            {"formula": f1.id, "quote": F1_TEXT, "occurrence": 0},
            {"formula": f1.id, "quote": F1_TEXT, "occurrence": 1},
            {"formula": f2.id, "quote": F2_TEXT, "occurrence": 0},
        ], note="题 2 改用面积口径公式（示例场景）", reason="citation_fix")
    out["v3"] = v3.no
    out["status_v3"] = {
        item: [r["status"] for r in grading.item_status_for_reviewer(
            repo, lead, sub.id, page.id, item, 3)["reviews"]]
        for item in ("q1", "q2")}
    out["v3_reasons"] = {
        item: [x["kind"] for r in grading.item_status_for_reviewer(
            repo, lead, sub.id, page.id, item, 3)["reviews"]
               for x in r["reasons"]]
        for item in ("q1", "q2")}

    # 已发布版本出现改动 → 开定向复评，历史成绩不动。
    cases = grading.open_rechecks(repo, course, sub.id, page.id)
    out["rechecks"] = {c.item_id: c.id for c in cases}
    out["recheck_frozen_evidence"] = {
        c.item_id: [row.get("status") for row in c.frozen_evidence] for c in cases}

    # 题 1 的两份评分在 v3 上仍然有效，可直接按双评复审。
    old_q1 = _result_for(sub, page.id, "q1")
    ok = grading.resolve_recheck(
        repo, course, sub.id, out["rechecks"]["q1"], 8.0,
        "v3 只改了题 2 的引用；题 1 依据未受影响，维持 8 分。",
        materials={page.id: v3.no})
    out["recheck_q1"] = {"result": ok["result"].id,
                         "support": ok["result"].support,
                         "old_preserved": old_q1.superseded_by == ok["result"].id}

    # 题 2 的旧裁决绑在 v1，不能挪用到 v3；先针对 v3 再裁决一次。
    adj_v3 = grading.adjudicate(
        repo, lead, sub.id, page.id, "q2", 3, 6.0,
        "v3 改用面积口径公式；按新口径复核，维持 6 分。",
        based_on=[review_a.id, review_b.id])
    out["adjudication_v3"] = adj_v3.id
    old_q2 = _result_for(sub, page.id, "q2")
    resolved = grading.resolve_recheck(
        repo, course, sub.id, out["rechecks"]["q2"], 6.0,
        "按 v3 面积口径复审；题 2 维持 6 分。",
        materials={page.id: v3.no}, adjudication_id=adj_v3.id)
    out["recheck_q2"] = {"result": resolved["result"].id,
                         "support": resolved["result"].support,
                         "old_preserved": old_q2.superseded_by == resolved["result"].id,
                         "old_score": old_q2.score}
    out["history_preserved"] = (old_q1.score == 8.0 and old_q2.score == 6.0
                                and old_q1.superseded_by is not None
                                and old_q2.superseded_by is not None)
    return out


def _result_for(sub, page_id, item_id):
    for r in sub.results.values():
        if r.page_id == page_id and r.item_id == item_id:
            return r
    return None
