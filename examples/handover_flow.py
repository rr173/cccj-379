#!/usr/bin/env python3
"""可跑样例：实操考试交卷对账 → 送评交接 → 签收 / 撤回 / 退回。

直接运行（内存里按固定时间线演一遍，结尾落盘并模拟重启续办）：

    python3 examples/handover_flow.py

起 HTTP 服务（载入演示轮次，含一轮“已结束”的交卷演示）：

    python3 examples/handover_flow.py --serve --port 8000
    python3 examples/handover_flow.py --serve --state /tmp/handover.json --reset

每一步都带断言，与规则不符会以非零码退出。零第三方依赖，Python 3.11+。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import exam, handover  # noqa: E402
from app.api import serve as serve_http  # noqa: E402
from app.demo import build_demo  # noqa: E402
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

    def advance(self, **kw):
        self.t += timedelta(**kw)


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def at(minutes: float) -> str:
    return iso(T0 + timedelta(minutes=minutes))


def line(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def show_reconciliation(rec: dict) -> None:
    for row in rec["rows"]:
        state = "可送评" if row["ready"] else "待核查"
        basis = row["basis"]
        mon = basis["monitor"]
        col = basis["collection"]
        print("  %-10s %-8s 监考修订=%s 收卷修订=%s 条码=%s → %s" % (
            row["student"], row["confirmation"],
            mon["revision"] if mon else "-",
            col["revision"] if col else "-",
            (col or {}).get("barcode") or "-", state))
        for blocker in row["blockers"]:
            print("      阻塞：%-28s %s" % (blocker["code"], blocker["message"]))


def run_story() -> int:
    clock = StoryClock()
    repo = build_demo()
    repo.clock = clock
    for account_id, role in (("mon-a", "reviewer"), ("col-a", "reviewer"),
                             ("recv-a", "lead")):
        repo.add_account(account_id, role, account_id)
    mon = Principal("mon-a", "reviewer")
    col = Principal("col-a", "reviewer")
    recv = Principal("recv-a", "lead")

    # ------------------------------------------------------------ 1. 排考与确认
    line("1. 三名学员各确认一个场次；场次结束后确认记录为 finished")
    students = {}
    for sid in ("stu-a", "stu-b", "stu-c"):
        students[sid] = seed_published_student(repo, sid, 9, 9, sid.upper())
    roster = [{"student_id": sid, "requirements": [
        {"submission": students[sid][0].id, "page": students[sid][1].id,
         "item": item, "min_score": 8} for item in ("q1", "q2")]}
        for sid in students]
    sessions = [{"start_at": at(60), "end_at": at(105), "desk": "D%d" % (i + 1),
                 "examiner": "E%d" % (i + 1)} for i in range(3)]
    rnd = exam.create_round(repo, COURSE, {
        "title": "2026 秋 · 实操考试（交接样例）", "notice_ttl_seconds": 3600,
        "roster": roster, "sessions": sessions,
        "handover_staff": {"monitor_uploader": mon.id,
                           "collection_uploader": col.id,
                           "grading_receiver": recv.id}})
    for sid in students:
        exam.submit_application(repo, Principal(sid, "student"), rnd.id,
                                [s.id for s in rnd.sessions.values()])
    batch, _summary = exam.run_fill(repo, COURSE, rnd.id)
    confirmations = {}
    for alloc in batch.allocations:
        _n, conf, _c = exam.confirm_notice(
            repo, Principal(alloc.student_id, "student"), alloc.notice_id)
        confirmations[alloc.student_id] = conf.id
        print("  %-8s 确认号 %s → 场次 %s" % (alloc.student_id, conf.id,
                                              alloc.session_id))
    clock.advance(minutes=200)
    exam.reconcile_all(repo)
    print("  场次已结束，确认记录状态：%s" % sorted({
        c.status for c in repo.exam.confirmations.values()}))

    # ------------------------------------------------------------ 2. 对账初态
    line("2. 还没有任何来源记录：教务对账显示每人都缺监考与收卷")
    rec = handover.reconcile(repo, COURSE, rnd.id)
    show_reconciliation(rec)
    assert not any(row["ready"] for row in rec["rows"])

    # ------------------------------------------------------------ 3. 批量补传
    line("3. 监考上传员批量补传：a/b 签到，c 缺席；整批原子生效")
    b1 = handover.submit_records(repo, mon, rnd.id, {"source": "monitor",
                                                     "records": [
        {"confirmation": confirmations["stu-a"], "revision": 1,
         "checked_in_at": at(65)},
        {"confirmation": confirmations["stu-b"], "revision": 1,
         "checked_in_at": at(66)},
        {"confirmation": confirmations["stu-c"], "revision": 1,
         "absent": True, "reason": "未到场"},
    ]})
    print("  本批落库：%s" % b1.accepted)
    again = handover.submit_records(repo, mon, rnd.id, {"source": "monitor",
                                                        "records": [
        {"confirmation": confirmations["stu-a"], "revision": 1,
         "checked_in_at": at(65)}]})
    print("  原样重传修订 1：accepted=%s duplicates=%s（幂等）"
          % (again.accepted, again.duplicates))
    try:
        handover.submit_records(repo, mon, rnd.id, {"source": "monitor",
                                                    "records": [
            {"confirmation": confirmations["stu-a"], "revision": 1,
             "checked_in_at": at(70)}]})
        raise AssertionError("同一修订号内容不同应整批退回")
    except ApiError as exc:
        print("  同一修订号内容冲突 → %s（整批退回，原记录不变）" % exc.code)

    line("3b. 收卷上传员补传：a 与 b 误用了同一条码；c 正常收卷")
    handover.submit_records(repo, col, rnd.id, {"source": "collection",
                                                "records": [
        {"confirmation": confirmations["stu-a"], "revision": 1,
         "barcode": "BAG-001", "collected_at": at(100)},
        {"confirmation": confirmations["stu-b"], "revision": 1,
         "barcode": "BAG-001", "collected_at": at(100)},
        {"confirmation": confirmations["stu-c"], "revision": 1,
         "barcode": "BAG-003", "collected_at": at(100)},
    ]})
    rec = handover.reconcile(repo, COURSE, rnd.id)
    show_reconciliation(rec)
    codes = {row["student"]: [b["code"] for b in row["blockers"]]
             for row in rec["rows"]}
    assert "barcode_conflict" in codes["stu-a"]  # 即使 b 不涉及签到缺失
    assert "absent" in codes["stu-c"]

    # ------------------------------------------------------------ 4. 更正
    line("4. 收卷员更正 b 的条码（旧修订留档，以最高修订为准）")
    handover.submit_records(repo, col, rnd.id, {"source": "collection",
                                                "records": [
        {"confirmation": confirmations["stu-b"], "revision": 2,
         "barcode": "BAG-002", "collected_at": at(100)}]})
    rec = handover.reconcile(repo, COURSE, rnd.id)
    show_reconciliation(rec)
    ready = {row["student"] for row in rec["rows"] if row["ready"]}
    assert ready == {"stu-a", "stu-b"}
    print("  a、b 可送评；c 因缺席仍需核查。")

    # ------------------------------------------------------------ 5. 发起交接
    line("5. 教务选择 a、b 发起交接；请求号幂等")
    ho, created = handover.create_handover(repo, COURSE, rnd.id, {
        "request_id": "REQ-DEMO-1",
        "items": [{"confirmation": confirmations["stu-a"]},
                  {"confirmation": confirmations["stu-b"]}]})
    print("  交接单 %s（created=%s）状态 %s" % (ho.id, created, ho.status))
    for item in ho.items:
        print("    %-8s 场次 %s 条码 %s 依据 mon#%s / col#%s" % (
            item.student_id, item.session_id, item.barcode,
            item.monitor_revision, item.collection_revision))
    replay, created2 = handover.create_handover(repo, COURSE, rnd.id, {
        "request_id": "REQ-DEMO-1",
        "items": [{"confirmation": confirmations["stu-a"]},
                  {"confirmation": confirmations["stu-b"]}]})
    assert replay.id == ho.id and created2 is False
    print("  原样重传同一请求号 → 返回原单 %s（created=false）" % replay.id)
    rec = handover.reconcile(repo, COURSE, rnd.id)
    print("  被占用的 a/b 现在显示：%s" % [
        [b["code"] for b in row["blockers"]] for row in rec["rows"]
        if row["student"] in ("stu-a", "stu-b")])

    # ------------------------------------------------------------ 6. 签收前差异
    line("6. 签收前 b 的收卷被再次更正 → 整单待撤回（即使改回也要重新交接）")
    handover.submit_records(repo, col, rnd.id, {"source": "collection",
                                                "records": [
        {"confirmation": confirmations["stu-b"], "revision": 3,
         "barcode": "BAG-002", "collected_at": at(101)}]})
    print("  交接单状态：%s；原因：%s" % (
        ho.status, [r["kind"] for r in ho.pending_withdraw_reasons]))
    try:
        handover.sign_handover(repo, recv, ho.id)
        raise AssertionError("待撤回的单不能签收")
    except ApiError as exc:
        print("  接收人签收被拒 → %s" % exc.code)
    handover.withdraw_handover(repo, COURSE, ho.id, "依据变更，重新交接")
    print("  教务撤回：%s；a/b 的占用已释放" % ho.status)

    # ------------------------------------------------------------ 7. 新单与签收
    line("7. 用新请求号重新交接 a、b，接收人整单签收；重试返回原回执")
    ho2, _ = handover.create_handover(repo, COURSE, rnd.id, {
        "request_id": "REQ-DEMO-2",
        "items": [{"confirmation": confirmations["stu-a"]},
                  {"confirmation": confirmations["stu-b"]}]})
    try:
        handover.sign_handover(repo, mon, ho2.id)
        raise AssertionError("非接收人不能签收")
    except ApiError as exc:
        print("  监考上传员尝试签收 → HTTP %d" % exc.status)
    signed, _ = handover.sign_handover(repo, recv, ho2.id)
    print("  签收：%s 回执 %s（%s）" % (signed.status, signed.receipt_id,
                                        signed.signed_at))
    retry, created3 = handover.sign_handover(repo, recv, ho2.id)
    assert retry.receipt_id == signed.receipt_id and not created3
    print("  重试签收：同一回执 %s（created=false）" % retry.receipt_id)

    # ------------------------------------------------------------ 8. 签收后差异
    line("8. 签收后 a 的监考修订被替换 → 保留原回执，标记待核查")
    handover.submit_records(repo, mon, rnd.id, {"source": "monitor", "records": [
        {"confirmation": confirmations["stu-a"], "revision": 2,
         "checked_in_at": at(67)}]})
    print("  交接单状态=%s check_required=%s 原因=%s" % (
        ho2.status, ho2.check_required,
        [r["kind"] for r in ho2.check_reasons]))
    assert ho2.receipt_id == signed.receipt_id
    try:
        handover.create_handover(repo, COURSE, rnd.id, {
            "request_id": "REQ-DEMO-3",
            "items": [{"confirmation": confirmations["stu-a"]}]})
        raise AssertionError("已签收未退回的单仍占用，不能重复送评")
    except ApiError as exc:
        print("  重新送评被拒 → %s" % exc.code)
    handover.return_handover(repo, COURSE, ho2.id, "签到记录更正，退回重办")
    print("  教务登记整单退回：%s；回执 %s 保留" % (ho2.status, ho2.receipt_id))

    # ------------------------------------------------------------ 9. 重启
    line("9. 落盘并模拟重启：未完交接、修订与请求号都继续有效")
    state_dir = tempfile.mkdtemp(prefix="handover_flow_")
    state_path = os.path.join(state_dir, "state.json")
    repo.state_path = state_path
    repo.persist()
    repo2 = load_repo(state_path)
    repo2.clock = clock
    rnd2 = repo2.exam.rounds[rnd.id]
    print("  重启后记录 %d 条，交接单 %d 张，交接批次 %d 个" % (
        len(repo2.exam.records), len(repo2.exam.handovers),
        len(repo2.exam.record_batches)))
    ho3, created4 = handover.create_handover(repo2, COURSE, rnd2.id, {
        "request_id": "REQ-AFTER-RESTART",
        "items": [{"confirmation": confirmations["stu-a"]},
                  {"confirmation": confirmations["stu-b"]}]})
    print("  重启后重新交接：%s（created=%s）" % (ho3.id, created4))
    signed_repo2, _ = handover.sign_handover(repo2, recv, ho3.id)
    print("  重启后签收：%s 回执 %s" % (signed_repo2.status,
                                        signed_repo2.receipt_id))
    replay2, created5 = handover.create_handover(repo2, COURSE, rnd2.id, {
        "request_id": "REQ-AFTER-RESTART",
        "items": [{"confirmation": confirmations["stu-a"]},
                  {"confirmation": confirmations["stu-b"]}]})
    assert replay2.id == ho3.id and not created5
    print("  重启后同请求号重传仍返回原单（created=false）")

    line("10. 最终看板交接计数")
    board = exam.round_board(repo2, rnd2)
    print("  %s" % json.dumps(board["handover_counts"], ensure_ascii=False))
    print("\n样例全部断言通过。快照保留在 %s" % state_path)
    print("可用 `python3 examples/handover_flow.py --serve --state %s` 起服务查看。"
          % state_path)
    return 0


def serve_demo(args) -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    state_path = args.state or os.path.join(root, "data", "exam_handover.json")
    if os.path.exists(state_path) and not args.reset:
        repo = load_repo(state_path)
        print("已从快照恢复：%s" % state_path)
    else:
        repo = build_demo()
        info = build_exam_demo(repo)
        repo.state_path = state_path
        repo.persist()
        h = info["handover"]
        print("已播种演示轮次：%s（未来场次）" % info["round"])
        print("已播种已结束的交卷演示轮：%s《%s》" % (h["round"], h["title"]))
        print("  确认号：%s" % h["confirmations"])
        print("状态快照：%s" % state_path)
    httpd = serve_http(repo, args.host, args.port)
    print("listening on http://%s:%d" % (args.host, args.port), flush=True)
    print("令牌：教务 tok-course；监考上传员 tok-rev-a；收卷上传员 tok-rev-b；"
          "评分组接收人 tok-lead-c")
    print("试试：")
    finished = next((r for r in repo.exam.rounds.values() if r.handover_staff),
                    None)
    if finished is not None:
        print("  curl -s -H 'Authorization: Bearer tok-course' "
              "http://127.0.0.1:%d/exam/rounds/%s/reconciliation"
              % (args.port, finished.id))
    print("  curl -s -H 'Authorization: Bearer tok-lead-c' "
          "http://127.0.0.1:%d/exam/my/handovers" % args.port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="交卷对账与送评交接样例")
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
