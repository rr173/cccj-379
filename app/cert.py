"""实操报考资格证明：校内服务侧的申请签发、依据冻结、失效联动与待办发件箱。

角色与边界
----------
* 校内继续用既有点评/排考服务管理成绩与复评（``app.grading`` / ``app.exam``）；
  本模块只负责“按排考轮次 + 学员”申请资格证明，并把登记/失效消息可靠地投递给
  独立运行的外部核验台（``app.console``，另一个 HTTP 进程、另一份数据）。
* 受理时按该轮现有报名资格口径（:func:`app.exam.evaluate_entry`）判定，并把
  支撑资格的**已发布成绩记录**逐条冻结进证明（结果 id / 分数 / 版本 / 发布时间）。
* 申请号 ``request_id`` 幂等：同号同内容继续办理同一次签发；同号不同内容 409。
* 同轮同一学员已有“尚无失效事由”的受理记录时，拒绝另一申请号。
* 任一冻结依据进入复评（开出 open 工单）或被新结果替代（``superseded_by``），
  立即给证明登记失效事由并生成一条失效待办——即使分数没变、即使登记响应尚未收到。
* 与核验台之间用**稳定消息号 + 发件箱 FIFO + 幂等重试**：消息落盘后才可发送；
  响应丢失/进程重启后原样重发，核验台按消息号与证号去重，保住证号与历史。

本模块不直接起 HTTP 服务；路由在 ``app.api``，核验台客户端是 :class:`ConsoleClient`。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

from . import exam
from .errors import bad_request, conflict, forbidden, not_found
from .model import Principal
from .store import Repository, Seq

# ---------------------------------------------------------------- 状态常量

# 校方侧办理阶段（记录的是“我方已确认/已发起”的处理进度；核验台状态以其确认记录为准）。
ST_REGISTER_PENDING = "register_pending"   # 已受理发号，登记消息尚未得到核验台确认
ST_REGISTERED = "registered"               # 核验台已确认登记，证号可向学员交付
ST_INVALID_PENDING = "invalid_pending"     # 已有失效事由，失效消息待核验台确认
ST_INVALID = "invalid"                    # 核验台已确认失效（终态，证号保留可查）

OUT_PENDING = "pending"
OUT_CONFIRMED = "confirmed"

KIND_REGISTER = "register"
KIND_INVALIDATE = "invalidate"

DEFAULT_CONSOLE_TOKEN = "tok-console-ingest"
DEFAULT_CONSOLE_TIMEOUT = 5.0

_COURSE_ROLES = frozenset({"course", "mock"})


# ---------------------------------------------------------------- 领域对象


@dataclass
class FrozenBasis:
    """受理时固定下来的一条支撑成绩（指向不可变的已发布结果记录）。"""

    submission_id: str
    page_id: str
    item_id: str
    min_score: float
    result_id: str
    score: float
    max_score: float
    version: int
    published_at: str

    def as_dict(self) -> dict:
        return {
            "submission": self.submission_id, "page": self.page_id,
            "item": self.item_id, "min_score": self.min_score,
            "result": self.result_id, "score": self.score,
            "max": self.max_score, "published_version": self.version,
            "published_at": self.published_at,
        }


@dataclass
class Cert:
    """一张资格证明的校内受理记录（证号在受理时即分配，重试/重启不变）。"""

    cert_no: str
    request_id: str
    round_id: str
    round_title: str
    student_id: str
    student_name: str
    subject_seq: int                 # 同(轮次,学员)内的受理序号：新证序号更大
    issued_at: str                    # 签发日期（受理时刻；对外查询只返回这个日期）
    accepted_by: str
    basis: list[FrozenBasis]
    eligibility: dict
    request_content: dict
    stage: str = ST_REGISTER_PENDING
    register_confirmed: bool = False  # 核验台是否已确认登记（决定能否向学员交付证号）
    register_confirmed_at: str = ""
    invalid_reason: str = ""          # 首个失效事由代码；空串表示尚无失效事由
    invalidated_at: str = ""          # 校方确认失效时刻（收到核验台确认）
    console_invalidated_at: str = ""
    register_message_id: str = ""
    invalidate_message_id: str = ""
    invalid_events: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    def add_event(self, at: str, kind: str, **detail) -> None:
        self.events.append({"at": at, "kind": kind, **detail})

    def to_view(self, *, reveal: bool = True) -> dict:
        return cert_view(self, reveal=reveal)


@dataclass
class OutboxMessage:
    """一条发往核验台的可靠消息；id 即幂等消息号 ``MSG-####``。"""

    id: str
    kind: str                         # register / invalidate
    cert_no: str
    body: dict
    status: str = OUT_PENDING
    attempts: int = 0
    last_error: str = ""
    created_at: str = ""
    updated_at: str = ""
    confirmed_at: str = ""


class CertState:
    """挂在 :class:`Repository` 上的全部证明与发件箱记录及序列。"""

    def __init__(self) -> None:
        self.certs: dict[str, Cert] = {}
        self.by_request: dict[str, str] = {}      # request_id -> cert_no
        self.outbox: dict[str, OutboxMessage] = {}
        self.subject_seq: dict[str, int] = {}     # "round|student" -> 最大受理序号
        self.cert_seq = Seq("CERT")
        self.msg_seq = Seq("MSG")
        # 运行时依赖（不进快照）：核验台 HTTP 客户端。
        self.client: Optional["ConsoleClient"] = None

    def configure(self, base_url: str = "", token: str = DEFAULT_CONSOLE_TOKEN,
                  timeout: float = DEFAULT_CONSOLE_TIMEOUT) -> None:
        if base_url:
            self.client = ConsoleClient(base_url, token, timeout)
        else:
            self.client = None


# ---------------------------------------------------------------- 核验台客户端


class ConsoleUnavailable(RuntimeError):
    """核验台连不上、超时或连接被中断（请求是否已被对方写入未知，必须重试）。"""


class ConsoleClient:
    """极简 JSON HTTP 客户端：传输错误抛 :class:`ConsoleUnavailable`；

    核验台返回的 4xx/5xx JSON 响应原样返回 ``(status, body)``，由发件箱决定重试策略。
    """

    def __init__(self, base_url: str, token: str, timeout: float = DEFAULT_CONSOLE_TIMEOUT):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        url = self.base_url + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8") or "{}")
        except urllib.error.HTTPError as err:
            try:
                payload = json.loads(err.read().decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = {}
            return err.code, payload
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise ConsoleUnavailable("%s %s: %s" % ("POST", path, exc)) from exc


# ---------------------------------------------------------------- 权限与校验


def _need_course(principal: Principal) -> None:
    if principal.role not in _COURSE_ROLES:
        raise forbidden("只有课程组可以申请签发资格证明")


def _need_student(principal: Principal) -> None:
    if principal.role != "student":
        raise forbidden("学员只能查看自己的办理结果")


def _get_cert(state: CertState, cert_no: str) -> Cert:
    cert = state.certs.get(cert_no)
    if cert is None:
        raise not_found("证明 %s 不存在" % cert_no)
    return cert


# ---------------------------------------------------------------- 申请签发


def apply_cert(repo: Repository, principal: Principal,
               payload: dict) -> tuple[Cert, bool]:
    """课程组以“轮次 + 学员”为单位申请签发。返回 ``(证明, 是否本次新建)``。

    同一 ``request_id`` 且内容（轮次+学员）一致时返回同一张证明（200，created=False）；
    同号改内容 → 409 ``request_conflict``；同轮同生已有无失效事由的受理记录 →
    409 ``cert_exists``；受理时资格不满足 → 409 ``not_eligible``。
    """
    _need_course(principal)
    payload = payload or {}
    request_id = str(payload.get("request_id") or payload.get("requestId")
                     or payload.get("申请号") or "").strip()
    rid = str(payload.get("round_id") or payload.get("round")
              or payload.get("roundId") or "").strip()
    sid = str(payload.get("student_id") or payload.get("student")
              or payload.get("studentId") or "").strip()
    if not request_id:
        raise bad_request("request_id_required",
                          "申请签发必须提供 request_id（同一申请号重复发送用于幂等）")
    if not rid:
        raise bad_request("round_required", "必须指定排考轮次 round_id")
    if not sid:
        raise bad_request("student_required", "必须指定学员 student_id")

    with repo.lock:
        state = repo.certs
        rnd = repo.exam.rounds.get(rid)
        if rnd is None:
            raise not_found("排考轮次 %s 不存在" % rid)
        entry = rnd.roster.get(sid)
        if entry is None:
            raise bad_request("student_not_in_round",
                              "学员 %s 不在轮次 %s 的报名名单中" % (sid, rid),
                              round=rid, student=sid)

        content = {"round_id": rid, "student_id": sid}

        # 1) 申请号幂等：同号同内容继续办理同一次签发。
        existing_no = state.by_request.get(request_id)
        if existing_no is not None:
            cert = state.certs[existing_no]
            if cert.request_content != content:
                raise conflict(
                    "request_conflict",
                    "同一申请号 %s 对应了不同内容：原申请为轮次 %s / 学员 %s，"
                    "本次为轮次 %s / 学员 %s" % (
                        request_id, cert.request_content.get("round_id"),
                        cert.request_content.get("student_id"), rid, sid),
                    request_id=request_id, existing=cert.request_content,
                    submitted=content, cert_no=cert.cert_no)
            cert.add_event(exam.now_iso(repo), "application_replayed",
                           request_id=request_id)
            return cert, False

        # 2) 同轮同一学员：已有“尚无失效事由”的受理记录时，拒绝另一申请号。
        active = [c for c in state.certs.values()
                  if c.round_id == rid and c.student_id == sid
                  and not c.invalid_reason]
        if active:
            cur = sorted(active, key=lambda c: (c.issued_at, c.cert_no))[-1]
            raise conflict(
                "cert_exists",
                "轮次 %s 学员 %s 已有受理记录 %s（办理阶段 %s）且尚无失效事由，"
                "不能用另一个申请号重复签发；请等待原证明失效后再重新申请"
                % (rid, sid, cur.cert_no, cur.stage),
                cert_no=cur.cert_no, stage=cur.stage,
                request_id=cur.request_id, invalid_reason=cur.invalid_reason or None)

        # 3) 按这轮现有报名资格判定（与排考报名同一口径）。
        eligibility = exam.evaluate_entry(repo, entry)
        if not eligibility["eligible"]:
            raise conflict("not_eligible",
                           "受理时该学员不满足本轮现有报名资格，不能签发资格证明；"
                           "待成绩发布/复评结束且达标后可重新申请",
                           eligibility=eligibility)

        at = exam.now_iso(repo)
        cert_no = state.cert_seq.next()
        subject_key = "%s|%s" % (rid, sid)
        subject_seq = state.subject_seq.get(subject_key, 0) + 1
        state.subject_seq[subject_key] = subject_seq

        # 4) 固定受理时支撑资格的已发布成绩记录（逐条冻结，之后只认这些结果 id）。
        basis: list[FrozenBasis] = []
        for req in entry.requirements:
            result = exam.current_published_result(
                repo.submissions[req.submission_id], req.page_id, req.item_id)
            if result is None:  # 资格判定刚通过，理论上不可能；防御性处理。
                raise conflict("not_eligible",
                               "题项 %s/%s 缺少当前已发布成绩，不能固定依据"
                               % (req.page_id, req.item_id),
                               eligibility=eligibility)
            basis.append(FrozenBasis(
                req.submission_id, req.page_id, req.item_id, float(req.min_score),
                result.id, float(result.score), float(result.max_score),
                int(result.version), result.published_at))

        acc = repo.accounts.get(sid)
        cert = Cert(
            cert_no=cert_no, request_id=request_id, round_id=rid,
            round_title=rnd.title, student_id=sid,
            student_name=acc.display_name if acc else sid,
            subject_seq=subject_seq, issued_at=at, accepted_by=principal.id,
            basis=basis, eligibility=eligibility, request_content=content,
            created_at=at, updated_at=at)
        cert.add_event(at, "accepted", request_id=request_id,
                       subject_seq=subject_seq,
                       basis_result_ids=[b.result_id for b in basis])
        state.certs[cert_no] = cert
        state.by_request[request_id] = cert_no

        # 5) 登记消息进入发件箱（FIFO），由 pump 投递给核验台；证号此时已分配并落盘。
        msg_id = state.msg_seq.next()
        body = {
            "message_id": msg_id,
            "kind": KIND_REGISTER,
            "cert_no": cert_no,
            "request_id": request_id,
            "round_id": rid,
            "round_title": rnd.title,
            "student_id": sid,
            "subject_seq": subject_seq,
            "issued_at": at,
        }
        msg = OutboxMessage(msg_id, KIND_REGISTER, cert_no, body,
                            created_at=at, updated_at=at)
        state.outbox[msg_id] = msg
        cert.register_message_id = msg_id
        return cert, True


# ---------------------------------------------------------------- 成绩变更 → 强制失效


def reconcile_basis(repo: Repository) -> dict:
    """扫描全部仍“尚无失效事由”的证明，检查冻结依据是否进入复评或被替代。

    在成绩发布 / 开复评 / 复评决定落库后、与排考对账同一把锁内调用。
    任一依据命中即把证明置为 ``invalid_pending`` 并生成**一条**失效消息；
    之后再发生的变更只追加历史事件，不重复发消息（失效语义同一）。
    """
    with repo.lock:
        state = repo.certs
        at = exam.now_iso(repo)
        marked: list[dict] = []
        for cert in list(state.certs.values()):
            if cert.invalid_reason:
                continue
            hits: list[dict] = []
            for b in cert.basis:
                sub = repo.submissions.get(b.submission_id)
                if sub is None:
                    hits.append({"code": "basis_missing", "result": b.result_id,
                                 "item": b.item_id})
                    continue
                result = sub.results.get(b.result_id)
                if result is None:
                    hits.append({"code": "basis_missing", "result": b.result_id,
                                 "item": b.item_id})
                    continue
                open_case = next(
                    (rc for rc in sub.rechecks.values()
                     if rc.result_id == b.result_id and rc.status == "open"),
                    None)
                if open_case is not None:
                    hits.append({"code": "recheck_opened", "result": b.result_id,
                                 "item": b.item_id, "recheck": open_case.id,
                                 "page": b.page_id})
                if result.superseded_by:
                    hits.append({"code": "result_superseded",
                                 "result": b.result_id, "item": b.item_id,
                                 "superseded_by": result.superseded_by})
            if not hits:
                continue

            primary = hits[0]["code"]
            cert.invalid_reason = primary
            cert.invalid_events.append({"at": at, "hits": hits})
            if cert.stage in (ST_REGISTER_PENDING, ST_REGISTERED):
                cert.stage = ST_INVALID_PENDING
            cert.updated_at = at
            cert.add_event(at, "invalidation_required", reason=primary, hits=hits,
                           note="支撑成绩进入复评或被替代，证明必须失效"
                                "（即使最终分数不变）")
            if not cert.invalidate_message_id:
                msg_id = state.msg_seq.next()
                body = {
                    "message_id": msg_id,
                    "kind": KIND_INVALIDATE,
                    "cert_no": cert.cert_no,
                    "reason": primary,
                    "reasons": [h["code"] for h in hits],
                    "at": at,
                    "round_id": cert.round_id,
                    "student_id": cert.student_id,
                    "basis_hits": hits,
                }
                msg = OutboxMessage(msg_id, KIND_INVALIDATE, cert.cert_no, body,
                                    created_at=at, updated_at=at)
                state.outbox[msg_id] = msg
                cert.invalidate_message_id = msg_id
            marked.append({"cert_no": cert.cert_no, "student": cert.student_id,
                           "round": cert.round_id, "reason": primary,
                           "message": cert.invalidate_message_id, "hits": hits})
        return {"invalidated": marked}


# ---------------------------------------------------------------- 发件箱投递


def _apply_ack_locked(repo: Repository, msg: OutboxMessage, resp: dict) -> None:
    """核验台确认成功后，把确认结果应用到证明状态（调用方持有 repo.lock）。"""
    cert = repo.certs.certs.get(msg.cert_no)
    if cert is None:
        return
    at = msg.confirmed_at
    if msg.kind == KIND_REGISTER:
        cert.register_confirmed = True
        cert.register_confirmed_at = at
        if cert.stage == ST_REGISTER_PENDING:
            cert.stage = ST_REGISTERED
        cert.add_event(at, "console_registered", message=msg.id,
                       console_status=(resp or {}).get("status"))
    elif msg.kind == KIND_INVALIDATE:
        cert.stage = ST_INVALID
        cert.invalidated_at = cert.invalidated_at or at
        cert.console_invalidated_at = (resp or {}).get("invalidated_at") or ""
        cert.add_event(at, "console_invalidated", message=msg.id,
                       reason=cert.invalid_reason,
                       console_status=(resp or {}).get("status"))
    cert.updated_at = at


def pump_once(repo: Repository, client: Optional[ConsoleClient] = None) -> dict:
    """按 FIFO 投递全部待办消息；遇到传输错误或核验台非 2xx 即停在第一条。

    停在这里的消息保持 ``pending`` 并记录错误，重启/下次 ``sync`` 时原样重发；
    核验台按消息号/证号幂等，因此“对方已写入但回应丢失”不会产生重复登记。
    """
    state = repo.certs
    client = client or state.client
    pending_before = sum(1 for m in state.outbox.values()
                         if m.status == OUT_PENDING)
    if client is None:
        return {"configured": False, "pending": pending_before,
                "processed": [], "failed": [],
                "note": "未配置核验台地址（--verify-url / CERT_VERIFY_URL）"}
    processed: list[dict] = []
    failed: list[dict] = []
    with repo.lock:
        while True:
            msg = next((m for m in state.outbox.values()
                        if m.status == OUT_PENDING), None)
            if msg is None:
                break
            msg.attempts += 1
            msg.updated_at = exam.now_iso(repo)
            path = ("/v1/registrations" if msg.kind == KIND_REGISTER
                    else "/v1/invalidations")
            try:
                status, resp = client.post(path, msg.body)
            except ConsoleUnavailable as exc:
                msg.last_error = "%s" % exc
                failed.append({"message": msg.id, "kind": msg.kind,
                               "cert_no": msg.cert_no, "attempts": msg.attempts,
                               "error": msg.last_error})
                break
            if 200 <= status < 300:
                msg.status = OUT_CONFIRMED
                msg.confirmed_at = exam.now_iso(repo)
                msg.last_error = ""
                _apply_ack_locked(repo, msg, resp if isinstance(resp, dict) else {})
                processed.append({"message": msg.id, "kind": msg.kind,
                                 "cert_no": msg.cert_no, "http": status,
                                 "console_status": (resp or {}).get("status")})
            else:
                code = None
                if isinstance(resp, dict):
                    code = (resp.get("error") or {}).get("code")
                msg.last_error = "核验台返回 %s（%s）" % (status, code or "unknown")
                failed.append({"message": msg.id, "kind": msg.kind,
                               "cert_no": msg.cert_no, "attempts": msg.attempts,
                               "http": status, "code": code,
                               "error": msg.last_error})
                # 顺序/状态冲突同样保留待办：FIFO 下前一条事项确认后重发即可推进。
                break
        pending_after = sum(1 for m in state.outbox.values()
                             if m.status == OUT_PENDING)
        if getattr(repo, "state_path", None):
            repo.persist()
    return {"configured": True, "pending_before": pending_before,
            "pending": pending_after, "processed": processed, "failed": failed}


def start_background_pump(repo: Repository, interval_seconds: float) -> Optional[object]:
    """可选的后台续办线程：周期性 pump；仅在显式配置间隔时启动。"""
    if not interval_seconds or interval_seconds <= 0:
        return None
    import threading
    import time

    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(max(0.2, float(interval_seconds))):
            try:
                pump_once(repo)
            except Exception:  # 后台续办绝不能因单次异常退出
                pass

    thread = threading.Thread(target=_loop, name="cert-pump", daemon=True)
    thread.start()
    return {"thread": thread, "stop": stop}


# ---------------------------------------------------------------- 视图


def cert_view(c: Cert, *, reveal: bool = True) -> dict:
    number = c.cert_no if reveal else (c.cert_no if c.register_confirmed else None)
    return {
        "cert_no": number,
        "request_id": c.request_id,
        "round": {"id": c.round_id, "title": c.round_title},
        "round_id": c.round_id,
        "round_title": c.round_title,
        "student_id": c.student_id,
        "student_name": c.student_name,
        "subject_seq": c.subject_seq,
        "issued_at": c.issued_at,
        "accepted_by": c.accepted_by,
        "stage": c.stage,
        "delivered": c.register_confirmed,
        "register_confirmed": c.register_confirmed,
        "register_confirmed_at": c.register_confirmed_at,
        "status": ("valid" if c.stage == ST_REGISTERED
                   else "invalid" if c.stage == ST_INVALID else "processing"),
        "invalid_reason": c.invalid_reason or None,
        "invalidated_at": c.invalidated_at or None,
        "console_invalidated_at": c.console_invalidated_at or None,
        "basis": [b.as_dict() for b in c.basis],
        "eligibility": c.eligibility,
        "register_message_id": c.register_message_id or None,
        "invalidate_message_id": c.invalidate_message_id or None,
        "invalid_events": c.invalid_events,
        "events": c.events,
        "created_at": c.created_at,
        "updated_at": c.updated_at,
    }


def student_cert_view(c: Cert) -> dict:
    """学员视角：只能看到自己的办理结果；登记确认前不交付证号。"""
    return {
        "cert_no": c.cert_no if c.register_confirmed else None,
        "delivered": c.register_confirmed,
        "round": {"id": c.round_id, "title": c.round_title},
        "issued_at": c.issued_at,
        "stage": c.stage,
        "status": ("valid" if c.stage == ST_REGISTERED
                   else "invalid" if c.stage == ST_INVALID else "processing"),
        "invalid_reason": c.invalid_reason or None,
        "invalidated_at": c.invalidated_at or None,
        "basis": [b.as_dict() for b in c.basis],
        "events": c.events,
    }


def my_certs(repo: Repository, principal: Principal) -> dict:
    _need_student(principal)
    with repo.lock:
        mine = [c for c in repo.certs.certs.values()
                if c.student_id == principal.id]
        mine.sort(key=lambda c: (c.issued_at, c.cert_no))
        return {"student": principal.id,
                "certs": [student_cert_view(c) for c in mine]}


def _message_view(m: OutboxMessage, *, include_body: bool = False) -> dict:
    out = {
        "id": m.id, "kind": m.kind, "cert_no": m.cert_no,
        "status": m.status, "attempts": m.attempts,
        "last_error": m.last_error or None,
        "created_at": m.created_at, "updated_at": m.updated_at,
        "confirmed_at": m.confirmed_at or None,
    }
    if include_body:
        out["body"] = m.body
    return out


def cert_board(repo: Repository) -> dict:
    """课程组看板：全部证明 + 发件箱 + 尚待核验台确认的登记/失效待办。"""
    with repo.lock:
        state = repo.certs
        certs = sorted(state.certs.values(), key=lambda c: (c.issued_at, c.cert_no))
        messages = sorted(state.outbox.values(), key=lambda m: m.id)
        pending = [m for m in messages if m.status == OUT_PENDING]
        counts = {"certs": len(certs), "register_pending": 0, "registered": 0,
                  "invalid_pending": 0, "invalid": 0}
        for c in certs:
            counts[c.stage] = counts.get(c.stage, 0) + 1
        todos = []
        for m in pending:
            cert = state.certs.get(m.cert_no)
            todos.append({
                "message": m.id, "kind": m.kind, "cert_no": m.cert_no,
                "student": cert.student_id if cert else None,
                "round": cert.round_id if cert else None,
                "awaiting": ("console_registration_confirmation"
                             if m.kind == KIND_REGISTER
                             else "console_invalidation_confirmation"),
                "attempts": m.attempts, "last_error": m.last_error or None,
                "created_at": m.created_at, "updated_at": m.updated_at,
            })
        return {
            "console": {
                "configured": state.client is not None,
                "base_url": state.client.base_url if state.client else None,
            },
            "counts": counts,
            "pending_count": len(pending),
            "todos": todos,
            "pending_messages": [_message_view(m) for m in pending],
            "outbox": [_message_view(m, include_body=True) for m in messages],
            "certs": [cert_view(c) for c in certs],
        }


def get_cert_detail(repo: Repository, cert_no: str) -> dict:
    with repo.lock:
        return cert_view(_get_cert(repo.certs, cert_no))
