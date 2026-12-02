"""交卷对账与送评交接的单元与集成测试（仅标准库 unittest）。

运行：python3 -m unittest tests.test_handover -v

覆盖：来源上传的幂等/冲突/整批退回与只收已结束考位、按最高修订对账、
签到/收卷时间窗口、条码冲突（含缺签到者也阻塞）、交接单冻结与占用、
请求号幂等、签收前依据替换→待撤回、签收后差异→待核查并保留回执、
撤回/退回释放、并发仲裁、重启续办与 HTTP 端到端。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import exam, handover  # noqa: E402
from app.api import serve  # noqa: E402
from app.demo import build_demo  # noqa: E402
from app.errors import ApiError  # noqa: E402
from app.exam_demo import seed_published_student  # noqa: E402
from app.model import Principal  # noqa: E402
from app.persistence import load_repo  # noqa: E402

BASE = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
COURSE = Principal("course", "course")
MON = Principal("mon-a", "reviewer")
COL = Principal("col-a", "reviewer")
RECV = Principal("recv-a", "lead")
OTHER = Principal("other-staff", "reviewer")


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def t(minutes: float, base: datetime = BASE) -> str:
    return iso(base + timedelta(minutes=minutes))


class Clock:
    def __init__(self, at: datetime = BASE):
        self.t = at

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)


class Scenario:
    """三名学员各自确认一个场次的已完成考试，可批量补传来源记录。"""

    def __init__(self, *, students=("s1", "s2", "s3"), desk_same=False,
                 state_path=None, end_minutes=105):
        self.repo = build_demo()
        self.clock = Clock()
        self.repo.clock = self.clock
        if state_path:
            self.repo.state_path = state_path
        for account_id, role in (("mon-a", "reviewer"),
                                 ("col-a", "reviewer"),
                                 ("recv-a", "lead"),
                                 ("other-staff", "reviewer")):
            self.repo.add_account(account_id, role, account_id)
        self.students = {}
        for sid in students:
            self.students[sid] = seed_published_student(self.repo, sid, 9, 9, sid)
        self.round = self._make_round(list(students), desk_same, end_minutes)
        self.confirmations = {}
        self._confirm_all(list(students))

    def _make_round(self, students, desk_same, end_minutes):
        roster = [{"student_id": sid, "requirements": [
            {"submission": self.students[sid][0].id,
             "page": self.students[sid][1].id, "item": item, "min_score": 8}
            for item in ("q1", "q2")]} for sid in students]
        sessions = []
        for i, _sid in enumerate(students):
            sessions.append({
                "start_at": t(60), "end_at": t(end_minutes),
                "desk": "D1" if desk_same else "D%d" % (i + 1),
                "examiner": "E%d" % (i + 1), "label": "S%d" % (i + 1)})
        return exam.create_round(self.repo, COURSE, {
            "title": "交接测试轮", "notice_ttl_seconds": 3600,
            "roster": roster, "sessions": sessions,
            "handover_staff": {
                "monitor_uploader": MON.id,
                "collection_uploader": COL.id,
                "grading_receiver": RECV.id}})

    def _confirm_all(self, students):
        session_ids = [s.id for s in self.round.sessions.values()]
        for sid in students:
            exam.submit_application(self.repo, Principal(sid, "student"),
                                    self.round.id, session_ids)
        batch, _ = exam.run_fill(self.repo, COURSE, self.round.id)
        assert len(batch.allocations) >= len(students), batch.as_dict()
        for alloc in batch.allocations:
            _n, conf, _c = exam.confirm_notice(
                self.repo, Principal(alloc.student_id, "student"),
                alloc.notice_id)
            self.confirmations[alloc.student_id] = conf.id
        # 场次结束后确认记录转 finished。
        self.clock.t = BASE + timedelta(minutes=600)
        exam.reconcile_all(self.repo)

    # ---- 便捷操作 ----
    def monitor(self, rows, principal=None, expect_error=None):
        return self._upload(MON if principal is None else principal,
                            "monitor", rows, expect_error)

    def collection(self, rows, principal=None, expect_error=None):
        return self._upload(COL if principal is None else principal,
                            "collection", rows, expect_error)

    def _upload(self, principal, source, rows, expect_error):
        try:
            return handover.submit_records(
                self.repo, principal, self.round.id,
                {"source": source, "records": rows})
        except ApiError as exc:
            if expect_error is None:
                raise
            assert exc.code == expect_error, (exc.code, exc.details)
            return exc

    def checkin(self, sid, minutes=65.0, revision=1, **extra):
        row = {"confirmation": self.confirmations[sid], "revision": revision,
               "checked_in_at": t(minutes)}
        row.update(extra)
        return row

    def collect(self, sid, barcode, minutes=100.0, revision=1, **extra):
        row = {"confirmation": self.confirmations[sid], "revision": revision,
               "barcode": barcode, "collected_at": t(minutes)}
        row.update(extra)
        return row

    def reconcile(self):
        return handover.reconcile(self.repo, COURSE, self.round.id)

    def row(self, sid):
        cid = self.confirmations[sid]
        return next(r for r in self.reconcile()["rows"]
                    if r["confirmation"] == cid)

    def make_handover(self, sids, request_id="REQ-1", **kw):
        return handover.create_handover(
            self.repo, kw.pop("principal", COURSE), self.round.id,
            {"request_id": request_id,
             "items": [{"confirmation": self.confirmations[s], **kw}
                       for s in sids]})

    def sign(self, ho, principal=RECV):
        return handover.sign_handover(self.repo, principal, ho.id)


# ================================================================ 来源上传


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.sc = Scenario()

    def test_only_round_uploaders_can_upload(self):
        with self.assertRaises(ApiError) as ctx:
            self.sc.monitor([self.sc.checkin("s1")], principal=COL)
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(ApiError) as ctx:
            self.sc.monitor([self.sc.checkin("s1")], principal=COURSE)
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(ApiError) as ctx:
            self.sc.collection([self.sc.collect("s1", "B1", revision=9)],
                               principal=MON)
        self.assertEqual(ctx.exception.status, 403)

    def test_rejects_unknown_confirmation(self):
        with self.assertRaises(ApiError) as ctx:
            self.sc.monitor([{"confirmation": "CFM-9999", "revision": 1,
                              "checked_in_at": t(65)}])
        self.assertEqual(ctx.exception.code, "record_batch_rejected")
        codes = {e["code"] for e in ctx.exception.details["errors"]}
        self.assertIn("confirmation_unknown", codes)

    def test_before_session_end_is_rejected(self):
        sc = Scenario()
        sc.clock.t = BASE + timedelta(minutes=90)  # 场次 [60,105] 未结束
        with self.assertRaises(ApiError) as ctx:
            handover.submit_records(
                sc.repo, MON, sc.round.id,
                {"source": "monitor", "records": [{
                    "confirmation": sc.confirmations["s1"], "revision": 1,
                    "checked_in_at": t(65)}]})
        codes = {e["code"] for e in ctx.exception.details["errors"]}
        self.assertIn("session_not_finished", codes)
        self.assertFalse(sc.repo.exam.records)  # 整批退回不落库

    def test_unfinished_session_blocks_upload(self):
        sc = Scenario()
        sc.clock.t = BASE + timedelta(minutes=90)
        with self.assertRaises(ApiError) as ctx:
            handover.submit_records(
                sc.repo, MON, sc.round.id,
                {"source": "monitor", "records": [{
                    "confirmation": sc.confirmations["s1"], "revision": 1,
                    "checked_in_at": t(65)}]})
        codes = {e["code"] for e in ctx.exception.details["errors"]}
        self.assertIn("session_not_finished", codes)

    def test_cancelled_confirmation_rejected(self):
        sc = Scenario()
        # 直接改确认记录为已撤销：上传应整批退回
        sc.repo.exam.confirmations[sc.confirmations["s1"]].status = exam.CONF_REVOKED
        with self.assertRaises(ApiError) as ctx:
            sc.monitor([sc.checkin("s1")])
        codes = {e["code"] for e in ctx.exception.details["errors"]}
        self.assertIn("confirmation_not_held", codes)

    def test_batch_partial_invalid_rejects_all(self):
        with self.assertRaises(ApiError) as ctx:
            self.sc.monitor([self.sc.checkin("s1"),
                             {"confirmation": self.sc.confirmations["s2"],
                              "revision": 1}])  # 缺签到时间
        self.assertEqual(ctx.exception.code, "record_batch_rejected")
        self.assertFalse(self.sc.repo.exam.records)  # 一整批都没落库

    def test_exact_retry_is_idempotent_and_conflict_rejected(self):
        batch = self.sc.monitor([self.sc.checkin("s1")])
        again = self.sc.monitor([self.sc.checkin("s1")])
        self.assertEqual(again.accepted, [])
        self.assertEqual(again.duplicates, batch.accepted)
        with self.assertRaises(ApiError) as ctx:
            self.sc.monitor([self.sc.checkin("s1", minutes=70)])
        self.assertEqual(ctx.exception.code, "record_batch_rejected")
        codes = {e["code"] for e in ctx.exception.details["errors"]}
        self.assertIn("revision_conflict", codes)
        # 冲突批次不影响已接受记录
        self.assertEqual(len(self.sc.repo.exam.records), 1)

    def test_late_old_revision_kept_but_current_is_highest(self):
        self.sc.monitor([self.sc.checkin("s1", minutes=66, revision=2)])
        self.sc.monitor([self.sc.checkin("s1", minutes=64, revision=1)])
        current = handover.current_records(self.sc.repo, self.sc.round.id)
        rec = current[(self.sc.confirmations["s1"], "monitor")]
        self.assertEqual(rec.revision, 2)
        self.assertEqual(len(self.sc.repo.exam.records), 2)  # 旧修订留档

    def test_uploader_only_sees_own_source(self):
        self.sc.monitor([self.sc.checkin("s1")])
        self.sc.collection([self.sc.collect("s1", "BAG-1")])
        mine = handover.list_records(self.sc.repo, MON, self.sc.round.id)
        self.assertEqual(mine["source"], "monitor")
        self.assertTrue(all(r["source"] == "monitor" for r in mine["records"]))
        with self.assertRaises(ApiError) as ctx:
            handover.list_records(self.sc.repo, MON, self.sc.round.id,
                                  source="collection")
        self.assertEqual(ctx.exception.status, 403)
        everything = handover.list_records(self.sc.repo, COURSE,
                                           self.sc.round.id)
        self.assertEqual({r["source"] for r in everything["records"]},
                         {"monitor", "collection"})


# ================================================================ 对账


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.sc = Scenario()

    def test_missing_sources_block(self):
        row = self.sc.row("s1")
        self.assertFalse(row["ready"])
        self.assertEqual([b["code"] for b in row["blockers"]],
                         ["monitor_missing", "collection_missing"])

    def test_ready_when_both_in_window_and_not_absent(self):
        self.sc.monitor([self.sc.checkin("s1")])
        self.sc.collection([self.sc.collect("s1", "BAG-1")])
        row = self.sc.row("s1")
        self.assertTrue(row["ready"], row)
        self.assertEqual(row["basis"]["monitor"]["revision"], 1)
        self.assertEqual(row["basis"]["collection"]["revision"], 1)

    def test_absent_blocks(self):
        self.sc.monitor([{"confirmation": self.sc.confirmations["s1"],
                          "revision": 1, "absent": True, "reason": "未到"}])
        self.sc.collection([self.sc.collect("s1", "BAG-1")])
        self.assertEqual([b["code"] for b in self.sc.row("s1")["blockers"]],
                         ["absent"])

    def test_time_window_inclusive_and_order(self):
        # 起止时刻本身合法
        self.sc.monitor([self.sc.checkin("s1", minutes=60)])
        self.sc.collection([self.sc.collect("s1", "BAG-1", minutes=105)])
        self.assertTrue(self.sc.row("s1")["ready"])
        # 收卷早于签到
        sc2 = Scenario()
        sc2.monitor([sc2.checkin("s1", minutes=100)])
        sc2.collection([sc2.collect("s1", "BAG-1", minutes=90)])
        self.assertIn("checkin_after_collection",
                      [b["code"] for b in sc2.row("s1")["blockers"]])
        # 越界
        sc3 = Scenario()
        sc3.monitor([sc3.checkin("s1", minutes=59)])
        sc3.collection([sc3.collect("s1", "BAG-1", minutes=106)])
        codes = [b["code"] for b in sc3.row("s1")["blockers"]]
        self.assertIn("checkin_out_of_window", codes)
        self.assertIn("collection_out_of_window", codes)

    def test_retracted_collection_blocks(self):
        self.sc.monitor([self.sc.checkin("s1")])
        self.sc.collection([{"confirmation": self.sc.confirmations["s1"],
                             "revision": 1, "status": "retracted",
                             "reason": "扫描作废"}])
        self.assertEqual([b["code"] for b in self.sc.row("s1")["blockers"]],
                         ["collection_retracted"])

    def test_shared_barcode_blocks_all_even_missing_checkin(self):
        # s1 正常签到；s2 没有签到，但两者现行收卷使用同一条码
        self.sc.monitor([self.sc.checkin("s1")])
        self.sc.collection([self.sc.collect("s1", "BAG-X"),
                            self.sc.collect("s2", "BAG-X")])
        self.assertEqual([b["code"] for b in self.sc.row("s1")["blockers"]],
                         ["barcode_conflict"])
        s2_codes = [b["code"] for b in self.sc.row("s2")["blockers"]]
        self.assertIn("barcode_conflict", s2_codes)
        self.assertIn("monitor_missing", s2_codes)
        # 更正 s2 的条码后两者都恢复
        self.sc.collection([self.sc.collect("s2", "BAG-Y", revision=2)])
        self.assertTrue(self.sc.row("s1")["ready"])

    def test_confirmation_from_other_round_is_wrong_round(self):
        # 同一仓储里再开一轮（同工作人员），把第一轮的确认号传上来
        other = exam.create_round(self.sc.repo, COURSE, {
            "title": "另一轮", "roster": [{"student_id": "s1",
                "requirements": [{"submission": self.sc.students["s1"][0].id,
                                  "page": self.sc.students["s1"][1].id,
                                  "item": "q1", "min_score": 8}]}],
            "sessions": [{"start_at": t(-600), "end_at": t(-540),
                          "desk": "DX", "examiner": "EX"}],
            "handover_staff": {"monitor_uploader": MON.id,
                               "collection_uploader": COL.id,
                               "grading_receiver": RECV.id}})
        with self.assertRaises(ApiError) as ctx:
            handover.submit_records(
                self.sc.repo, MON, other.id,
                {"source": "monitor", "records": [{
                    "confirmation": self.sc.confirmations["s1"],
                    "revision": 1, "checked_in_at": t(65)}]})
        codes = {e["code"] for e in ctx.exception.details["errors"]}
        self.assertIn("confirmation_wrong_round", codes)


# ================================================================ 交接与签收


class HandoverTest(unittest.TestCase):
    def setUp(self):
        self.sc = Scenario()
        self.sc.monitor([self.sc.checkin("s1"), self.sc.checkin("s2")])
        self.sc.collection([self.sc.collect("s1", "BAG-1"),
                            self.sc.collect("s2", "BAG-2")])

    def test_course_only_and_staff_required(self):
        with self.assertRaises(ApiError) as ctx:
            self.sc.make_handover(["s1"], principal=MON)
        self.assertEqual(ctx.exception.status, 403)
        # 未指定工作人员的轮次不能交接
        rnd = exam.create_round(self.sc.repo, COURSE, {
            "title": "无交接人员", "roster": [{"student_id": "s1",
                "requirements": [{"submission": self.sc.students["s1"][0].id,
                                  "page": self.sc.students["s1"][1].id,
                                  "item": "q1", "min_score": 8}]}],
            "sessions": [{"start_at": t(600), "end_at": t(660),
                          "desk": "D9", "examiner": "E9"}]})
        with self.assertRaises(ApiError) as ctx:
            handover.create_handover(self.sc.repo, COURSE, rnd.id,
                                     {"request_id": "R", "items": [
                                         {"confirmation": "x"}]})
        self.assertEqual(ctx.exception.code, "handover_staff_missing")

    def test_blocks_unready_answer(self):
        with self.assertRaises(ApiError) as ctx:
            self.sc.make_handover(["s1", "s3"])
        self.assertEqual(ctx.exception.code, "handover_rejected")
        codes = {e["code"] for e in ctx.exception.details["errors"]}
        self.assertIn("monitor_missing", codes)

    def test_freezes_basis_and_occupies(self):
        ho, created = self.sc.make_handover(["s1", "s2"])
        self.assertTrue(created)
        self.assertEqual(ho.status, handover.HANDOVER_SUBMITTED)
        item = ho.items[0]
        self.assertEqual(item.barcode, "BAG-1")
        self.assertEqual(item.monitor_revision, 1)
        self.assertEqual(item.collection_revision, 1)
        # 被占用的确认号不能再送评
        self.assertFalse(self.sc.row("s1")["ready"])
        self.assertIn("confirmation_in_handover",
                      [b["code"] for b in self.sc.row("s1")["blockers"]])
        # 其他单再用同一确认号/条码冲突
        with self.assertRaises(ApiError) as ctx:
            self.sc.make_handover(["s1"], request_id="REQ-2")
        self.assertEqual(ctx.exception.code, "handover_conflict")

    def test_round_board_shows_handover_progress(self):
        ho, _ = self.sc.make_handover(["s1"])
        board = exam.round_board(self.sc.repo, self.sc.round)
        self.assertEqual(board["handover_staff"]["grading_receiver"], RECV.id)
        self.assertEqual(board["handover_counts"]["submitted"], 1)
        self.assertEqual(board["handovers"][0]["id"], ho.id)
        # 待撤回也计入看板，便于教务处理
        self.sc.monitor([self.sc.checkin("s1", minutes=70, revision=2)])
        board = exam.round_board(self.sc.repo, self.sc.round)
        self.assertEqual(board["handover_counts"]["pending_withdraw"], 1)

    def test_request_id_idempotent_and_conflict(self):
        ho, created = self.sc.make_handover(["s1"], request_id="REQ-A")
        again, created2 = self.sc.make_handover(["s1"], request_id="REQ-A")
        self.assertFalse(created2)
        self.assertEqual(again.id, ho.id)
        with self.assertRaises(ApiError) as ctx:
            self.sc.make_handover(["s2"], request_id="REQ-A")
        self.assertEqual(ctx.exception.code, "request_conflict")
        # 新请求号选同一份已被占用的答卷 → 占用冲突
        with self.assertRaises(ApiError) as ctx:
            self.sc.make_handover(["s1"], request_id="REQ-OCC")
        self.assertEqual(ctx.exception.code, "handover_conflict")
        # 已有单的依据被替换 → 该单转待撤回；同请求号内容已变化 → 请求冲突
        self.sc.monitor([self.sc.checkin("s1", minutes=70, revision=2)])
        self.assertEqual(ho.status, handover.HANDOVER_PENDING_WITHDRAW)
        with self.assertRaises(ApiError) as ctx:
            self.sc.make_handover(["s1"], request_id="REQ-A")
        self.assertEqual(ctx.exception.code, "request_conflict")

    def test_stale_basis_rejected(self):
        self.sc.monitor([self.sc.checkin("s1", minutes=70, revision=2)])
        with self.assertRaises(ApiError) as ctx:
            self.sc.make_handover(["s1"], request_id="REQ-S",
                                  basis={"monitor": 1, "collection": 1})
        self.assertEqual(ctx.exception.code, "handover_rejected")
        codes = {e["code"] for e in ctx.exception.details["errors"]}
        self.assertIn("stale_basis", codes)

    def test_only_receiver_can_sign_whole_order(self):
        ho, _ = self.sc.make_handover(["s1", "s2"])
        for principal in (MON, COL, COURSE, OTHER):
            with self.assertRaises(ApiError) as ctx:
                self.sc.sign(ho, principal=principal)
            self.assertEqual(ctx.exception.status, 403)
        signed, created = self.sc.sign(ho)
        self.assertTrue(created)
        self.assertEqual(signed.status, handover.HANDOVER_SIGNED)
        self.assertIsNotNone(signed.receipt_id)
        # 重试返回同一回执
        again, created2 = self.sc.sign(ho)
        self.assertFalse(created2)
        self.assertEqual(again.receipt_id, signed.receipt_id)

    def test_signer_can_view_only_own_orders(self):
        ho, _ = self.sc.make_handover(["s1"])
        view = handover.handover_view(self.sc.repo, RECV, ho)
        self.assertEqual(view["receiver"], RECV.id)
        with self.assertRaises(ApiError) as ctx:
            handover.handover_view(self.sc.repo, MON, ho)
        self.assertEqual(ctx.exception.status, 403)
        mine = handover.list_handovers(self.sc.repo, RECV, mine=True)
        self.assertEqual([h["id"] for h in mine["handovers"]], [ho.id])
        # 不是接收人的人看不到“我的交接”
        nobody = handover.list_handovers(self.sc.repo, OTHER, mine=True)
        self.assertEqual(nobody["handovers"], [])

    def test_pending_withdraw_when_basis_replaced_before_sign(self):
        ho, _ = self.sc.make_handover(["s1", "s2"])
        # 替换 s1 的收卷修订
        self.sc.collection([self.sc.collect("s1", "BAG-1B", revision=2)])
        self.assertEqual(ho.status, handover.HANDOVER_PENDING_WITHDRAW)
        with self.assertRaises(ApiError) as ctx:
            self.sc.sign(ho)
        self.assertEqual(ctx.exception.code, "handover_pending_withdraw")
        # 即使后来改回原样也要重新交接（粘滞）
        self.sc.collection([self.sc.collect("s1", "BAG-1", revision=3)])
        self.assertEqual(ho.status, handover.HANDOVER_PENDING_WITHDRAW)
        with self.assertRaises(ApiError):
            self.sc.sign(ho)

    def test_pending_withdraw_when_barcode_conflict_before_sign(self):
        ho, _ = self.sc.make_handover(["s1"])
        # s2 的收卷改成与 s1 同条码 → 冲突涉及 s1
        self.sc.collection([self.sc.collect("s2", "BAG-1", revision=2)])
        self.assertEqual(ho.status, handover.HANDOVER_PENDING_WITHDRAW)
        self.assertTrue(any(r["kind"] == "barcode_conflict"
                            for r in ho.pending_withdraw_reasons))

    def test_withdraw_releases_occupancy(self):
        ho, _ = self.sc.make_handover(["s1", "s2"])
        withdrawn = handover.withdraw_handover(self.sc.repo, COURSE, ho.id)
        self.assertEqual(withdrawn.status, handover.HANDOVER_WITHDRAWN)
        self.assertTrue(self.sc.row("s1")["ready"])
        # 撤回后可重新发起
        ho2, created = self.sc.make_handover(["s1"], request_id="REQ-2")
        self.assertTrue(created)
        self.assertNotEqual(ho2.id, ho.id)

    def test_withdraw_signed_not_allowed_return_required(self):
        ho, _ = self.sc.make_handover(["s1"])
        self.sc.sign(ho)
        with self.assertRaises(ApiError) as ctx:
            handover.withdraw_handover(self.sc.repo, COURSE, ho.id)
        self.assertEqual(ctx.exception.code, "handover_signed")
        # 签收后仍占用，不能送评
        self.assertFalse(self.sc.row("s1")["ready"])
        returned = handover.return_handover(self.sc.repo, COURSE, ho.id)
        self.assertEqual(returned.status, handover.HANDOVER_RETURNED)
        self.assertIsNotNone(returned.receipt_id)  # 回执保留
        self.assertTrue(self.sc.row("s1")["ready"])

    def test_post_sign_difference_keeps_receipt_and_flags_check(self):
        ho, _ = self.sc.make_handover(["s1"])
        signed, _ = self.sc.sign(ho)
        receipt = signed.receipt_id
        self.sc.monitor([self.sc.checkin("s1", minutes=68, revision=2)])
        self.assertEqual(ho.status, handover.HANDOVER_SIGNED)
        self.assertTrue(ho.check_required)
        # 重试签收：同一回执，且带核查提示
        again, created = self.sc.sign(ho)
        self.assertFalse(created)
        self.assertEqual(again.receipt_id, receipt)
        self.assertTrue(again.check_required)
        # 直到登记退回才能重新办理
        with self.assertRaises(ApiError):
            self.sc.make_handover(["s1"], request_id="REQ-3")
        handover.return_handover(self.sc.repo, COURSE, ho.id)
        ho2, created2 = self.sc.make_handover(["s1"], request_id="REQ-3")
        self.assertTrue(created2)

    def test_post_sign_barcode_conflict_flags_check(self):
        ho, _ = self.sc.make_handover(["s1"])
        self.sc.sign(ho)
        self.sc.collection([self.sc.collect("s2", "BAG-1", revision=2)])
        self.assertTrue(ho.check_required)
        kinds = {r["kind"] for r in ho.check_reasons}
        self.assertIn("barcode_conflict", kinds)


# ================================================================ 并发


class ConcurrencyTest(unittest.TestCase):
    def test_concurrent_uploads_and_handover_serialize(self):
        sc = Scenario()
        rows = [sc.checkin("s1"), sc.checkin("s2")]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda row: handover.submit_records(
                sc.repo, MON, sc.round.id,
                {"source": "monitor", "records": [row]}), rows * 4))
        current = handover.current_records(sc.repo, sc.round.id)
        self.assertEqual(current[(sc.confirmations["s1"], "monitor")].revision, 1)
        sc.collection([sc.collect("s1", "BAG-1"), sc.collect("s2", "BAG-2")])

        results = []

        def attempt(i):
            try:
                ho, created = sc.make_handover(
                    ["s1"], request_id="REQ-%d" % i, principal=COURSE)
                results.append((created, ho.id))
            except ApiError as exc:
                results.append(("err", exc.code))

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(attempt, range(6)))
        created = [r for r in results if r[0] is True]
        self.assertEqual(len(created), 1)  # 只允许一张单占用同一份答卷
        self.assertTrue(all(r[0] is False or r[1] == "handover_conflict"
                            for r in results if r[0] is not True))

    def test_concurrent_sign_is_single_receipt(self):
        sc = Scenario()
        sc.monitor([sc.checkin("s1")])
        sc.collection([sc.collect("s1", "BAG-1")])
        ho, _ = sc.make_handover(["s1"])

        def attempt(_):
            try:
                signed, created = sc.sign(ho)
                return created, signed.receipt_id
            except ApiError as exc:
                return "err", exc.code

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(attempt, range(6)))
        receipts = {r[1] for r in results if r[0] is not True}
        self.assertEqual(len(receipts), 1)  # 所有人拿到同一回执
        self.assertEqual(sum(1 for r in results if r[0] is True), 1)


# ================================================================ 重启


class RestartTest(unittest.TestCase):
    def test_state_survives_restart(self):
        directory = tempfile.mkdtemp(prefix="handover_restart_")
        path = os.path.join(directory, "state.json")
        sc = Scenario(state_path=path)
        sc.monitor([sc.checkin("s1"), sc.checkin("s2")])
        sc.collection([sc.collect("s1", "BAG-1"), sc.collect("s2", "BAG-2")])
        ho, _ = sc.make_handover(["s1", "s2"], request_id="REQ-R")
        sc.repo.persist()

        repo2 = load_repo(path)
        repo2.clock = sc.clock
        rnd2 = repo2.exam.rounds[sc.round.id]
        self.assertEqual(repo2.exam.records["REC-0001"].source, "monitor")
        self.assertEqual(repo2.exam.handovers[ho.id].request_fingerprint,
                         ho.request_fingerprint)
        # 重启后原样重传同一请求号返回原单
        replay, created = handover.create_handover(
            repo2, COURSE, rnd2.id,
            {"request_id": "REQ-R", "items": [
                {"confirmation": sc.confirmations["s1"]},
                {"confirmation": sc.confirmations["s2"]}]})
        self.assertFalse(created)
        self.assertEqual(replay.id, ho.id)
        # 重启后签收、重试、差异标记都正常
        signed, created = handover.sign_handover(repo2, RECV, ho.id)
        self.assertTrue(created)
        receipt = signed.receipt_id
        handover.submit_records(repo2, MON, rnd2.id, {"source": "monitor", "records": [
            {"confirmation": sc.confirmations["s1"], "revision": 2,
             "checked_in_at": t(70)}]})
        again, _ = handover.sign_handover(repo2, RECV, ho.id)
        self.assertEqual(again.receipt_id, receipt)
        self.assertTrue(again.check_required)
        # 新 id 序列不回退
        self.assertGreaterEqual(repo2.exam.record_seq._n, 4)
        self.assertGreaterEqual(repo2.exam.handover_seq._n, 1)


# ================================================================ HTTP


class HTTPTest(unittest.TestCase):
    def setUp(self):
        self.sc = Scenario()
        self.sc.monitor([self.sc.checkin("s1")])
        self.sc.collection([self.sc.collect("s1", "BAG-1")])
        self.httpd = serve(self.sc.repo, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def call(self, method, path, body=None, token="tok-course"):
        data = json.dumps(body or {}).encode("utf-8") if method != "GET" else None
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path), data=data,
            method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_full_http_flow(self):
        rid = self.sc.round.id
        st, rec = self.call("GET", "/exam/rounds/%s/reconciliation" % rid)
        self.assertEqual(st, 200, rec)
        self.assertEqual(rec["counts"]["ready"], 1)
        row = rec["rows"][0]
        self.assertEqual(row["student"], "s1")

        # 上传员核对来源；token 约定 tok-<id>
        st, mine = self.call("GET", "/exam/rounds/%s/records" % rid,
                             token="tok-mon-a")
        self.assertEqual(st, 200, mine)
        self.assertTrue(all(r["source"] == "monitor" for r in mine["records"]))
        st, denied = self.call("GET", "/exam/rounds/%s/records?source=collection" % rid,
                               token="tok-mon-a")
        self.assertEqual(st, 403)

        st, created = self.call(
            "POST", "/exam/rounds/%s/handovers" % rid,
            {"request_id": "HTTP-1",
             "items": [{"confirmation": self.sc.confirmations["s1"]}]})
        self.assertEqual(st, 201, created)
        hid = created["handover"]
        st, replay = self.call(
            "POST", "/exam/rounds/%s/handovers" % rid,
            {"request_id": "HTTP-1",
             "items": [{"confirmation": self.sc.confirmations["s1"]}]})
        self.assertEqual(st, 200, replay)
        self.assertEqual(replay["handover"], hid)

        # 接收人看自己相关的交接单与签收
        st, my = self.call("GET", "/exam/my/handovers", token="tok-recv-a")
        self.assertEqual(st, 200)
        self.assertEqual([h["id"] for h in my["handovers"]], [hid])
        st, signed = self.call("POST", "/exam/handovers/%s/sign" % hid,
                               {}, token="tok-recv-a")
        self.assertEqual(st, 201, signed)
        receipt = signed["receipt"]["receipt"]
        self.assertEqual(signed["receipt"]["status"], "signed")
        st, again = self.call("POST", "/exam/handovers/%s/sign" % hid,
                              {}, token="tok-recv-a")
        self.assertEqual(st, 200)
        self.assertEqual(again["receipt"]["receipt"], receipt)

        # 非接收人签收 403；教务登记退回
        st, _ = self.call("POST", "/exam/handovers/%s/sign" % hid, {},
                          token="tok-mon-a")
        self.assertEqual(st, 403)
        st, returned = self.call("POST", "/exam/handovers/%s/return" % hid,
                                 {"reason": "材料不全"}, token="tok-course")
        self.assertEqual(st, 200, returned)
        self.assertEqual(returned["status"], "returned")
        st, after = self.call("GET", "/exam/rounds/%s/reconciliation" % rid)
        self.assertTrue(after["rows"][0]["ready"])

    def test_upload_route_errors(self):
        rid = self.sc.round.id
        st, body = self.call(
            "POST", "/exam/rounds/%s/records" % rid,
            {"source": "monitor", "records": [{"confirmation": "CFM-X",
                                               "revision": 1,
                                               "checked_in_at": t(65)}]},
            token="tok-mon-a")
        self.assertEqual(st, 409, body)
        self.assertEqual(body["error"]["code"], "record_batch_rejected")
        st, body = self.call("GET", "/exam/rounds/%s/reconciliation" % rid,
                             token="tok-rev-a")
        self.assertEqual(st, 403)


if __name__ == "__main__":
    unittest.main()
