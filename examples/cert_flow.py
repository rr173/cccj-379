#!/usr/bin/env python3
"""可运行示例：实操报考资格证明「申请签发 → 核验台登记 → 证号核验 → 复评失效
→ 回应丢失/双端重启后的续办」。

本脚本会**真实拉起两个相互独立、各自持有数据文件的 HTTP 进程**：

* 校内服务：``python3 -m app.server --cert-demo``（成绩/复评/排考仍由现有服务管理，
  状态快照在 ``<workdir>/school_state.json``），默认 http://127.0.0.1:8200；
* 外部核验台：``python3 -m app.console_server``（独立账本与快照
  ``<workdir>/console_state.json``），默认 http://127.0.0.1:8201。

剧本全程用 HTTP 调用驱动并带断言，任何规则不符都会以非零码退出：

    python3 examples/cert_flow.py
    python3 examples/cert_flow.py --keep                 # 演完保留两个进程与数据
    python3 examples/cert_flow.py --workdir /tmp/cert    # 指定数据目录
    python3 examples/cert_flow.py --school-port 8300 --console-port 8301

零第三方依赖，Python 3.11+。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.demo import F1_TEXT  # noqa: E402
from app.cert_demo import REVISION_TEXT  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass

COURSE_TOKEN = "tok-course"
CONSOLE_TOKEN = "tok-console-ingest"
STUDENT_TOKENS = {"stu-wang": "tok-stu-wang", "stu-lin": "tok-stu-lin",
                  "stu-zhao": "tok-stu-zhao"}

FAILS: list[str] = []


def section(title: str) -> None:
    print("\n" + "=" * 80)
    print(title)
    print("=" * 80)


def check(cond: bool, msg: str, detail=None) -> None:
    if cond:
        print("  [OK] %s" % msg)
    else:
        print("  [FAIL] %s" % msg)
        if detail is not None:
            print("         详情：%s" % json.dumps(detail, ensure_ascii=False)[:800])
        FAILS.append(msg)


class NetError(Exception):
    pass


class Client:
    """最小 JSON HTTP 客户端；连接类失败抛 NetError，HTTP 错误返回 (status, body)。"""

    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body=None, token=None, timeout: float = 20.0):
        url = self.base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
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
        except (urllib.error.URLError, OSError) as exc:
            raise NetError("%s %s -> %s" % (method, path, exc)) from exc


class Proc:
    """一个可独立启停、进程组隔离的 HTTP 子进程，日志落盘便于排障。"""

    def __init__(self, name: str, cmd: list[str], log_path: str):
        self.name = name
        self.cmd = cmd
        self.log_path = log_path
        self.p: subprocess.Popen | None = None
        self.logf = None

    def start(self) -> "Proc":
        self.logf = open(self.log_path, "ab", buffering=0)
        env = dict(os.environ)
        env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
        self.p = subprocess.Popen(
            self.cmd, cwd=ROOT, stdout=self.logf, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True, env=env)
        print("  启动 %s（pid=%d，日志 %s）" % (self.name, self.p.pid, self.log_path))
        return self

    def stop(self) -> None:
        if self.p is None:
            return
        pgid = os.getpgid(self.p.pid)
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.p.wait(timeout=5)
        finally:
            if self.logf is not None:
                self.logf.close()
                self.logf = None
            self.p = None
        print("  已停止 %s" % self.name)

    def restart(self) -> None:
        print("  -- 重启 %s（同一数据文件）--" % self.name)
        self.stop()
        time.sleep(0.4)
        self.start()


def wait_ready(label: str, probe, timeout: float = 25.0) -> None:
    deadline = time.time() + timeout
    last = "未尝试"
    while time.time() < deadline:
        try:
            if probe():
                return
        except NetError as exc:
            last = str(exc)
        time.sleep(0.3)
    raise RuntimeError("等待 %s 就绪超时；最后错误：%s" % (label, last))


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def citation_specs(subview: dict) -> list[dict]:
    fid = subview["formulas"][0]["id"]
    return [{"formula": fid, "quote": F1_TEXT, "occurrence": 1},
            {"formula": fid, "quote": F1_TEXT, "occurrence": 2}]


def run(workdir: str, school_port: int, console_port: int, keep: bool) -> int:
    os.makedirs(workdir, exist_ok=True)
    school_state = os.path.join(workdir, "school_state.json")
    console_state = os.path.join(workdir, "console_state.json")
    school_url = "http://127.0.0.1:%d" % school_port
    console_url = "http://127.0.0.1:%d" % console_port
    school = Client(school_url)
    console = Client(console_url)

    cproc = Proc("外部核验台", [
        sys.executable, "-m", "app.console_server",
        "--host", "127.0.0.1", "--port", str(console_port),
        "--state", console_state, "--ingest-token", CONSOLE_TOKEN,
    ], os.path.join(workdir, "console.log"))
    sproc = Proc("校内服务", [
        sys.executable, "-m", "app.server", "--cert-demo",
        "--host", "127.0.0.1", "--port", str(school_port),
        "--state", school_state,
        "--verify-url", console_url, "--console-token", CONSOLE_TOKEN,
    ], os.path.join(workdir, "school.log"))

    def console_ready() -> bool:
        st, body = console.call("GET", "/v1/health", timeout=5)
        return st == 200 and body.get("ok") is True

    def school_ready() -> bool:
        st, _ = school.call("GET", "/exam/rounds", token=COURSE_TOKEN, timeout=5)
        return st == 200

    try:
        section("0. 启动两个可独立重启的 HTTP 进程（各自数据文件）")
        cproc.start()
        wait_ready("核验台", console_ready)
        sproc.start()
        wait_ready("校内服务", school_ready)
        print("  校内服务：%s（快照 %s）" % (school_url, school_state))
        print("  核验台  ：%s（账本 %s）" % (console_url, console_state))

        st, rounds = school.call("GET", "/exam/rounds", token=COURSE_TOKEN)
        rid = next(r["id"] for r in rounds["rounds"]
                   if "资格证明演示轮" in r["title"])
        rtitle = next(r["title"] for r in rounds["rounds"] if r["id"] == rid)
        print("  演示轮次：%s《%s》" % (rid, rtitle))

        # ============================================================ 1. 签发
        section("1. 课程组以「轮次 + 学员」申请签发；申请号幂等、同轮同生唯一")
        wang_req = {"request_id": "CERTREQ-WANG-001",
                    "round_id": rid, "student_id": "stu-wang"}
        st, r = school.call("POST", "/certs/applications", wang_req,
                            token=COURSE_TOKEN)
        check(st == 201, "王同学首次申请受理 → HTTP 201", r if st != 201 else None)
        c1 = r.get("cert", {})
        c1no = c1.get("cert_no")
        check(r.get("created") is True and c1no == "CERT-0001",
              "分配稳定证号 %s（受理即发号，重试/重启不变）" % c1no)
        check(c1.get("stage") == "register_pending"
              and c1.get("delivered") is False,
              "受理阶段 register_pending：核验台确认前不向学员交付证号")
        check(len(c1.get("basis", [])) == 2
              and all(b.get("result") for b in c1["basis"]),
              "固定受理时支撑资格的已发布成绩：%s"
              % [b["result"] for b in c1.get("basis", [])])

        st, r2 = school.call("POST", "/certs/applications", wang_req,
                             token=COURSE_TOKEN)
        check(st == 200 and r2.get("created") is False
              and r2["cert"]["cert_no"] == c1no,
              "同一申请号+同一内容重发 → 继续办理同一次签发（200 created=false）")

        st, r3 = school.call("POST", "/certs/applications",
                             {**wang_req, "student_id": "stu-lin"},
                             token=COURSE_TOKEN)
        check(st == 409 and r3["error"]["code"] == "request_conflict",
              "同一申请号改内容 → 409 request_conflict", r3)

        st, r4 = school.call("POST", "/certs/applications",
                             {"request_id": "CERTREQ-WANG-002",
                              "round_id": rid, "student_id": "stu-wang"},
                             token=COURSE_TOKEN)
        check(st == 409 and r4["error"]["code"] == "cert_exists",
              "同轮同生已有尚无失效事由的受理记录 → 另一申请号被拒（cert_exists）", r4)

        st, myw0 = school.call("GET", "/certs/my", token=STUDENT_TOKENS["stu-wang"])
        w0 = myw0["certs"][0]
        check(st == 200 and w0["cert_no"] is None and w0["delivered"] is False,
              "核验台确认前，王同学在 /certs/my 看不到证号（只有办理中状态）")

        st, _ = school.call("POST", "/certs/applications", wang_req,
                            token=STUDENT_TOKENS["stu-wang"])
        check(st == 403, "学员不能申请签发 → 403")
        st, _ = school.call("GET", "/certs/board", token=STUDENT_TOKENS["stu-wang"])
        check(st == 403, "学员不能看课程看板 → 403")
        st, _ = school.call("POST", "/certs/sync", {},
                            token=STUDENT_TOKENS["stu-wang"])
        check(st == 403, "学员不能触发核验台同步 → 403")
        st, myl0 = school.call("GET", "/certs/my", token=STUDENT_TOKENS["stu-lin"])
        check(st == 200 and myl0["certs"] == [], "林同学只能看到自己的结果（此时为空）")

        # ============================================================ 2. 登记 + 查询
        section("2. 课程组触发同步：核验台确认登记后，证号才交付；公众按证号查询")
        st, sync1 = school.call("POST", "/certs/sync", {}, token=COURSE_TOKEN)
        check(st == 200 and len(sync1.get("processed", [])) == 1
              and sync1["processed"][0]["kind"] == "register",
              "发件箱 FIFO 投递登记，核验台确认成功", sync1)

        st, myw = school.call("GET", "/certs/my", token=STUDENT_TOKENS["stu-wang"])
        w1 = [c for c in myw["certs"] if c["cert_no"] == c1no][0]
        check(w1["cert_no"] == c1no and w1["status"] == "valid"
              and w1["delivered"] is True,
              "确认登记后王同学收到证号 %s，状态 valid" % c1no)

        st, pub1 = console.call("GET", "/v1/certs/%s" % c1no)
        check(st == 200, "公众无需登录按证号查询 → 200")
        allowed = {"cert_no", "status", "round", "issued_at"}
        check(set(pub1.keys()) == allowed
              and set(pub1["round"].keys()) == {"id", "title"},
              "对外返回严格白名单 %s（无学员/成绩/题页/账号）" % sorted(pub1.keys()),
              pub1)
        check(pub1["status"] == "valid" and pub1["round"]["id"] == rid
              and pub1["issued_at"] == c1["issued_at"],
              "查询结果只含：有效、所属轮次 %s、签发日期 %s"
              % (rid, pub1["issued_at"]), pub1)
        blob = json.dumps(pub1, ensure_ascii=False)
        check("stu-wang" not in blob and "score" not in blob
              and "result" not in blob, "公众响应不包含学员 id 与成绩记录")
        st, nf = console.call("GET", "/v1/certs/CERT-9999")
        check(st == 404 and nf["error"]["code"] == "cert_not_found",
              "未知证号 → 404 cert_not_found")
        st, badauth = console.call("POST", "/v1/registrations", {}, token="wrong")
        check(st == 401, "核验台写入接口令牌错误 → 401")

        # ============================================================ 3. 复评失效
        section("3. 王同学支撑成绩进入复评 → 证明必须失效（即使分数维持不变）")
        basis0 = c1["basis"][0]
        sub_id, page_id = basis0["submission"], basis0["page"]
        st, subv = school.call("GET", "/submissions/%s" % sub_id,
                               token=STUDENT_TOKENS["stu-wang"])
        check(st == 200, "取王同学提交视图以组装更正引用")
        cites = citation_specs(subv)
        st, rev = school.call(
            "POST", "/submissions/%s/pages/%s/revisions" % (sub_id, page_id),
            {"text": REVISION_TEXT, "citations": cites,
             "note": "演示：题页开头措辞更正，不碰评分依据"},
            token=STUDENT_TOKENS["stu-wang"])
        check(st == 201 and rev.get("version") == 2,
              "学员发题页 v2 更正（现有成绩/复评服务照常使用）",
              rev if st != 201 else None)

        st, rc = school.call(
            "POST", "/submissions/%s/rechecks" % sub_id,
            {"page": page_id}, token=COURSE_TOKEN)
        check(st == 201 and len(rc.get("rechecks", [])) == 2,
              "课程组为 q1/q2 开出定向复评工单 %s"
              % [c["id"] for c in rc.get("rechecks", [])],
              rc if st != 201 else None)

        st, board = school.call("GET", "/certs/board", token=COURSE_TOKEN)
        cw = next(c for c in board["certs"] if c["cert_no"] == c1no)
        check(cw["stage"] == "invalid_pending"
              and cw["invalid_reason"] == "recheck_opened",
              "开复评同一事务内即给 CERT 登记失效事由：%s / 阶段 %s"
              % (cw["invalid_reason"], cw["stage"]))
        check(any(t["cert_no"] == c1no and t["kind"] == "invalidate"
                  for t in board["todos"]),
              "课程看板清楚列出「%s 失效待核验台确认」待办" % c1no)

        st, sync2 = school.call("POST", "/certs/sync", {}, token=COURSE_TOKEN)
        check(len(sync2.get("processed", [])) == 1
              and sync2["processed"][0]["kind"] == "invalidate",
              "失效消息投递核验台并确认", sync2)
        st, pub_inv = console.call("GET", "/v1/certs/%s" % c1no)
        check(pub_inv["status"] == "invalid",
              "公众按旧证号查询 → invalid（复评尚未出分就已失效）", pub_inv)
        st, myw = school.call("GET", "/certs/my", token=STUDENT_TOKENS["stu-wang"])
        wInv = [c for c in myw["certs"] if c["cert_no"] == c1no][0]
        check(wInv["status"] == "invalid", "王同学本人视图：旧证 %s 失效但证号保留" % c1no)

        # 复评维持原分（q1=9, q2=8）并关闭：新结果替代旧结果，失效不撤销。
        score_by_item = {"q1": 9.0, "q2": 8.0}
        for case in rc["rechecks"]:
            item = case["item"]
            st, dec = school.call(
                "POST", "/submissions/%s/rechecks/%s/decision"
                % (sub_id, case["id"]),
                {"score": score_by_item[item],
                 "note": "措辞改动不碰依据，复评维持原分数 %g" % score_by_item[item],
                 "materials": {page_id: 2}},
                token=COURSE_TOKEN)
            check(st == 200, "复评工单 %s（%s）关闭，分数维持 %g"
                  % (case["id"], item, score_by_item[item]),
                  dec if st != 200 else None)
        st, board = school.call("GET", "/certs/board", token=COURSE_TOKEN)
        cw = next(c for c in board["certs"] if c["cert_no"] == c1no)
        check(cw["stage"] == "invalid" and cw["invalid_reason"],
              "即使最终分数没变、旧成绩被新结果替代，%s 保持失效（不复活）" % c1no)

        # ============================================================ 4. 重新申请新证
        section("4. 重新满足资格 → 申请新证；旧证号保留；核验台同轮同生至多一张有效")
        st, r = school.call("POST", "/certs/applications",
                            {"request_id": "CERTREQ-WANG-002",
                             "round_id": rid, "student_id": "stu-wang"},
                            token=COURSE_TOKEN)
        check(st == 201, "王同学重新达标后申请新证 → 201", r if st != 201 else None)
        c2no = r["cert"]["cert_no"]
        check(c2no == "CERT-0002", "新证号 %s（旧证 %s 仍可查询）" % (c2no, c1no))
        st, sync3 = school.call("POST", "/certs/sync", {}, token=COURSE_TOKEN)
        check(len(sync3.get("processed", [])) == 1, "新证登记确认", sync3)
        st, pub2 = console.call("GET", "/v1/certs/%s" % c2no)
        check(pub2["status"] == "valid"
              and pub2["issued_at"] == r["cert"]["issued_at"],
              "公众查询新证 %s → valid，签发日期 %s" % (c2no, pub2["issued_at"]))
        st, pub1again = console.call("GET", "/v1/certs/%s" % c1no)
        check(pub1again["status"] == "invalid", "旧证 %s 仍按号返回 invalid" % c1no)
        st, r5 = school.call("POST", "/certs/applications",
                             {"request_id": "CERTREQ-WANG-003",
                              "round_id": rid, "student_id": "stu-wang"},
                             token=COURSE_TOKEN)
        check(st == 409 and r5["error"]["code"] == "cert_exists",
              "新证尚无失效事由，第三次申请仍被拒")
        st, ledger = console.call("GET", "/v1/ledger", token=CONSOLE_TOKEN)
        wang_subject = ledger["subjects"].get("%s|stu-wang" % rid, [])
        valid_wang = [x["cert_no"] for x in wang_subject if x["status"] == "valid"]
        check(valid_wang == [c2no],
              "核验台账本中王同学同轮只有一张有效证 %s（%s）"
              % (c2no, [(x["cert_no"], x["status"]) for x in wang_subject]))

        # ============================================================ 5. 丢响应 + 停机 + 重启续办
        section("5. 一次回应丢失后的续办：先丢登记响应，再双端重启，最后收敛全部待办")
        st, f = console.call("POST", "/v1/_fault",
                             {"drop_responses": 1}, token=CONSOLE_TOKEN)
        check(st == 200 and f.get("armed") == 1,
              "给核验台装故障开关：下 1 条写入“落盘但丢弃响应”")

        st, rl = school.call("POST", "/certs/applications",
                             {"request_id": "CERTREQ-LIN-001",
                              "round_id": rid, "student_id": "stu-lin"},
                             token=COURSE_TOKEN)
        clno = rl["cert"]["cert_no"]
        check(st == 201 and clno == "CERT-0003",
              "林同学申请受理 → 证号 %s（尚未交付）" % clno)
        st, myl = school.call("GET", "/certs/my", token=STUDENT_TOKENS["stu-lin"])
        check(myl["certs"][0]["cert_no"] is None,
              "登记确认前林同学仍看不到证号")

        st, sync4 = school.call("POST", "/certs/sync", {}, token=COURSE_TOKEN)
        check(st == 200 and sync4.get("processed") == []
              and len(sync4.get("failed", [])) == 1
              and sync4["pending"] >= 1,
              "首次同步：核验台已写入但响应丢失 → 校方记录失败、消息保留 pending",
              sync4)
        lin_msg = sync4["failed"][0]["message"]
        check(sync4["failed"][0].get("attempts", 0) >= 1, "失败消息累计尝试次数")

        st, pub_lin = console.call("GET", "/v1/certs/%s" % clno)
        check(st == 200 and pub_lin["status"] == "valid",
              "旁证：响应丢失前核验台已落盘 %s，直接公众查询已是 valid" % clno,
              pub_lin)
        st, board = school.call("GET", "/certs/board", token=COURSE_TOKEN)
        cL = next(c for c in board["certs"] if c["cert_no"] == clno)
        tL = [t for t in board["todos"] if t["cert_no"] == clno]
        check(cL["stage"] == "register_pending" and cL["register_confirmed"] is False,
              "校方状态仍为 register_pending（不以“请求已发”当作已确认）")
        check(len(tL) == 1
              and tL[0]["awaiting"] == "console_registration_confirmation"
              and bool(tL[0].get("last_error")),
              "看板显示林证登记待确认、尝试次数与网络错误：%s"
              % (tL[0].get("last_error") if tL else None))

        print("  -- 模拟核验台短时不可用（杀进程）--")
        cproc.stop()
        time.sleep(0.5)
        st, board = school.call("GET", "/certs/board", token=COURSE_TOKEN)
        check(st == 200 and board["pending_count"] >= 1,
              "核验台停机期间校内服务照常运行，看板与待办可查")

        # 停机期间继续受理赵同学，并对其依据开复评（失效待办照样生成）。
        st, rz = school.call("POST", "/certs/applications",
                             {"request_id": "CERTREQ-ZHAO-001",
                              "round_id": rid, "student_id": "stu-zhao"},
                             token=COURSE_TOKEN)
        czno = rz["cert"]["cert_no"]
        check(st == 201 and czno == "CERT-0004",
              "停机期间校内仍可受理：赵同学证明 %s 已发号" % czno)
        zb = rz["cert"]["basis"][0]
        st, subvz = school.call("GET", "/submissions/%s" % zb["submission"],
                                token=STUDENT_TOKENS["stu-zhao"])
        zcites = citation_specs(subvz)
        st, _rv = school.call(
            "POST", "/submissions/%s/pages/%s/revisions" % (zb["submission"], zb["page"]),
            {"text": REVISION_TEXT, "citations": zcites,
             "note": "核验台停机期间的题页更正"},
            token=STUDENT_TOKENS["stu-zhao"])
        check(st == 201, "停机期间赵同学题页更正成功")
        st, rcz = school.call("POST", "/submissions/%s/rechecks" % zb["submission"],
                               {"page": zb["page"]}, token=COURSE_TOKEN)
        check(st == 201, "停机期间课程组照常开复评 %s"
              % [c["id"] for c in rcz.get("rechecks", [])])
        st, board = school.call("GET", "/certs/board", token=COURSE_TOKEN)
        cZ = next(c for c in board["certs"] if c["cert_no"] == czno)
        check(cZ["stage"] == "invalid_pending"
              and cZ["invalid_reason"] == "recheck_opened",
              "赵证登记尚未确认就因复评产生失效事由 → invalid_pending（强制失效不等待登记）")
        todo_pairs = sorted((t["cert_no"], t["kind"]) for t in board["todos"])
        check((clno, "register") in todo_pairs and (czno, "register") in todo_pairs
              and (czno, "invalidate") in todo_pairs,
              "待办清单完整：林登记重试 / 赵登记 / 赵失效 → %s" % todo_pairs)

        st, sync_down = school.call("POST", "/certs/sync", {}, token=COURSE_TOKEN)
        check(sync_down.get("processed") == [] and sync_down.get("failed"),
              "核验台不可达时同步立即失败，不丢消息", sync_down)
        st, board = school.call("GET", "/certs/board", token=COURSE_TOKEN)
        check(board["pending_count"] == 3,
              "两端状态一致之前保留全部 3 条待办（实际 %d）" % board["pending_count"])

        # 恢复核验台：同一数据文件重启，丢失前写入的 CERT-0003 仍在。
        cproc.restart()
        wait_ready("核验台重启", console_ready)
        st, pub_lin2 = console.call("GET", "/v1/certs/%s" % clno)
        check(pub_lin2["status"] == "valid",
              "核验台重启续用私有账本：丢响应前写入的 %s 仍为 valid" % clno)
        st, health = console.call("GET", "/v1/health")
        check(health["certs"] == 3,
              "核验台重启后账本含 3 张已确认证（C1/C2/C3；赵证尚未送达）：%s" % health)

        # 重启校内服务：从同一快照恢复发件箱与证号。
        sproc.restart()
        wait_ready("校内服务重启", school_ready)
        st, board = school.call("GET", "/certs/board", token=COURSE_TOKEN)
        check(st == 200 and board["pending_count"] == 3,
              "校内服务重启后从快照续办：仍有 3 条 pending")
        all_nos = {c["cert_no"] for c in board["certs"]}
        check({c1no, c2no, clno, czno} <= all_nos,
              "重启保住全部证号与历史：%s" % sorted(all_nos))

        st, sync5 = school.call("POST", "/certs/sync", {}, token=COURSE_TOKEN)
        check(st == 200 and len(sync5.get("processed", [])) == 3
              and sync5.get("pending") == 0 and not sync5.get("failed"),
              "通信恢复后一次同步按 FIFO 续办全部 3 条事项", sync5)
        done = [(p["cert_no"], p["kind"], p.get("console_status"))
                for p in sync5["processed"]]
        check(done == [(clno, "register", "valid"),
                       (czno, "register", "valid"),
                       (czno, "invalidate", "invalid")],
              "投递顺序与结果正确（林登记走消息号幂等重放）：%s" % done)

        st, board = school.call("GET", "/certs/board", token=COURSE_TOKEN)
        counts = board["counts"]
        check(counts["registered"] == 2 and counts["invalid"] == 2
              and counts["register_pending"] == 0 and counts["invalid_pending"] == 0,
              "两端一致：校方计数 %s（有效 2：王新证/林；失效 2：王旧证/赵）"
              % counts)
        st, myl = school.call("GET", "/certs/my", token=STUDENT_TOKENS["stu-lin"])
        check(myl["certs"][0]["cert_no"] == clno
              and myl["certs"][0]["status"] == "valid",
              "续办完成后林同学收到证号 %s 并可查有效" % clno)
        st, myz = school.call("GET", "/certs/my", token=STUDENT_TOKENS["stu-zhao"])
        zrec = myz["certs"][0]
        check(zrec["cert_no"] == czno and zrec["status"] == "invalid",
              "赵同学的 %s 已完成失效登记，本人视图为 invalid（证号保留）" % czno)

        for cn, expect in [(c1no, "invalid"), (c2no, "valid"),
                           (clno, "valid"), (czno, "invalid")]:
            st, p = console.call("GET", "/v1/certs/%s" % cn)
            check(st == 200 and p["status"] == expect,
                  "核验台公众查询 %s → %s（两端状态一致）" % (cn, expect))
        st, ledger = console.call("GET", "/v1/ledger", token=CONSOLE_TOKEN)
        for sid, expect_valid in [("stu-wang", [c2no]), ("stu-lin", [clno]),
                                  ("stu-zhao", [])]:
            group = ledger["subjects"].get("%s|%s" % (rid, sid), [])
            got = [x["cert_no"] for x in group if x["status"] == "valid"]
            check(got == expect_valid,
                  "核验台守卫 %s 同轮同生至多一张有效证：%s" % (sid, got))

        # ============================================================ 6. 乱序/重试防御
        section("6. 核验台权威状态：旧消息重试不能复活失效证、不能顶掉较新有效证")
        board = school.call("GET", "/certs/board", token=COURSE_TOKEN)[1]
        inv_body = next(m["body"] for m in board["outbox"]
                        if m["cert_no"] == c1no and m["kind"] == "invalidate")
        st, rep = console.call("POST", "/v1/invalidations", inv_body,
                               token=CONSOLE_TOKEN)
        check(st == 200 and rep["status"] == "invalid",
              "原样重放 C1 失效消息（同消息号）→ 首次结果幂等返回，仍 invalid")

        reg_body = next(m["body"] for m in board["outbox"]
                        if m["cert_no"] == c1no and m["kind"] == "register")
        revive = dict(reg_body)
        revive["message_id"] = "MSG-REVIVE-C1-1"
        st, rv = console.call("POST", "/v1/registrations", revive,
                               token=CONSOLE_TOKEN)
        check(st == 200 and rv["status"] == "invalid" and rv.get("created") is False,
              "已失效证的早先签发换消息号重试 → 不复活，回当前确认状态 invalid", rv)
        st, p = console.call("GET", "/v1/certs/%s" % c1no)
        check(p["status"] == "invalid", "复查 C1 仍为 invalid")

        stale = {"message_id": "MSG-STALE-WANG-1", "cert_no": "CERT-STALE-WANG",
                 "request_id": "REQ-STALE", "round_id": rid,
                 "round_title": rtitle, "student_id": "stu-wang",
                 "subject_seq": 1, "issued_at": "2026-12-01T00:00:00+00:00"}
        st, sr = console.call("POST", "/v1/registrations", stale,
                               token=CONSOLE_TOKEN)
        check(st == 409 and sr["error"]["code"] == "stale_registration",
              "序号更旧的早先签发迟到 → 409 stale_registration")
        st, ps = console.call("GET", "/v1/certs/CERT-STALE-WANG")
        check(st == 404, "被顺序守卫拒绝的旧证未写入核验台")
        st, p2 = console.call("GET", "/v1/certs/%s" % c2no)
        check(p2["status"] == "valid", "较新的有效证 %s 未被旧消息顶掉" % c2no)
        st, post_public = console.call("POST", "/v1/certs/%s" % c2no, {})
        check(st == 404, "公众核验路径只接受 GET（查询无需任何账号）")

        # ============================================================ 7. 校内停机独立核验
        section("7. 校内服务停机：核验台凭自己的账本独立对外查询")
        sproc.stop()
        time.sleep(0.5)
        for cn, expect in [(c1no, "invalid"), (c2no, "valid"),
                           (clno, "valid"), (czno, "invalid")]:
            st, p = console.call("GET", "/v1/certs/%s" % cn)
            check(st == 200 and p["status"] == expect,
                  "校内停机中，公众查询 %s 仍返回 %s（轮次/签发日期齐全）"
                  % (cn, expect), p if st != 200 else None)

        # 核验台自身也再重启一次，证明其数据独立持久、可单独重启。
        cproc.restart()
        wait_ready("核验台再次重启", console_ready)
        st, p = console.call("GET", "/v1/certs/%s" % c2no)
        check(p["status"] == "valid" and p["round"]["title"] == rtitle,
              "核验台再次重启后 %s 仍可核验为 valid" % c2no)

    finally:
        if keep:
            print("\n--keep：保留进程与数据 --")
            print("  校内服务：%s （日志 %s）" % (school_url, os.path.join(workdir, "school.log")))
            print("  核验台  ：%s （日志 %s）" % (console_url, os.path.join(workdir, "console.log")))
            print("  数据目录：%s" % workdir)
            print("  公众查询示例：curl -s %s/v1/certs/CERT-0002" % console_url)
        else:
            sproc.stop()
            cproc.stop()

    print("\n" + "=" * 80)
    if FAILS:
        print("演示存在 %d 个断言失败：" % len(FAILS))
        for m in FAILS:
            print("  - %s" % m)
        print("排障日志：%s" % workdir)
        return 1
    print("全部断言通过：签发后查询、复评强制失效、丢响应/停机/重启续办均已演示。")
    print("数据与日志保留在：%s（加 --keep 可保留运行中的两个进程）" % workdir)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="资格证明两进程端到端演示")
    parser.add_argument("--workdir", default=None, help="两个进程的数据/日志目录")
    parser.add_argument("--school-port", type=int, default=8200)
    parser.add_argument("--console-port", type=int, default=8201)
    parser.add_argument("--keep", action="store_true",
                        help="演完保留两个 HTTP 进程与数据目录")
    parser.add_argument("--ephemeral-ports", action="store_true",
                        help="由操作系统分配空闲端口（自动化测试用）")
    args = parser.parse_args()
    if args.ephemeral_ports:
        args.school_port = free_port()
        args.console_port = free_port()
    workdir = args.workdir or tempfile.mkdtemp(prefix="cert_flow_")
    try:
        return run(workdir, args.school_port, args.console_port, args.keep)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print("演示异常中止：%r" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
