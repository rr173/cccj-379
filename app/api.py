"""HTTP 接口（标准库 http.server，无第三方依赖）。

鉴权：``Authorization: Bearer <token>``。示例令牌由 :func:`build_demo` 生成。
所有写操作返回 JSON；公开接口绝不返回评阅原文。
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

from . import cert, exam, grading, handover, submissions
from .errors import ApiError, bad_request, forbidden, unauthorized
from .model import Principal
from .store import Repository

Handler = Callable[[Repository, Principal, dict, dict], tuple[int, dict]]


class Router:
    def __init__(self) -> None:
        self._routes: list[tuple[str, tuple[str, ...], Handler]] = []

    def add(self, method: str, pattern: str, handler: Handler) -> None:
        parts = tuple(p for p in pattern.strip("/").split("/") if p)
        self._routes.append((method.upper(), parts, handler))

    def match(self, method: str, path: str) -> tuple[Optional[Handler], dict]:
        segs = tuple(p for p in path.strip("/").split("/") if p)
        for m, parts, handler in self._routes:
            if m != method or len(parts) != len(segs):
                continue
            params: dict[str, str] = {}
            ok = True
            for p, s in zip(parts, segs):
                if p.startswith("{"):
                    params[p[1:-1]] = s
                elif p != s:
                    ok = False
                    break
            if ok:
                return handler, params
        return None, {}


def _sub(repo: Repository, principal: Principal, sid: str):
    return submissions.owned_submission(repo, principal, sid)


def build_router() -> Router:
    r = Router()

    def create_submission(repo, p, params, body):
        sub = submissions.create_submission(repo, p, body.get("title", ""))
        return 201, {"submission": sub.id, "title": sub.title}

    def get_submission(repo, p, params, body):
        # 只有学员本人或 staff 能看这份概览；别的学员一律 403。
        sub = _sub(repo, p, params["sid"])
        return 200, grading.student_submission_view(sub)

    def post_formula(repo, p, params, body):
        sub = _sub(repo, p, params["sid"])
        f = submissions.register_formula(repo, p, sub.id, body.get("text", ""),
                                         body.get("display", ""))
        return 201, {"formula": f.id, "display": f.display, "text": f.text,
                     "revision": f.revision}

    def revise_formula(repo, p, params, body):
        sub = _sub(repo, p, params["sid"])
        f = submissions.revise_formula(repo, p, sub.id, params["fid"],
                                       body.get("text", ""), body.get("note", ""))
        return 200, {"formula": f.id, "text": f.text, "revision": f.revision}

    def post_page(repo, p, params, body):
        sub = _sub(repo, p, params["sid"])
        page = submissions.create_page(
            repo, p, sub.id, body.get("title", ""), body.get("text", ""),
            body.get("citations") or [], body.get("items") or [])
        v = page.latest
        return 201, {"page": page.id, "version": v.no,
                     "citations": v.citation_list(),
                     "items": [i.id for i in page.items],
                     "text_length": len(v.text)}

    def revise_page(repo, p, params, body):
        sub = _sub(repo, p, params["sid"])
        v = submissions.revise_page(
            repo, p, sub.id, params["pid"], body.get("text", ""),
            body.get("citations") or [], body.get("note", ""),
            body.get("items"), body.get("reason", "revision"))
        return 201, {"page": v.page_id, "version": v.no, "name": v.reason,
                     "citations": v.citation_list(), "text_length": len(v.text)}

    def post_review(repo, p, params, body):
        review = grading.submit_review(
            repo, p, params["sid"], body.get("page"), int(body.get("version", 0)),
            body.get("items") or [], body.get("note", ""))
        return 201, {"review": review.id, "version": review.version,
                     "items": list(review.items)}

    def item_status(repo, p, params, body):
        return 200, grading.item_status_for_reviewer(
            repo, p, params["sid"], params["pid"], params["item"],
            body.get("target_version"))

    def post_adjudication(repo, p, params, body):
        adj = grading.adjudicate(
            repo, p, params["sid"], body.get("page"), body.get("item"),
            int(body.get("version", 0)), body.get("score"), body.get("note", ""),
            body.get("based_on") or [])
        return 201, {"adjudication": adj.id, "item": adj.item_id,
                     "version": adj.version, "score": adj.score}

    def post_publish(repo, p, params, body):
        pub = grading.publish(repo, p, params["sid"], body.get("items"),
                              body.get("note", ""))
        return 201, {"publication": pub.id, "at": pub.at,
                     "materials": pub.materials, "results": pub.result_ids}

    def post_recheck_open(repo, p, params, body):
        cases = grading.open_rechecks(repo, p, params["sid"], body.get("page"))
        return 201, {"rechecks": [
            {"id": c.id, "item": c.item_id, "from_version": c.from_version,
             "to_version": c.to_version, "result": c.result_id,
             "frozen_evidence": c.frozen_evidence} for c in cases]}

    def post_recheck_resolve(repo, p, params, body):
        out = grading.resolve_recheck(
            repo, p, params["sid"], params["cid"],
            body.get("score"), body.get("note", ""),
            body.get("materials") or {}, body.get("adjudication"))
        case = out["recheck"]
        result = out["result"]
        return 200, {"recheck": case.id, "decision": case.decision,
                     "result": {"id": result.id, "score": result.score,
                                "max": result.max_score,
                                "version": result.version,
                                "supersedes": result.supersedes}}

    def get_public(repo, p, params, body):
        sub = submissions.get_submission(repo, params["sid"])
        return 200, grading.public_result(sub, params["sid"], p)

    def get_review_text(repo, p, params, body):
        return 200, grading.reviewer_view(repo, p, params["sid"], params["pid"],
                                          body.get("version"))

    # ------------------------------------------------------------ 实操排考轮次

    def exam_create_round(repo, p, params, body):
        rnd = exam.create_round(repo, p, body)
        return 201, {"round": rnd.id, **exam.round_public_view(repo, rnd)}

    def exam_list_rounds(repo, p, params, body):
        return 200, {"rounds": exam.list_round_summaries(repo, p)}

    def exam_get_round(repo, p, params, body):
        rnd = exam._get_round(repo.exam, params["rid"])
        if p.role in exam._COURSE_ROLES:
            return 200, exam.round_board(repo, rnd)
        if p.role == "student":
            return 200, exam.student_round_view(repo, p, rnd)
        # 评阅员/首席等 staff：只看轮次配置，不看他人进展。
        return 200, {"viewer": p.role, **exam.round_public_view(repo, rnd)}

    def exam_round_board(repo, p, params, body):
        rnd = exam._get_round(repo.exam, params["rid"])
        if p.role not in exam._COURSE_ROLES:
            raise forbidden("只有课程组可以查看完整排考进展")
        return 200, exam.round_board(repo, rnd)

    def exam_eligibility(repo, p, params, body):
        rnd = exam._get_round(repo.exam, params["rid"])
        if p.role != "student":
            raise forbidden("资格视图只对学员本人开放")
        entry = rnd.roster.get(p.id)
        if entry is None:
            raise forbidden("你不在本轮报名名单中")
        return 200, {"round": rnd.id, "student": p.id,
                      "eligibility": exam.evaluate_entry(repo, entry)}

    def exam_apply(repo, p, params, body):
        app = exam.submit_application(repo, p, params["rid"],
                                      body.get("preferences", body.get("session_ids")))
        return 201, {"application": app.id, "status": app.status,
                     "accept_seq": app.accept_seq,
                     "view": exam.application_view(app, repo)}

    def exam_cancel(repo, p, params, body):
        app = exam.cancel_application(repo, p, params["aid"])
        return 200, {"application": app.id, "status": app.status,
                     "view": exam.application_view(app, repo)}

    def exam_confirm(repo, p, params, body):
        notice, conf, created = exam.confirm_notice(repo, p, params["nid"])
        return (201 if created else 200), {
            "notice": exam.notice_view(notice),
            "confirmation": exam.confirmation_view(conf),
            "created": created,
        }

    def exam_fill(repo, p, params, body):
        batch, summary = exam.run_fill(repo, p, params["rid"])
        return 201, summary

    def exam_my(repo, p, params, body):
        return 200, exam.my_exam_view(repo, p)

    def exam_reconcile(repo, p, params, body):
        if p.role not in exam._COURSE_ROLES:
            raise forbidden("只有课程组可以触发对账")
        return 200, exam.reconcile_all(repo)

    # ------------------------------------------------------------ 交卷对账 / 送评交接

    def upload_records(repo, p, params, body):
        batch = handover.submit_records(repo, p, params["rid"], body)
        return 201, {"batch": batch.id, "status": "accepted",
                     "round": batch.round_id, "source": batch.source,
                     "accepted": batch.accepted,
                     "duplicates": batch.duplicates,
                     "record_count": batch.record_count}

    def get_records(repo, p, params, body):
        return 200, handover.list_records(repo, p, params["rid"],
                                          body.get("source"))

    def get_reconciliation(repo, p, params, body):
        return 200, handover.reconcile(repo, p, params["rid"])

    def post_handover(repo, p, params, body):
        ho, created = handover.create_handover(repo, p, params["rid"], body)
        return (201 if created else 200), {
            "handover": ho.id, "created": created, "status": ho.status,
            "view": handover.handover_view(repo, p, ho)}

    def list_handovers(repo, p, params, body):
        return 200, handover.list_handovers(
            repo, p, body.get("round"), handover._as_bool(body.get("mine")))

    def get_handover(repo, p, params, body):
        ho = handover._get_handover(repo, params["hid"])
        handover.refresh_handovers(repo)
        return 200, handover.handover_view(repo, p, ho)

    def sign_handover(repo, p, params, body):
        ho, created = handover.sign_handover(repo, p, params["hid"])
        return (201 if created else 200), {
            "handover": ho.id, "created": created,
            "receipt": handover._receipt(ho)}

    def withdraw_handover(repo, p, params, body):
        ho = handover.withdraw_handover(repo, p, params["hid"],
                                        body.get("reason", ""))
        return 200, {"handover": ho.id, "status": ho.status,
                     "view": handover.handover_view(repo, p, ho)}

    def return_handover(repo, p, params, body):
        ho = handover.return_handover(repo, p, params["hid"],
                                      body.get("reason", ""))
        return 200, {"handover": ho.id, "status": ho.status,
                     "receipt": handover._receipt(ho)}

    def my_handovers(repo, p, params, body):
        return 200, handover.list_handovers(repo, p, body.get("round"),
                                            mine=True)

    # ------------------------------------------------------------ 资格证明签发/核验协同

    def cert_apply(repo, p, params, body):
        c, created = cert.apply_cert(repo, p, body)
        return (201 if created else 200), {
            "created": created,
            "cert": cert.cert_view(c),
            "note": ("已受理并发号；证号待核验台确认登记后向学员交付"
                     if created and not c.register_confirmed else None),
        }

    def cert_board(repo, p, params, body):
        if p.role not in cert._COURSE_ROLES:
            raise forbidden("只有课程组可以查看证明办理看板与待办")
        return 200, cert.cert_board(repo)

    def cert_sync(repo, p, params, body):
        if p.role not in cert._COURSE_ROLES:
            raise forbidden("只有课程组可以触发核验台同步")
        return 200, cert.pump_once(repo)

    def cert_reconcile(repo, p, params, body):
        if p.role not in cert._COURSE_ROLES:
            raise forbidden("只有课程组可以触发依据对账")
        return 200, cert.reconcile_basis(repo)

    def cert_my(repo, p, params, body):
        return 200, cert.my_certs(repo, p)

    def cert_detail(repo, p, params, body):
        if p.role not in cert._COURSE_ROLES:
            raise forbidden("证明明细只对课程组开放；学员请走 /certs/my")
        return 200, cert.get_cert_detail(repo, params["cert_no"])

    r.add("POST", "/submissions", create_submission)
    r.add("GET", "/submissions/{sid}", get_submission)
    r.add("POST", "/submissions/{sid}/formulas", post_formula)
    r.add("POST", "/submissions/{sid}/formulas/{fid}/revisions", revise_formula)
    r.add("POST", "/submissions/{sid}/pages", post_page)
    r.add("POST", "/submissions/{sid}/pages/{pid}/revisions", revise_page)
    r.add("POST", "/submissions/{sid}/reviews", post_review)
    r.add("GET", "/submissions/{sid}/pages/{pid}/items/{item}/status", item_status)
    r.add("POST", "/submissions/{sid}/adjudications", post_adjudication)
    r.add("POST", "/submissions/{sid}/publications", post_publish)
    r.add("POST", "/submissions/{sid}/rechecks", post_recheck_open)
    r.add("POST", "/submissions/{sid}/rechecks/{cid}/decision", post_recheck_resolve)
    r.add("GET", "/public/submissions/{sid}", get_public)
    r.add("GET", "/submissions/{sid}/pages/{pid}/review-text", get_review_text)

    r.add("POST", "/exam/rounds", exam_create_round)
    r.add("GET", "/exam/rounds", exam_list_rounds)
    r.add("GET", "/exam/rounds/{rid}", exam_get_round)
    r.add("GET", "/exam/rounds/{rid}/board", exam_round_board)
    r.add("GET", "/exam/rounds/{rid}/eligibility", exam_eligibility)
    r.add("POST", "/exam/rounds/{rid}/applications", exam_apply)
    r.add("POST", "/exam/rounds/{rid}/fill", exam_fill)
    r.add("POST", "/exam/rounds/{rid}/reconcile", exam_reconcile)
    r.add("POST", "/exam/applications/{aid}/cancel", exam_cancel)
    r.add("POST", "/exam/notices/{nid}/confirm", exam_confirm)
    r.add("GET", "/exam/my", exam_my)
    # 交卷对账与送评交接
    r.add("POST", "/exam/rounds/{rid}/records", upload_records)
    r.add("GET", "/exam/rounds/{rid}/records", get_records)
    r.add("GET", "/exam/rounds/{rid}/reconciliation", get_reconciliation)
    r.add("POST", "/exam/rounds/{rid}/handovers", post_handover)
    r.add("GET", "/exam/handovers", list_handovers)
    r.add("GET", "/exam/handovers/{hid}", get_handover)
    r.add("POST", "/exam/handovers/{hid}/sign", sign_handover)
    r.add("POST", "/exam/handovers/{hid}/withdraw", withdraw_handover)
    r.add("POST", "/exam/handovers/{hid}/return", return_handover)
    r.add("GET", "/exam/my/handovers", my_handovers)

    # 实操报考资格证明：申请签发 / 看板待办 / 同步发件箱 / 学员本人结果
    r.add("POST", "/certs/applications", cert_apply)
    r.add("GET", "/certs/board", cert_board)
    r.add("POST", "/certs/sync", cert_sync)
    r.add("POST", "/certs/reconcile", cert_reconcile)
    r.add("GET", "/certs/my", cert_my)
    r.add("GET", "/certs/{cert_no}", cert_detail)

    # 简短别名路径（同一套处理器），方便不使用 /exam 前缀的调用方。
    r.add("POST", "/rounds", exam_create_round)
    r.add("GET", "/rounds", exam_list_rounds)
    r.add("GET", "/rounds/{rid}", exam_get_round)
    r.add("GET", "/rounds/{rid}/board", exam_round_board)
    r.add("GET", "/rounds/{rid}/eligibility", exam_eligibility)
    r.add("POST", "/rounds/{rid}/applications", exam_apply)
    r.add("POST", "/rounds/{rid}/fill", exam_fill)
    r.add("POST", "/rounds/{rid}/reconcile", exam_reconcile)
    r.add("POST", "/applications/{aid}/cancel", exam_cancel)
    r.add("POST", "/notices/{nid}/confirm", exam_confirm)
    r.add("GET", "/my/rounds", exam_my)
    return r


ROUTER = build_router()


class App:
    def __init__(self, repo: Repository) -> None:
        self.repo = repo

    def principal(self, headers) -> Principal:
        auth = headers.get("Authorization", "") or ""
        parts = auth.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            acc = self.repo.by_token(parts[1])
            if acc is not None:
                return Principal(acc.id, acc.role, acc.display_name)
        raise unauthorized()

    def handle(self, method: str, path: str, headers, query, payload) -> tuple[int, dict]:
        handler, params = ROUTER.match(method, path)
        if handler is None:
            raise ApiError(404, "no_route", "没有这个接口")
        body = dict(payload or {})
        body.update({k: v[0] for k, v in query.items() if v})
        with self.repo.lock:
            result = handler(self.repo, self.principal(headers), params, body)
            # 每个请求在同一把锁内落一次快照：重启后可从最后一个一致状态续办。
            if getattr(self.repo, "state_path", None):
                self.repo.persist()
            return result

    def handler_class(self):
        app = self

        class RequestHandler(BaseHTTPRequestHandler):
            server_version = "ArchReview/1.0"
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):  # 测试时安静
                pass

            def _read(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if not raw:
                    return {}
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise bad_request("invalid_json", "请求体必须是 JSON")
                if not isinstance(data, dict):
                    raise bad_request("invalid_json", "请求体必须是 JSON 对象")
                return data

            def _respond(self, method):
                parsed = urlparse(self.path)
                try:
                    status, payload = app.handle(
                        method, parsed.path, self.headers,
                        parse_qs(parsed.query), self._read() if method != "GET" else {})
                except ApiError as err:
                    status, payload = err.status, err.as_dict()
                except Exception as exc:  # 不泄露栈，但保留可诊断信息
                    status, payload = 500, {"error": {
                        "code": "internal", "message": "内部错误",
                        "details": {"type": type(exc).__name__}}}
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._respond("GET")

            def do_POST(self):
                self._respond("POST")

        return RequestHandler


def serve(repo: Repository, host: str = "127.0.0.1", port: int = 8000):
    app = App(repo)
    httpd = ThreadingHTTPServer((host, port), app.handler_class())
    httpd.daemon_threads = True
    return httpd
