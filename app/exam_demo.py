"""可运行的实操排考演示数据：多名学员的已发布成绩 + 一个完整轮次。

被 ``python3 -m app.server --demo`` 与 ``examples/exam_flow.py --serve`` 复用。
所有时间都相对“当前时刻”生成，因此任何时候启动都能看到未来场次；
通知时长默认 1 小时，演示期间不会过期。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import exam, grading, submissions
from .demo import (F1_TEXT, ITEM_Q1_QUOTE, ITEM_Q2_QUOTE, PAGE_V1,
                   REGION_Q1, REGION_Q2)
from .model import Principal
from .store import Repository

COURSE = Principal("course", "course")
REV_A = Principal("rev-a", "reviewer")
REV_B = Principal("rev-b", "reviewer")


def seed_published_student(repo: Repository, student_id: str,
                          q1: float = 8.0, q2: float = 7.0,
                          display: str = "") -> tuple:
    """给一名学员造一份双评同分、已发布 q1/q2 的提交。返回 (sub, page)。"""
    if student_id not in repo.accounts:
        repo.add_account(student_id, "student", display or student_id)
    stu = Principal(student_id, "student", display or student_id)
    sub = submissions.create_submission(
        repo, stu, "%s 的建筑设计作业（实操资格）" % (display or student_id))
    f1 = submissions.register_formula(repo, stu, sub.id, F1_TEXT, "F1")
    page = submissions.create_page(
        repo, stu, sub.id, "地块容积率题页", PAGE_V1,
        citations=[
            {"formula": f1.id, "quote": F1_TEXT, "occurrence": 1},
            {"formula": f1.id, "quote": F1_TEXT, "occurrence": 2},
        ],
        items=[
            {"id": "q1", "label": "适用条件", "max_score": 10,
             "quote": ITEM_Q1_QUOTE, "region": REGION_Q1},
            {"id": "q2", "label": "地块 B 估算", "max_score": 10,
             "quote": ITEM_Q2_QUOTE, "region": REGION_Q2},
        ])
    for rev in (REV_A, REV_B):
        grading.submit_review(repo, rev, sub.id, page.id, 1, [
            {"item": "q1", "score": q1,
             "deductions": [{"points": 10 - q1, "reason": "依据不足",
                              "span": {"quote": "面积修正项的含义"}}],
             "basis": [{"quote": "FAR_eff = FAR_base"}]},
            {"item": "q2", "score": q2,
             "deductions": [{"points": 10 - q2, "reason": "依据不足",
                              "span": {"quote": "建筑面积上限"}}],
             "basis": [{"quote": "FAR_eff = FAR_base"}]},
        ], note="演示双评")
    grading.publish(repo, COURSE, sub.id, [{"page": page.id}])
    return sub, page


def _lin_submission(repo: Repository):
    """复用 run_demo 为 stu-lin 造的完整场景；没有则现场种一份。"""
    subs = [s for s in repo.submissions.values() if s.student_id == "stu-lin"]
    if subs:
        sub = sorted(subs, key=lambda s: s.created_at)[0]
        page = next(iter(sub.pages.values()))
        return sub, page
    return seed_published_student(repo, "stu-lin", 8, 7, "林同学")


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def build_exam_demo(repo: Repository, *, with_fill: bool = True,
                    ttl_seconds: int = 3600) -> dict:
    """种入一个 8 人名单、6 场候选场次的轮次；可选立即跑一次补位并确认一席。"""
    lin_sub, lin_page = _lin_submission(repo)

    # 其余学员（liu 的题 2 故意不达标，用于演示报名被拒）。
    seeds = [
        ("stu-wang", "王同学", 9.0, 8.0),
        ("stu-zhao", "赵同学", 7.0, 9.0),
        ("stu-chen", "陈同学", 6.0, 7.0),
        ("stu-liu", "刘同学", 8.0, 5.0),
        ("stu-zhou", "周同学", 8.0, 8.0),
        ("stu-wu", "吴同学", 7.0, 7.0),
        ("stu-zheng", "郑同学", 9.0, 9.0),
    ]
    pages: dict[str, tuple] = {"stu-lin": (lin_sub.id, lin_page.id)}
    for sid, name, q1, q2 in seeds:
        sub, page = seed_published_student(repo, sid, q1, q2, name)
        pages[sid] = (sub.id, page.id)

    base = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(
        minute=0, second=0, microsecond=0)

    def t(minutes: int) -> str:
        return _iso(base + timedelta(minutes=minutes))

    sessions = [
        {"start_at": t(0), "end_at": t(45), "desk": "DESK-1",
         "examiner": "EXAM-LI", "label": "第一场 · 工位1 / 李考官"},
        {"start_at": t(0), "end_at": t(45), "desk": "DESK-2",
         "examiner": "EXAM-WANG", "label": "第二场 · 工位2 / 王考官"},
        {"start_at": t(45), "end_at": t(90), "desk": "DESK-1",
         "examiner": "EXAM-ZHAO", "label": "第三场 · 工位1 / 赵考官（与首场首尾相接）"},
        {"start_at": t(45), "end_at": t(90), "desk": "DESK-3",
         "examiner": "EXAM-LI", "label": "第四场 · 工位3 / 李考官（与首场同考官首尾相接）"},
        {"start_at": t(240), "end_at": t(285), "desk": "DESK-2",
         "examiner": "EXAM-WANG", "label": "第五场 · 工位2 / 王考官"},
        {"start_at": t(300), "end_at": t(345), "desk": "DESK-3",
         "examiner": "EXAM-ZHAO", "label": "第六场 · 工位3 / 赵考官"},
    ]

    def req(sid: str, item: str, line: float):
        sub_id, page_id = pages[sid]
        return {"submission": sub_id, "page": page_id, "item": item,
                "min_score": line}

    roster = [
        {"student_id": "stu-lin", "display_name": "林同学",
         "requirements": [req("stu-lin", "q1", 8), req("stu-lin", "q2", 6)]},
        {"student_id": "stu-wang", "display_name": "王同学",
         "requirements": [req("stu-wang", "q1", 8), req("stu-wang", "q2", 8)]},
        {"student_id": "stu-zhao", "display_name": "赵同学",
         "requirements": [req("stu-zhao", "q1", 7), req("stu-zhao", "q2", 8)]},
        {"student_id": "stu-chen", "display_name": "陈同学",
         "requirements": [req("stu-chen", "q1", 6), req("stu-chen", "q2", 7)]},
        {"student_id": "stu-liu", "display_name": "刘同学",
         "requirements": [req("stu-liu", "q1", 8), req("stu-liu", "q2", 6)]},
        {"student_id": "stu-zhou", "display_name": "周同学",
         "requirements": [req("stu-zhou", "q1", 8), req("stu-zhou", "q2", 8)]},
        {"student_id": "stu-wu", "display_name": "吴同学",
         "requirements": [req("stu-wu", "q1", 7), req("stu-wu", "q2", 7)]},
        {"student_id": "stu-zheng", "display_name": "郑同学",
         "requirements": [req("stu-zheng", "q1", 9), req("stu-zheng", "q2", 9)]},
    ]

    rnd = exam.create_round(repo, COURSE, {
        "title": "2026 秋 · 建筑设计实操考试（演示轮）",
        "notice_ttl_seconds": ttl_seconds,
        "roster": roster, "sessions": sessions,
    })

    # 受理顺序即报名顺序；liu 资格不达标，报名应被拒（样例里保留这次失败记录）。
    # 偏好里的数字是 sessions 数组的 1-based 位置（与建轮提交顺序一致）。
    preference_positions = {
        "stu-lin": [1, 3],
        "stu-wang": [1, 2],
        "stu-zhao": [1],
        "stu-chen": [3, 4],
        "stu-liu": [1, 2],   # 成绩不达标：报名应被拒并记入 rejected
        "stu-zhou": [2, 1],
        "stu-wu": [4],
        "stu-zheng": [6, 5],
    }
    ordered = list(rnd.sessions.values())  # dict 按插入顺序，即 sessions 数组顺序
    id_by_position = {i + 1: s.id for i, s in enumerate(ordered)}
    apps: dict[str, str] = {}
    rejected: list[dict] = []
    for sid, positions in preference_positions.items():
        mapped = [id_by_position[pos] for pos in positions]
        try:
            app = exam.submit_application(
                repo, Principal(sid, "student",
                               repo.accounts[sid].display_name),
                rnd.id, mapped)
            apps[sid] = app.id
        except Exception as exc:  # 演示数据里 liu 必然失败
            rejected.append({"student": sid, "code": getattr(exc, "code",
                                                            type(exc).__name__)})

    fill_summary = None
    confirmed: list[dict] = []
    if with_fill:
        batch, fill_summary = exam.run_fill(repo, COURSE, rnd.id)
        # 让排序最靠前的获通知学员完成确认，使看板同时出现 confirmed/offered/waiting。
        for alloc in batch.allocations[:2]:
            notice, conf, _ = exam.confirm_notice(
                repo, Principal(alloc.student_id, "student"), alloc.notice_id)
            confirmed.append({"student": alloc.student_id,
                              "notice": notice.id,
                              "confirmation": conf.id if conf else None,
                              "session": alloc.session_id})

    return {
        "round": rnd.id,
        "title": rnd.title,
        "state_path": getattr(repo, "state_path", None),
        "session_ids": {k: s.id for k, s in zip(
            ["S1", "S2", "S3", "S4", "S5", "S6"], ordered)},
        "tokens": {sid: "tok-" + sid for sid in
                   ["stu-lin", "stu-wang", "stu-zhao", "stu-chen",
                    "stu-liu", "stu-zhou", "stu-wu", "stu-zheng"]},
        "course_token": "tok-course",
        "applications": apps,
        "rejected": rejected,
        "fill": fill_summary,
        "confirmed": confirmed,
    }
