#!/usr/bin/env python3
"""可跑样例：线下实操考试轮次从报名候补到确认考位的完整流程。

直接运行（内存里按固定时间线演一遍，结尾还会把状态落盘并“重启”续办）：

    python3 examples/exam_flow.py

起 HTTP 服务（载入多学员演示轮次并持久化到 data/exam_round.json）：

    python3 examples/exam_flow.py --serve --port 8000
    python3 examples/exam_flow.py --serve --state /tmp/exam.json --reset

脚本同时是一份可执行的规格说明：每一步都带断言，任何与规则不符的结果都会
以非零码退出。零第三方依赖，Python 3.11+。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import exam, grading, submissions  # noqa: E402
from app.api import serve as serve_http  # noqa: E402
from app.demo import F1_TEXT, PAGE_V1, build_demo  # noqa: E402
from app.errors import ApiError  # noqa: E402
from app.exam_demo import build_exam_demo, seed_published_student  # noqa: E402
from app.model import Principal  # noqa: E402
from app.persistence import load_repo  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass

COURSE = Principal("course", "course")
T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)


class StoryClock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, minutes=0, seconds=0):
        self.t += timedelta(minutes=minutes, seconds=seconds)


def line(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def show_allocations(summary: dict) -> None:
    for a in summary["allocated"]:
        print("  补位安排：{student:<10} → 场次 {session}（第 {rank} 偏好）"
              " 通知 {notice}".format(
                  student=a["student"], session=a["session"],
                  rank=a["rank"], notice=a["notice"]))
    print("  仍在等待：%s" % (summary["remaining_waiting"] or "（无）"))


def run_story() -> int:
    clock = StoryClock()
    repo = build_demo()
    repo.clock = clock

    # ------------------------------------------------------------ 1. 资格数据
    line("1. 现有点评服务里的已发布成绩（每位学员 q1/q2 双评同分已发布）")
    cast = [
        ("stu-lin", "林同学", 9.0, 9.0, {"q1": 8, "q2": 8}),
        ("stu-wang", "王同学", 8.0, 8.0, {"q1": 8, "q2": 8}),
        ("stu-zhao", "赵同学", 7.0, 9.0, {"q1": 7, "q2": 8}),
        ("stu-chen", "陈同学", 6.0, 7.0, {"q1": 6, "q2": 7}),
        ("stu-liu", "刘同学", 8.0, 5.0, {"q1": 8, "q2": 6}),  # q2 不达标
        ("stu-zhou", "周同学", 8.0, 8.0, {"q1": 8, "q2": 8}),
    ]
    grades: dict[str, tuple] = {}
    for sid, name, q1, q2, _lines in cast:
        sub, page = seed_published_student(repo, sid, q1, q2, name)
        grades[sid] = (sub, page)
        cur = {r.item_id: r.score for r in sub.results.values()
               if r.superseded_by is None}
        print("  %-10s %-4s 当前发布成绩 q1=%g q2=%g" % (sid, name, cur["q1"], cur["q2"]))

    # ------------------------------------------------------------ 2. 开轮
    line("2. 课程组开轮：登记各人必需题项+分数线，以及 4 个场次（TTL=30 分钟）")

    def sess(at_min, dur, desk, examiner, label):
        return {"start_at": (T0 + timedelta(minutes=at_min)).isoformat(),
                "end_at": (T0 + timedelta(minutes=at_min + dur)).isoformat(),
                "desk": desk, "examiner": examiner, "label": label}

    sessions = [
        sess(60, 45, "DESK-1", "EXAM-LI", "S1 10:00-10:45 工位1/李考官"),
        sess(60, 45, "DESK-2", "EXAM-WANG", "S2 10:00-10:45 工位2/王考官"),
        sess(105, 45, "DESK-1", "EXAM-ZHAO", "S3 10:45-11:30 工位1/赵考官（与S1首尾相接）"),
        sess(105, 45, "DESK-3", "EXAM-LI", "S4 10:45-11:30 工位3/李考官（与S1同考官首尾相接）"),
    ]
    roster = []
    for sid, name, _q1, _q2, lines in cast:
        sub, page = grades[sid]
        roster.append({"student_id": sid, "display_name": name,
                       "requirements": [
                           {"submission": sub.id, "page": page.id, "item": item,
                            "min_score": line} for item, line in lines.items()]})
    rnd = exam.create_round(repo, COURSE, {
        "title": "2026 秋 · 建筑设计实操考试（样例轮）",
        "notice_ttl_seconds": 1800,
        "roster": roster, "sessions": sessions})
    S = [s.id for s in rnd.sessions.values()]
    print("  轮次：%s；场次：%s" % (rnd.id, S))
    print("  同工位/同考官的重叠已在建轮时校验通过；首尾相接允许。")

    # 故意演示一次资源冲突被拒
    try:
        exam.create_round(repo, COURSE, {
            "title": "冲突轮", "notice_ttl_seconds": 600,
            "roster": roster[:1],
            "sessions": [sess(60, 60, "DESK-1", "EXAM-X", "重叠场 A"),
                         sess(90, 30, "DESK-1", "EXAM-Y", "重叠场 B")]})
        raise AssertionError("重叠工位应当被拒绝")
    except ApiError as exc:
        print("  重叠场次校验：被拒绝 → %s（%s）" % (exc.code, exc.message))

    # ------------------------------------------------------------ 3. 报名
    line("3. 学员按受理顺序提交偏好；刘同学 q2=5 低于分数线 6，不能报名")
    prefs = {
        "stu-lin": [S[0], S[2]],     # S1, S3
        "stu-wang": [S[0], S[1]],    # S1, S2
        "stu-zhao": [S[0]],          # 只认 S1
        "stu-chen": [S[2], S[3]],    # S3, S4
        "stu-zhou": [S[1], S[0]],    # S2, S1
    }
    apps: dict[str, str] = {}
    for sid, pf in prefs.items():
        app = exam.submit_application(repo, Principal(sid, "student"), rnd.id, pf)
        apps[sid] = app.id
        print("  %-10s 受理序号 %d，偏好 %s → 申请 %s（waiting）"
              % (sid, app.accept_seq, pf, app.id))
    try:
        exam.submit_application(repo, Principal("stu-liu", "student"), rnd.id, [S[0]])
        raise AssertionError("不达标学员不应报名成功")
    except ApiError as exc:
        print("  stu-liu 报名被拒 → %s：%s" % (exc.code, exc.message))

    # ------------------------------------------------------------ 4. 第一次补位
    line("4. 课程组发起第 1 次补位：保留空资源，按层级规则一次安排尽可能多的候补")
    _batch1, summary1 = exam.run_fill(repo, COURSE, rnd.id)
    show_allocations(summary1)
    expected1 = {"stu-lin": S[2], "stu-wang": S[1], "stu-zhao": S[0],
                 "stu-chen": S[3]}
    got1 = {a["student"]: a["session"] for a in summary1["allocated"]}
    assert got1 == expected1, (got1, expected1)
    assert summary1["remaining_waiting"] == [apps["stu-zhou"]]
    print("  规则核对：5 候补 4 场，最多安排 4 人；人数相同时按受理顺序保靠前")
    print("  学员入选名单为 lin/wang/zhao/chen（zhou 虽第 5 位但无法在不挤掉")
    print("  更靠前学员的前提下全部安排，故继续等待）；同名单下优先满足靠前偏好。")

    # ------------------------------------------------------------ 5. 确认 + 幂等
    line("5. 林同学确认通知；对同一通知重试确认返回同一确认记录")
    n_lin = exam.notice_view(repo.exam.notices[
        [a for a in repo.exam.applications.values() if a.student_id == "stu-lin"][-1]
        .current_notice_id])
    _n, conf_lin, created = exam.confirm_notice(
        repo, Principal("stu-lin", "student"), n_lin["id"])
    assert created and conf_lin is not None
    print("  首次确认：通知 %s → 确认记录 %s（%s），占用 %s 至考试结束"
          % (n_lin["id"], conf_lin.id, conf_lin.status, n_lin["session"]))
    _n2, conf_lin2, created2 = exam.confirm_notice(
        repo, Principal("stu-lin", "student"), n_lin["id"])
    assert not created2 and conf_lin2.id == conf_lin.id
    print("  重试确认：created=%s，返回同一确认记录 %s 与当前状态 %s"
          % (created2, conf_lin2.id, conf_lin2.status))

    # ------------------------------------------------------------ 6. 主动取消
    line("6. 王同学在开考前主动取消尚未确认的通知 → 本次申请结束，S2 释放")
    app_wang = repo.exam.applications[apps["stu-wang"]]
    exam.cancel_application(repo, Principal("stu-wang", "student"), app_wang.id)
    print("  王同学申请状态：%s；其通知 %s 置为 cancelled，场次 %s 释放"
          % (app_wang.status, app_wang.current_notice_id, S[1]))

    # ------------------------------------------------------------ 7. TTL 到期
    line("7. 时钟前进 31 分钟：通知 TTL=30 分钟到期，未兑现通知失效并结束申请")
    clock.advance(minutes=31)
    swept = exam.reconcile_all(repo)
    print("  清理结果：过期通知 %s；结束的申请可在看板看到 expired"
          % swept["expired_notices"])
    for sid in ("stu-zhao", "stu-chen"):
        app = [a for a in repo.exam.applications.values()
               if a.round_id == rnd.id and a.student_id == sid][-1]
        print("  %-10s 申请状态 = %s（%s）" % (sid, app.status, app.close_reason))
        assert app.status == exam.APP_EXPIRED

    # ------------------------------------------------------------ 8. 第二次补位
    line("8. 课程组第 2 次补位：释放的 S2/S1/S4 进入剩余资源，周同学获 S2")
    _batch2, summary2 = exam.run_fill(repo, COURSE, rnd.id)
    show_allocations(summary2)
    assert [a["student"] for a in summary2["allocated"]] == ["stu-zhou"]
    n_zhou = summary2["allocated"][0]["notice"]
    _nz, conf_zhou, _ = exam.confirm_notice(
        repo, Principal("stu-zhou", "student"), n_zhou)
    print("  周同学确认 → %s（%s）" % (conf_zhou.id, conf_zhou.status))

    # ------------------------------------------------------------ 9. 成绩变更对账
    line("9. 林同学的题页发更正并开定向复评（走原有成绩接口）→ 资格变更即时终止考位")
    lin_sub, lin_page = grades["stu-lin"]
    f1 = next(iter(lin_sub.formulas.values()))
    text = PAGE_V1.replace("本题涉及公式", "本题给出公式")
    submissions.revise_page(
        repo, Principal("stu-lin", "student"), lin_sub.id, lin_page.id, text,
        [{"formula": f1.id, "quote": F1_TEXT, "occurrence": 1},
         {"formula": f1.id, "quote": F1_TEXT, "occurrence": 2}],
        note="样例：只改开头措辞")
    cases = grading.open_rechecks(repo, COURSE, lin_sub.id, lin_page.id)
    lin_app = [a for a in repo.exam.applications.values()
               if a.round_id == rnd.id and a.student_id == "stu-lin"][-1]
    lin_notice = repo.exam.notices[lin_app.current_notice_id]
    lin_conf = repo.exam.confirmations[lin_notice.confirmation_id]
    print("  开出复评工单：%s" % [c.id for c in cases])
    print("  对账后：林同学申请=%s，通知=%s，确认记录 %s=%s，S3 占用释放"
          % (lin_app.status, lin_notice.status, lin_conf.id, lin_conf.status))
    assert lin_app.status == exam.APP_TERMINATED
    assert lin_conf.status == exam.CONF_REVOKED

    line("9b. 复评维持 9 分并关闭工单 → 林同学重新具备资格；旧通知只能返回已撤销记录")
    for c in cases:
        grading.resolve_recheck(repo, COURSE, lin_sub.id, c.id, 9.0,
                                "开头措辞改动不碰依据，维持 9 分",
                                materials={lin_page.id: 2})
    _old_n, old_conf, old_created = exam.confirm_notice(
        repo, Principal("stu-lin", "student"), lin_notice.id)
    assert old_created is False and old_conf.id == conf_lin.id
    assert old_conf.status == exam.CONF_REVOKED
    print("  重试旧通知 %s：仍返回原确认 %s，状态 %s（不能据此进场）"
          % (lin_notice.id, old_conf.id, old_conf.status))

    line("9c. 林同学重新报名并排队 → 第 3 次补位获 S1 → 新确认记录")
    app_lin2 = exam.submit_application(
        repo, Principal("stu-lin", "student"), rnd.id, [S[0], S[2]])
    print("  新申请 %s，受理序号 %d（重新排队）" % (app_lin2.id, app_lin2.accept_seq))
    _b3, summary3 = exam.run_fill(repo, COURSE, rnd.id)
    show_allocations(summary3)
    assert [a["student"] for a in summary3["allocated"]] == ["stu-lin"]
    n_lin2 = summary3["allocated"][0]["notice"]
    _n, conf_lin2, created3 = exam.confirm_notice(
        repo, Principal("stu-lin", "student"), n_lin2)
    assert created3 and conf_lin2.id != conf_lin.id
    print("  新确认记录 %s（旧记录 %s 保留为历史）" % (conf_lin2.id, conf_lin.id))

    # ------------------------------------------------------------ 10. 重启
    line("10. 持久化整仓并模拟服务重启：从快照加载后继续办理，不重复分配/不复活过期通知")
    state_dir = tempfile.mkdtemp(prefix="exam_flow_")
    state_path = os.path.join(state_dir, "state.json")
    repo.state_path = state_path
    repo.persist()
    print("  快照写入：%s" % state_path)
    repo2 = load_repo(state_path)
    repo2.clock = clock
    board = exam.round_board(repo2, repo2.exam.rounds[rnd.id])
    print("  重启后看板计数：%s" % json.dumps(board["counts"], ensure_ascii=False))
    assert repo2.exam.confirmations[conf_lin2.id].status == exam.CONF_CONFIRMED
    assert repo2.exam.notices[n_lin["id"]].status == exam.NOTICE_REVOKED or \
        repo2.exam.notices[n_lin["id"]].status in ("revoked", "cancelled", "expired")
    # 重启后原有成绩接口照常工作
    public = grading.public_result(
        repo2.submissions[lin_sub.id], lin_sub.id, Principal("course", "course"))
    current_scores = {r["item"]: r["score"] for r in public["results"]
                     if r["status"] == "current"}
    print("  重启后公众成绩视图（当前）：%s" % json.dumps(current_scores, ensure_ascii=False))
    # 序列计数器延续：新轮次/申请 id 不回退
    print("  重启后序列计数：APP=%d NTF=%d CFM=%d（只增不减）" % (
        repo2.exam.app_seq._n, repo2.exam.notice_seq._n,
        repo2.exam.conf_seq._n))
    # 在重启后的仓储上再做一次幂等重试
    _n, c_retry, created_retry = exam.confirm_notice(
        repo2, Principal("stu-zhou", "student"), n_zhou)
    assert not created_retry and c_retry.id == conf_zhou.id
    print("  重启后重试周同学确认：同一记录 %s / %s" % (c_retry.id, c_retry.status))

    # ------------------------------------------------------------ 11. 课程看板
    line("11. 课程组最终排考与候补进展（board）")
    final = exam.round_board(repo, rnd)
    print("  轮次：%s《%s》 通知保留 %d 秒" % (final["id"], final["title"],
                                              final["notice_ttl_seconds"]))
    for row in final["roster_status"]:
        app_st = row["application_status"] or "未报名/被拒"
        elig = "合格" if row["eligibility"]["eligible"] else "不合格"
        print("  %-10s %-6s 资格=%s 申请状态=%s" % (
            row["student"], row["student_name"], elig, app_st))
    print("  确认考位：")
    for c in final["confirmations"]:
        print("    %s  %-10s 场次 %s  状态 %s" % (
            c["id"], c["student"], c["session"], c["status"]))
    print("  补位批次：%d 次" % len(final["fill_batches"]))
    for b in final["fill_batches"]:
        print("    %s @%s 安排 %d 人：%s；剩余等待 %s" % (
            b["id"], b["at"], b["allocated_count"],
            [(a["student"], a["session"]) for a in b["allocated"]],
            b["remaining_waiting"]))
    print("\n样例全部断言通过。")
    print("状态快照保留在 %s（可直接用 `python3 -m app.server --state %s` 起服务查看）"
          % (state_path, state_path))
    return 0


def serve_demo(args) -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    state_path = args.state or os.path.join(root, "data", "exam_round.json")
    if os.path.exists(state_path) and not args.reset:
        repo = load_repo(state_path)
        print("已从快照恢复：%s" % state_path)
    else:
        repo = build_demo()
        info = build_exam_demo(repo)
        repo.state_path = state_path
        repo.persist()
        print("已播种演示轮次 %s：%s" % (info["round"], info["title"]))
        print("报名被拒：%s" % info["rejected"])
        print("首次补位安排：%s" % [(a["student"], a["session"])
                                  for a in info["fill"]["allocated"]])
        print("已自动确认：%s" % [(c["student"], c["confirmation"])
                                for c in info["confirmed"]])
        print("状态快照：%s" % state_path)
    httpd = serve_http(repo, args.host, args.port)
    print("listening on http://%s:%d" % (args.host, args.port), flush=True)
    print("课程组令牌：tok-course；学员令牌：tok-stu-lin / tok-stu-wang / "
          "tok-stu-zhao / tok-stu-chen / tok-stu-zhou / tok-stu-wu / "
          "tok-stu-zheng（tok-stu-liu 资格不达标）")
    print("试试：")
    print("  curl -s -H 'Authorization: Bearer tok-course' "
          "http://127.0.0.1:%d/exam/rounds" % args.port)
    print("  curl -s -H 'Authorization: Bearer tok-course' "
          "http://127.0.0.1:%d/exam/rounds/RND-0001/board" % args.port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="实操排考样例")
    parser.add_argument("--serve", action="store_true", help="启动 HTTP 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--state", default=None, help="服务模式状态快照路径")
    parser.add_argument("--reset", action="store_true", help="忽略既有快照重新播种")
    args = parser.parse_args()
    if args.serve:
        return serve_demo(args)
    return run_story()


if __name__ == "__main__":
    sys.exit(main())
