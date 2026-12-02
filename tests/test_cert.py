"""资格证明子系统测试（仅标准库 unittest）。

运行：python3 -m unittest tests.test_cert -v
或：  python3 -m unittest discover -s tests -v

覆盖：
* 服务层：申请号幂等/改内容冲突、同轮同生唯一受理、受理资格口径与依据冻结、
  复评开启/成绩替代强制失效（含登记未确认场景）、重新申请新证、学员可见性；
* 核验台账：消息号幂等、证号粘滞、subject_seq 顺序守卫、墓碑、公众投影白名单、
  账本持久化与一致性自检；
* 双真实 HTTP 服务（校内 app.api + 核验台 app.console_server，各占临时端口）：
  签发→同步→学员交付→公众查询→复评失效→重新签发全链路、故障丢响应后的重试；
* 带快照的双端重启续办（一端已写入、另一端未收到回应）；
* 子进程运行 examples/cert_flow.py 端到端演示剧本。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import cert, console as console_mod, grading  # noqa: E402
from app.api import serve as serve_school  # noqa: E402
from app.cert_demo import REVISION_TEXT, build_cert_demo  # noqa: E402
from app.console_server import serve_console  # noqa: E402
from app.demo import build_demo  # noqa: E402
from app.errors import ApiError  # noqa: E402
from app.exam_demo import seed_published_student  # noqa: E402
from app.model import Principal  # noqa: E402
from app.persistence import load_repo  # noqa: E402

COURSE = Principal("course", "course")
CONSOLE_TOKEN = "tok-console-ingest"


# ---------------------------------------------------------------- 测试夹具


def build_repo(state_path=None):
    repo = build_demo()
    info = build_cert_demo(repo)
    if state_path:
        repo.state_path = state_path
        repo.persist()
    return repo, info


def call_http(port, method, path, body=None, token=None, timeout=15):
    url = "http://127.0.0.1:%d%s" % (port, path)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json; charset=utf-8")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8") or "{}")
    except urllib.error.HTTPError as err:
        try:
            payload = json.loads(err.read().decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        return err.code, payload


class DualServers:
    """校内服务 + 核验台两个线程内真实 HTTP 进程，各自独立数据。"""

    def __init__(self, repo, console_state=None, ledger=None, configure=True):
        self.repo = repo
        self.tmp = None
        self.ledger = ledger if ledger is not None else console_mod.ConsoleLedger(
            state_path=console_state)
        self.school_httpd = serve_school(repo, "127.0.0.1", 0)
        self.school_port = self.school_httpd.server_address[1]
        self.console_httpd = serve_console(self.ledger, "127.0.0.1", 0,
                                           CONSOLE_TOKEN)
        self.console_port = self.console_httpd.server_address[1]
        self.school_thread = threading.Thread(
            target=self.school_httpd.serve_forever, daemon=True)
        self.console_thread = threading.Thread(
            target=self.console_httpd.serve_forever, daemon=True)
        self.school_thread.start()
        self.console_thread.start()
        if configure:
            repo.certs.configure("http://127.0.0.1:%d" % self.console_port,
                                  CONSOLE_TOKEN)

    def school(self, method, path, body=None, token="tok-course"):
        return call_http(self.school_port, method, path, body, token)

    def verify(self, method, path, body=None, token=None):
        return call_http(self.console_port, method, path, body, token)

    def arm_drop(self, n=1):
        return self.verify("POST", "/v1/_fault", {"drop_responses": n},
                            token=CONSOLE_TOKEN)

    def stop(self):
        self.school_httpd.shutdown()
        self.console_httpd.shutdown()
        self.school_httpd.server_close()
        self.console_httpd.server_close()
        self.school_thread.join(timeout=5)
        self.console_thread.join(timeout=5)


def apply_cert_service(repo, rid, sid, request_id):
    return cert.apply_cert(
        repo, COURSE,
        {"request_id": request_id, "round_id": rid, "student_id": sid})


# ================================================================ 服务层规则


class CertDomainTest(unittest.TestCase):
    def setUp(self):
        self.repo, self.info = build_repo()
        self.rid = self.info["round"]

    def test_01_apply_freezes_basis_and_allocates_stable_number(self):
        c, created = apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-W1")
        self.assertTrue(created)
        self.assertEqual(c.cert_no, "CERT-0001")
        self.assertEqual(c.stage, cert.ST_REGISTER_PENDING)
        self.assertFalse(c.register_confirmed)
        self.assertEqual(len(c.basis), 2)
        self.assertEqual({b.item_id for b in c.basis}, {"q1", "q2"})
        self.assertEqual([b.result_id for b in c.basis],
                         ["RES-0001", "RES-0002"])
        # 发件箱登记消息与证号同事务落库（内存仓储下直接可见）。
        self.assertEqual(c.register_message_id, "MSG-0001")
        msg = self.repo.certs.outbox["MSG-0001"]
        self.assertEqual(msg.kind, cert.KIND_REGISTER)
        self.assertEqual(msg.body["student_id"], "stu-wang")
        self.assertEqual(msg.body["subject_seq"], 1)

    def test_02_request_id_idempotent_and_content_conflict(self):
        c1, created1 = apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-X")
        self.assertTrue(created1)
        c2, created2 = apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-X")
        self.assertFalse(created2)
        self.assertIs(c2, c1)
        # 同号改学员 → 冲突，且不产生第二张证。
        with self.assertRaises(ApiError) as ctx:
            cert.apply_cert(self.repo, COURSE,
                            {"request_id": "REQ-X", "round_id": self.rid,
                             "student_id": "stu-lin"})
        self.assertEqual(ctx.exception.code, "request_conflict")
        self.assertEqual(len(self.repo.certs.certs), 1)

    def test_03_second_request_for_same_subject_rejected_until_invalid(self):
        apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-W1")
        with self.assertRaises(ApiError) as ctx:
            apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-W2")
        self.assertEqual(ctx.exception.code, "cert_exists")
        # 林同学是另一个主体，可以独立申请。
        c_lin, created = apply_cert_service(self.repo, self.rid, "stu-lin", "REQ-L1")
        self.assertTrue(created)
        self.assertEqual(c_lin.subject_seq, 1)

    def test_04_ineligible_student_rejected(self):
        sub, page = seed_published_student(self.repo, "stu-low", 9.0, 5.0, "刘同学")
        rnd = self.repo.exam.rounds[self.rid]
        rnd.roster["stu-low"] = __import__("app.exam", fromlist=["RosterEntry"]).RosterEntry(
            "stu-low", [
                __import__("app.exam", fromlist=["Requirement"]).Requirement(
                    sub.id, page.id, "q1", 8),
                __import__("app.exam", fromlist=["Requirement"]).Requirement(
                    sub.id, page.id, "q2", 8)])
        with self.assertRaises(ApiError) as ctx:
            apply_cert_service(self.repo, self.rid, "stu-low", "REQ-LOW")
        self.assertEqual(ctx.exception.code, "not_eligible")
        self.assertIn("eligibility", ctx.exception.details)
        self.assertEqual(self.repo.certs.certs, {})

    def test_05_student_view_masks_number_until_console_confirmed(self):
        c, _ = apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-W1")
        view = cert.student_cert_view(c)
        self.assertIsNone(view["cert_no"])
        self.assertFalse(view["delivered"])
        # 模拟核验台确认登记。
        c.register_confirmed = True
        c.stage = cert.ST_REGISTERED
        view2 = cert.student_cert_view(c)
        self.assertEqual(view2["cert_no"], "CERT-0001")
        self.assertEqual(view2["status"], "valid")
        # 学员只能取自己的。
        mine = cert.my_certs(self.repo, Principal("stu-lin", "student"))
        self.assertEqual(mine["certs"], [])

    def test_06_recheck_open_forces_invalidation_even_before_register_ack(self):
        c, _ = apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-W1")
        # 登记尚未确认（stage=register_pending）时，王同学题页更正并开复评。
        wang = self.info["students"]["stu-wang"]
        sub_id, page_id = wang["submission"], wang["page"]
        from app.cert_demo import REVISION_TEXT, revision_citations_for
        from app import submissions
        stu = Principal("stu-wang", "student", "王同学")
        submissions.revise_page(
            self.repo, stu, sub_id, page_id, REVISION_TEXT,
            revision_citations_for(self.repo, "stu-wang", sub_id),
            note="测试更正")
        cases = grading.open_rechecks(
            self.repo, COURSE, sub_id, page_id)
        self.assertEqual(len(cases), 2)
        # 证明被强制失效：阶段 invalid_pending + 一条失效消息。
        self.assertEqual(c.stage, cert.ST_INVALID_PENDING)
        self.assertEqual(c.invalid_reason, "recheck_opened")
        self.assertTrue(c.invalidate_message_id)
        inv_msg = self.repo.certs.outbox[c.invalidate_message_id]
        self.assertEqual(inv_msg.kind, cert.KIND_INVALIDATE)
        self.assertEqual(inv_msg.body["cert_no"], c.cert_no)
        # 登记消息仍排在前面（FIFO 顺序由消息 id 保证）。
        self.assertLess(c.register_message_id, c.invalidate_message_id)
        # 已有失效事由后，新申请号不再被 cert_exists 拦；但复评进行中资格不满足。
        with self.assertRaises(ApiError) as ctx:
            apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-W2")
        self.assertEqual(ctx.exception.code, "not_eligible")

    def test_07_superseded_basis_also_triggers_invalidation(self):
        c, _ = apply_cert_service(self.repo, self.rid, "stu-zhao", "REQ-Z1")
        basis_result = self.repo.submissions[c.basis[0].submission_id].results[
            c.basis[0].result_id]
        basis_result.superseded_by = "RES-9999"  # 模拟被新结果替代
        out = cert.reconcile_basis(self.repo)
        self.assertEqual(len(out["invalidated"]), 1)
        self.assertEqual(c.invalid_reason, "result_superseded")

    def test_08_reapply_after_recheck_resolved_with_same_score(self):
        c1, _ = apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-W1")
        wang = self.info["students"]["stu-wang"]
        sub_id, page_id = wang["submission"], wang["page"]
        from app.cert_demo import REVISION_TEXT, revision_citations_for
        from app import submissions
        submissions.revise_page(
            self.repo, Principal("stu-wang", "student"), sub_id, page_id,
            REVISION_TEXT, revision_citations_for(self.repo, "stu-wang", sub_id),
            note="更正")
        cases = grading.open_rechecks(self.repo, COURSE, sub_id, page_id)
        scores = {"q1": 9.0, "q2": 8.0}
        for case in cases:
            grading.resolve_recheck(
                self.repo, COURSE, sub_id, case.id,
                scores[case.item_id], "维持原分", materials={page_id: 2})
        # 旧证保持失效事由；重新申请成功并拿到新序号/新证号。
        c2, created = apply_cert_service(self.repo, self.rid, "stu-wang", "REQ-W2")
        self.assertTrue(created)
        self.assertEqual(c2.cert_no, "CERT-0002")
        self.assertEqual(c2.subject_seq, 2)
        self.assertTrue(c1.invalid_reason)
        self.assertNotEqual(c1.cert_no, c2.cert_no)


# ================================================================ 核验台账规则


class ConsoleLedgerTest(unittest.TestCase):
    def setUp(self):
        self.ledger = console_mod.ConsoleLedger()
        self.reg_body = {
            "message_id": "MSG-1", "kind": "register", "cert_no": "CERT-0001",
            "request_id": "REQ-1", "round_id": "RND-1", "round_title": "轮次",
            "student_id": "stu-wang", "subject_seq": 1,
            "issued_at": "2026-12-02T10:00:00+00:00"}

    def test_01_register_and_public_projection_whitelist(self):
        status, resp = self.ledger.register(dict(self.reg_body))
        self.assertEqual(status, 201)
        view = self.ledger.public_view("CERT-0001")
        self.assertEqual(set(view.keys()),
                         {"cert_no", "status", "round", "issued_at"})
        self.assertEqual(view["status"], "valid")
        self.assertEqual(view["round"], {"id": "RND-1", "title": "轮次"})
        with self.assertRaises(ApiError) as ctx:
            self.ledger.public_view("CERT-NOPE")
        self.assertEqual(ctx.exception.code, "cert_not_found")

    def test_02_message_replay_and_content_conflict(self):
        s1, r1 = self.ledger.register(dict(self.reg_body))
        s2, r2 = self.ledger.register(dict(self.reg_body))
        self.assertEqual((s1, r1["created"]), (201, True))
        self.assertEqual((s2, r2["created"]), (201, True))  # 首次响应状态原样重放
        changed = dict(self.reg_body, cert_no="CERT-OTHER")
        with self.assertRaises(ApiError) as ctx:
            self.ledger.register(changed)
        self.assertEqual(ctx.exception.code, "message_conflict")

    def test_03_invalidation_sticky_and_registration_cannot_revive(self):
        self.ledger.register(dict(self.reg_body))
        s, resp = self.ledger.invalidate({
            "message_id": "MSG-2", "cert_no": "CERT-0001",
            "reason": "recheck_opened", "at": "2026-12-02T11:00:00+00:00"})
        self.assertEqual(s, 200)
        self.assertEqual(resp["status"], "invalid")
        # 失效重试（同消息号）幂等。
        s2, r2 = self.ledger.invalidate({
            "message_id": "MSG-2", "cert_no": "CERT-0001",
            "reason": "recheck_opened", "at": "2026-12-02T11:00:00+00:00"})
        self.assertEqual(s2, 200)
        self.assertEqual(r2["status"], "invalid")
        # 早先签发换一个新消息号再来：不得复活。
        revive = dict(self.reg_body, message_id="MSG-3")
        s3, r3 = self.ledger.register(revive)
        self.assertEqual(s3, 200)
        self.assertEqual(r3["status"], "invalid")
        self.assertFalse(r3["created"])
        self.assertEqual(self.ledger.public_view("CERT-0001")["status"], "invalid")

    def test_04_stale_sequence_cannot_bump_newer_cert(self):
        self.ledger.register(dict(self.reg_body))  # CERT-0001 seq1 valid
        newer = dict(self.reg_body, message_id="MSG-4", cert_no="CERT-0002",
                     request_id="REQ-2", subject_seq=2,
                     issued_at="2026-12-02T12:00:00+00:00")
        # 新证登记时旧证在本台仍 valid 且未收到失效 → 顺序守卫拒绝。
        with self.assertRaises(ApiError) as ctx:
            self.ledger.register(dict(newer))
        self.assertEqual(ctx.exception.code, "prior_cert_still_valid")
        # 旧证失效后，新证按序登记成功。
        self.ledger.invalidate({"message_id": "MSG-5", "cert_no": "CERT-0001",
                                "reason": "superseded"})
        s, resp = self.ledger.register(dict(newer))
        self.assertEqual(s, 201, resp)
        # 更旧序号的“早先签发”以全新证号迟到 → stale_registration，不能顶掉新证。
        stale = dict(self.reg_body, message_id="MSG-6", cert_no="CERT-OLD",
                     request_id="REQ-OLD")
        with self.assertRaises(ApiError) as ctx2:
            self.ledger.register(stale)
        self.assertEqual(ctx2.exception.code, "stale_registration")
        self.assertNotIn("CERT-OLD", self.ledger.certs)
        self.assertEqual(self.ledger.public_view("CERT-0002")["status"], "valid")
        self.assertEqual(self.ledger.consistency_check(), [])

    def test_05_invalidation_before_registration_uses_tombstone(self):
        self.ledger.invalidate({"message_id": "MSG-I", "cert_no": "CERT-0009",
                                "reason": "recheck_opened"})
        body = dict(self.reg_body, message_id="MSG-R", cert_no="CERT-0009",
                    request_id="REQ-9")
        s, resp = self.ledger.register(body)
        self.assertEqual(s, 201)
        self.assertEqual(resp["status"], "invalid")  # 登记落地即 born-invalid
        self.assertEqual(self.ledger.public_view("CERT-0009")["status"], "invalid")

    def test_06_persistence_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "console.json")
            led = console_mod.ConsoleLedger(path)
            led.register(dict(self.reg_body))
            led.invalidate({"message_id": "MSG-2", "cert_no": "CERT-0001",
                            "reason": "recheck_opened"})
            led.save()
            reloaded = console_mod.ConsoleLedger.load(path)
            self.assertEqual(set(reloaded.certs), {"CERT-0001"})
            self.assertEqual(reloaded.certs["CERT-0001"].status, "invalid")
            self.assertIn("MSG-1", reloaded.messages)
            # 重放仍返回首次结果。
            s, r = reloaded.register(dict(self.reg_body))
            self.assertEqual(s, 201)
            self.assertTrue(r["created"])


# ================================================================ 双 HTTP 端到端


class CertHTTPFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.school_state = os.path.join(self.tmp.name, "school.json")
        self.console_state = os.path.join(self.tmp.name, "console.json")
        self.repo, self.info = build_repo(state_path=self.school_state)
        self.rid = self.info["round"]
        self.srv = DualServers(self.repo, console_state=self.console_state)

    def tearDown(self):
        self.srv.stop()
        self.tmp.cleanup()

    def _apply(self, sid, req):
        return self.srv.school("POST", "/certs/applications",
                               {"request_id": req, "round_id": self.rid,
                                "student_id": sid})

    def test_01_full_issuance_query_and_permissions_over_http(self):
        # 无令牌 401；学员不能申请。
        st, _ = call_http(self.srv.school_port, "GET", "/certs/my")
        self.assertEqual(st, 401)
        st, body = self._apply("stu-wang", "REQ-W1")
        self.assertEqual(st, 201, body)
        c1 = body["cert"]["cert_no"]
        # 确认前学员看不到号。
        st, my = self.srv.school("GET", "/certs/my", token="tok-stu-wang")
        self.assertEqual(my["certs"][0]["cert_no"], None)
        # 同步登记。
        st, sync = self.srv.school("POST", "/certs/sync", {})
        self.assertEqual(st, 200, sync)
        self.assertEqual([p["cert_no"] for p in sync["processed"]], [c1])
        # 学员交付 + 公众查询。
        st, my = self.srv.school("GET", "/certs/my", token="tok-stu-wang")
        self.assertEqual(my["certs"][0]["cert_no"], c1)
        st, pub = self.srv.verify("GET", "/v1/certs/%s" % c1)
        self.assertEqual(st, 200)
        self.assertEqual(pub["status"], "valid")
        self.assertEqual(set(pub), {"cert_no", "status", "round", "issued_at"})
        # 权限：学员看看板/同步/明细均 403。
        self.assertEqual(self.srv.school("GET", "/certs/board",
                                         token="tok-stu-wang")[0], 403)
        self.assertEqual(self.srv.school("POST", "/certs/sync", {},
                                          token="tok-stu-wang")[0], 403)
        self.assertEqual(self.srv.school("GET", "/certs/%s" % c1,
                                         token="tok-stu-wang")[0], 403)
        # 核验台写入需要令牌。
        st, _ = self.srv.verify("POST", "/v1/registrations", {}, token="bad")
        self.assertEqual(st, 401)

    def test_02_recheck_invalidation_and_reissue_over_http(self):
        st, body = self._apply("stu-wang", "REQ-W1")
        c1 = body["cert"]["cert_no"]
        self.srv.school("POST", "/certs/sync", {})
        wang = self.info["students"]["stu-wang"]
        # 学员发 v2 更正（经 HTTP，带真实公式引用）。
        st, subv = self.srv.school("GET", "/submissions/%s" % wang["submission"],
                                   token="tok-stu-wang")
        fid = subv["formulas"][0]["id"]
        cites = [{"formula": fid, "quote": "FAR_eff = FAR_base * (1 - k_area)",
                  "occurrence": 1},
                 {"formula": fid, "quote": "FAR_eff = FAR_base * (1 - k_area)",
                  "occurrence": 2}]
        st, rev = self.srv.school(
            "POST", "/submissions/%s/pages/%s/revisions"
            % (wang["submission"], wang["page"]),
            {"text": REVISION_TEXT, "citations": cites, "note": "测试更正"},
            token="tok-stu-wang")
        self.assertEqual(st, 201, rev)
        st, rc = self.srv.school(
            "POST", "/submissions/%s/rechecks" % wang["submission"],
            {"page": wang["page"]})
        self.assertEqual(st, 201, rc)
        # 看板已出现失效待办（尚未同步）。
        st, board = self.srv.school("GET", "/certs/board")
        cw = next(c for c in board["certs"] if c["cert_no"] == c1)
        self.assertEqual(cw["stage"], "invalid_pending")
        self.assertTrue(any(t["cert_no"] == c1 for t in board["todos"]))
        # 同步失效 → 公众 invalid。
        st, sync = self.srv.school("POST", "/certs/sync", {})
        self.assertEqual(st, 200, sync)
        self.assertEqual(sync["processed"][0]["kind"], "invalidate")
        st, pub = self.srv.verify("GET", "/v1/certs/%s" % c1)
        self.assertEqual(pub["status"], "invalid")
        # 复评维持原分关闭 → 重新申请新证。
        scores = {"q1": 9.0, "q2": 8.0}
        for case in rc["rechecks"]:
            st, dec = self.srv.school(
                "POST",
                "/submissions/%s/rechecks/%s/decision"
                % (wang["submission"], case["id"]),
                {"score": scores[case["item"]], "note": "维持",
                 "materials": {wang["page"]: 2}})
            self.assertEqual(st, 200, dec)
        st, body2 = self._apply("stu-wang", "REQ-W2")
        self.assertEqual(st, 201, body2)
        c2 = body2["cert"]["cert_no"]
        self.assertEqual(c2, "CERT-0002")
        self.srv.school("POST", "/certs/sync", {})
        self.assertEqual(self.srv.verify("GET", "/v1/certs/%s" % c2)[1]["status"],
                         "valid")
        self.assertEqual(self.srv.verify("GET", "/v1/certs/%s" % c1)[1]["status"],
                         "invalid")
        st, ledger = self.srv.verify("GET", "/v1/ledger", token=CONSOLE_TOKEN)
        wang_group = ledger["subjects"]["%s|stu-wang" % self.rid]
        self.assertEqual([x["cert_no"] for x in wang_group
                          if x["status"] == "valid"], [c2])
        self.assertEqual(ledger and self.srv.ledger.consistency_check(), [])

    def test_03_response_lost_then_retry_is_idempotent(self):
        # 故障：下一条登记请求在核验台落盘后丢弃响应。
        st, f = self.srv.arm_drop(1)
        self.assertEqual(st, 200, f)
        st, body = self._apply("stu-lin", "REQ-L1")
        self.assertEqual(st, 201, body)
        cl = body["cert"]["cert_no"]
        st, sync = self.srv.school("POST", "/certs/sync", {})
        self.assertEqual(st, 200, sync)
        self.assertEqual(sync["processed"], [])
        self.assertEqual(len(sync["failed"]), 1)
        self.assertEqual(sync["pending"], 1)
        # 核验台其实已经写入。
        st, pub = self.srv.verify("GET", "/v1/certs/%s" % cl)
        self.assertEqual((st, pub["status"]), (200, "valid"), pub)
        # 学员仍看不到号。
        st, my = self.srv.school("GET", "/certs/my", token="tok-stu-lin")
        self.assertIsNone(my["certs"][0]["cert_no"])
        # 故障配额已消费；再次同步走消息号幂等重放 → 确认。
        st, sync2 = self.srv.school("POST", "/certs/sync", {})
        self.assertEqual(st, 200, sync2)
        self.assertEqual(len(sync2["processed"]), 1, sync2)
        self.assertEqual(sync2["processed"][0]["cert_no"], cl)
        self.assertEqual(sync2["pending"], 0)
        st, my = self.srv.school("GET", "/certs/my", token="tok-stu-lin")
        self.assertEqual(my["certs"][0]["cert_no"], cl)
        # 核验台只有一张该证、一条消息记录（重放不重复入账）。
        self.assertEqual(len(self.srv.ledger.certs), 1)
        mid = self.repo.certs.certs[cl].register_message_id
        self.assertIn(mid, self.srv.ledger.messages)

    def test_04_concurrent_same_request_id_single_cert(self):
        import concurrent.futures
        def fire(_):
            return self._apply("stu-zhao", "REQ-Z-CONC")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(fire, range(8)))
        statuses = {st for st, _ in results}
        self.assertTrue(statuses <= {200, 201}, results)
        self.assertEqual(len(self.repo.certs.certs), 1)
        self.assertEqual(len(self.repo.certs.by_request), 1)


# ================================================================ 双端重启续办


class RestartContinuationTest(unittest.TestCase):
    def test_written_one_side_response_lost_restart_both_then_converge(self):
        with tempfile.TemporaryDirectory() as tmp:
            school_state = os.path.join(tmp, "school.json")
            console_state = os.path.join(tmp, "console.json")
            repo, info = build_repo(state_path=school_state)
            rid = info["round"]

            srv = DualServers(repo, console_state=console_state)
            try:
                # 林同学登记：制造一次“核验台已写入、响应丢失”。
                srv.arm_drop(1)
                st, body = srv.school("POST", "/certs/applications",
                                       {"request_id": "REQ-LIN", "round_id": rid,
                                        "student_id": "stu-lin"})
                self.assertEqual(st, 201, body)
                cl = body["cert"]["cert_no"]
                st, sync = srv.school("POST", "/certs/sync", {})
                self.assertEqual(sync["pending"], 1)
                # 赵同学：停机前先受理并开复评，形成登记+失效两条待办。
                st, bodyz = srv.school("POST", "/certs/applications",
                                        {"request_id": "REQ-ZHAO", "round_id": rid,
                                         "student_id": "stu-zhao"})
                self.assertEqual(st, 201, bodyz)
                cz = bodyz["cert"]["cert_no"]
                zinfo = info["students"]["stu-zhao"]
                st, subv = srv.school(
                    "GET", "/submissions/%s" % zinfo["submission"],
                    token="tok-stu-zhao")
                fid = subv["formulas"][0]["id"]
                cites = [{"formula": fid,
                          "quote": "FAR_eff = FAR_base * (1 - k_area)",
                          "occurrence": 1},
                         {"formula": fid,
                          "quote": "FAR_eff = FAR_base * (1 - k_area)",
                          "occurrence": 2}]
                revision = REVISION_TEXT
                st, _ = srv.school(
                    "POST",
                    "/submissions/%s/pages/%s/revisions"
                    % (zinfo["submission"], zinfo["page"]),
                    {"text": revision, "citations": cites, "note": "重启测试更正"},
                    token="tok-stu-zhao")
                self.assertEqual(st, 201)
                st, rc = srv.school(
                    "POST", "/submissions/%s/rechecks" % zinfo["submission"],
                    {"page": zinfo["page"]})
                self.assertEqual(st, 201, rc)
                st, board = srv.school("GET", "/certs/board")
                self.assertEqual(board["pending_count"], 3)
                # 所有状态已随每个 HTTP 请求落盘；关闭两个进程模拟重启。
            finally:
                srv.stop()

            # —— 重启核验台：私有账本保留了丢响应前写入的 CERT-0003 ——
            ledger2 = console_mod.ConsoleLedger.load(console_state)
            self.assertIn(cl, ledger2.certs)
            self.assertEqual(ledger2.certs[cl].status, "valid")
            # —— 重启校内服务：快照保留证号与 3 条 pending 消息 ——
            repo2 = load_repo(school_state)
            self.assertEqual(set(repo2.certs.certs.keys()), {cl, cz})
            self.assertEqual(
                sum(1 for m in repo2.certs.outbox.values()
                    if m.status == cert.OUT_PENDING), 3)

            # 两个进程都用各自恢复出来的数据重新监听新端口。
            srv2 = DualServers(repo2, ledger=ledger2)
            try:
                st, sync = srv2.school("POST", "/certs/sync", {})
                self.assertEqual(st, 200, sync)
                self.assertEqual(len(sync["processed"]), 3, sync)
                self.assertEqual(sync["pending"], 0)
                self.assertEqual(sync["failed"], [])
                # 最终状态一致。
                st, pub_lin = srv2.verify("GET", "/v1/certs/%s" % cl)
                st, pub_zhao = srv2.verify("GET", "/v1/certs/%s" % cz)
                self.assertEqual(pub_lin["status"], "valid")
                self.assertEqual(pub_zhao["status"], "invalid")
                board = srv2.school("GET", "/certs/board")[1]
                self.assertEqual(board["counts"]["registered"], 1)
                self.assertEqual(board["counts"]["invalid"], 1)
                self.assertEqual(ledger2.consistency_check(), [])
            finally:
                srv2.stop()


# ================================================================ 示例脚本子进程


class CertExampleScriptTest(unittest.TestCase):
    def test_example_script_runs_two_processes_and_passes(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = os.path.join(root, "examples", "cert_flow.py")
        workdir = tempfile.mkdtemp(prefix="cert_example_test_")
        try:
            proc = subprocess.run(
                [sys.executable, script, "--ephemeral-ports",
                 "--workdir", workdir],
                cwd=root, capture_output=True, text=True, timeout=240)
            self.assertEqual(
                proc.returncode, 0,
                "示例脚本退出码 %d\nSTDOUT tail:\n%s\nSTDERR tail:\n%s"
                % (proc.returncode, proc.stdout[-6000:], proc.stderr[-4000:]))
            self.assertIn("全部断言通过", proc.stdout)
            self.assertIn("CERT-0001", proc.stdout)
            self.assertIn("回应丢失", proc.stdout)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
