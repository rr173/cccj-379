"""资格证明端到端演示数据：一个专门的排考轮次 + 三名已发布达标成绩的学员。

被 ``python3 -m app.server --cert-demo`` 与 ``examples/cert_flow.py`` 的
校内进程复用。时间相对当前时刻生成，场次始终在未来；成绩走的是现有点评服务
同一套“双评同分 → 批量发布”链路（:func:`app.exam_demo.seed_published_student`），
因此证明受理时冻结的就是真实的已发布成绩记录。

三名学员的剧本分工：
* ``stu-wang`` 王同学：签发 CERT → 复评（分数不变）失效 → 重新申请新证；
* ``stu-lin`` 林同学：登记响应丢失 + 双端重启后的幂等续办；
* ``stu-zhao`` 赵同学：核验台停机期间继续受理、随后开复评产生失效待办，
  通信恢复后与其它待办一起收敛。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import exam
from .demo import F1_TEXT, PAGE_V1
from .exam_demo import seed_published_student
from .model import Principal
from .store import Repository

COURSE = Principal("course", "course")

# 更正题页的正文（驱动脚本通过 HTTP 用学员令牌提交；引用规格按服务端返回的
# 公式 id 与 F1_TEXT 的第 2/3 次出现现场组装，见 examples/cert_flow.py）。
REVISION_TEXT = PAGE_V1.replace("本题涉及公式", "本题给出公式")

CERT_DEMO_TITLE = "2026 秋 · 建筑设计实操资格证明演示轮"

# (student_id, 姓名, q1 分, q2 分, 分数线 q1/q2)
CAST = [
    ("stu-wang", "王同学", 9.0, 8.0, {"q1": 8, "q2": 8}),
    ("stu-lin", "林同学", 9.0, 9.0, {"q1": 8, "q2": 8}),
    ("stu-zhao", "赵同学", 8.0, 8.0, {"q1": 8, "q2": 8}),
]


def revision_citations_for(repo: Repository, student_id: str,
                           submission_id: str) -> list[dict]:
    """返回该学员提交里第一个公式的真实引用规格（供 HTTP 更正题页使用）。"""
    sub = repo.submissions.get(submission_id)
    if sub is None or not sub.formulas:
        raise RuntimeError("演示学员 %s 的提交/公式不存在" % student_id)
    fid = next(iter(sub.formulas))
    return [
        {"formula": fid, "quote": F1_TEXT, "occurrence": 1},
        {"formula": fid, "quote": F1_TEXT, "occurrence": 2},
    ]


def build_cert_demo(repo: Repository) -> dict:
    """播种三名达标学员的已发布成绩与一个含场次的排考轮次，返回关键 id。"""
    students: dict[str, dict] = {}
    roster = []
    for sid, name, q1, q2, lines in CAST:
        sub, page = seed_published_student(repo, sid, q1, q2, name)
        students[sid] = {
            "name": name, "submission": sub.id, "page": page.id,
            "scores": {"q1": q1, "q2": q2}, "lines": lines,
            "token": "tok-" + sid,
            "formula": next(iter(sub.formulas)),
            "revision_text": REVISION_TEXT,
            "revision_citations": revision_citations_for(repo, sid, sub.id),
        }
        roster.append({
            "student_id": sid, "display_name": name,
            "requirements": [
                {"submission": sub.id, "page": page.id, "item": item,
                 "min_score": line}
                for item, line in lines.items()],
        })

    base = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(
        minute=0, second=0, microsecond=0)

    def t(minutes: int) -> str:
        return (base + timedelta(minutes=minutes)).replace(microsecond=0).isoformat()

    sessions = [
        {"start_at": t(0), "end_at": t(45), "desk": "DESK-CERT-1",
         "examiner": "EXAM-CERT-LI", "label": "资格证明演示 · 第一场"},
        {"start_at": t(45), "end_at": t(90), "desk": "DESK-CERT-2",
         "examiner": "EXAM-CERT-WANG", "label": "资格证明演示 · 第二场"},
    ]
    rnd = exam.create_round(repo, COURSE, {
        "title": CERT_DEMO_TITLE,
        "notice_ttl_seconds": 3600,
        "roster": roster,
        "sessions": sessions,
    })
    return {
        "round": rnd.id,
        "title": rnd.title,
        "students": students,
        "course_token": "tok-course",
        "revision_text": REVISION_TEXT,
    }
