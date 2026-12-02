"""线下实操考试轮次：报名资格、偏好、补位分配、通知与确认考位。

本模块建立在点评服务的“当前未被替代的已发布成绩 + 复评状态”之上：

* 开轮时课程组登记可报名学员、每人各指定题项的分数线，以及每场的
  开始/结束时间、工位、考官。每场一人；同工位或同考官的场次时间重叠即非法
  （首尾相接允许）。
* 学员用自己的账号按受理顺序之前的偏好提交场次；同一轮只有一份有效申请。
* 资格 = 每个指定题项都存在当前（未被替代）的已发布成绩、没有进行中的复评、
  且分数达到分数线。
* 补位在同一把全局锁内完成：先做时间清理与资格复核，保留尚有效的通知和
  已确认考位，再用带层级目标的匹配器“先尽量多安排，再按受理顺序保靠前学员，
  最后按同一顺序满足偏好”。
* 通知带本轮时长 TTL：到期或场次开考即失效；确认幂等（同一通知重试返回同一
  确认记录及其当前状态）。
* 成绩/复评变更通过 :func:`reconcile_all` 立即终止失去资格者的等待申请、
  未兑现通知与开考前的已确认考位并释放占用；开考后的历史确认不撤销。

所有时间字段都是带时区的 ISO 字符串；测试可在 ``repo.clock`` 上注入时钟。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from .errors import bad_request, conflict, forbidden, not_found
from .model import Principal
from .store import Repository, Seq, now as _store_now

# ---------------------------------------------------------------- 状态常量

ROUND_ACTIVE = "active"

APP_WAITING = "waiting"        # 已报名，排队等待补位
APP_OFFERED = "offered"        # 已获通知，尚未确认
APP_CONFIRMED = "confirmed"    # 已确认考位
APP_CANCELLED = "cancelled"    # 学员主动取消（终态）
APP_EXPIRED = "expired"        # 通知到期/开考失效，本次申请结束（终态）
APP_TERMINATED = "terminated"  # 失去资格，申请被终止（终态）

ACTIVE_APP_STATUSES = frozenset({APP_WAITING, APP_OFFERED, APP_CONFIRMED})
CLOSED_APP_STATUSES = frozenset({APP_CANCELLED, APP_EXPIRED, APP_TERMINATED})

NOTICE_OFFERED = "offered"
NOTICE_CONFIRMED = "confirmed"
NOTICE_EXPIRED = "expired"
NOTICE_CANCELLED = "cancelled"
NOTICE_REVOKED = "revoked"

CONF_CONFIRMED = "confirmed"
CONF_CANCELLED = "cancelled"
CONF_REVOKED = "revoked"
CONF_FINISHED = "finished"

DEFAULT_TTL_SECONDS = 900

_COURSE_ROLES = frozenset({"course", "mock"})


# ---------------------------------------------------------------- 领域对象


@dataclass
class Requirement:
    """学员必须通过的一个指定题项及其分数线。"""

    submission_id: str
    page_id: str
    item_id: str
    min_score: float

    def as_dict(self) -> dict:
        return {"submission": self.submission_id, "page": self.page_id,
                "item": self.item_id, "min_score": self.min_score}


@dataclass
class Session:
    id: str
    round_id: str
    start_at: str
    end_at: str
    desk: str
    examiner: str
    label: str = ""

    @property
    def start_dt(self) -> datetime:
        return parse_ts(self.start_at)

    @property
    def end_dt(self) -> datetime:
        return parse_ts(self.end_at)

    def as_dict(self) -> dict:
        return {"id": self.id, "start_at": self.start_at, "end_at": self.end_at,
                "desk": self.desk, "examiner": self.examiner,
                "label": self.label or None}


@dataclass
class RosterEntry:
    student_id: str
    requirements: list[Requirement]
    display_name: str = ""

    def as_dict(self) -> dict:
        return {"student_id": self.student_id,
                "display_name": self.display_name or self.student_id,
                "requirements": [r.as_dict() for r in self.requirements]}


@dataclass
class Application:
    id: str
    round_id: str
    student_id: str
    accept_seq: int                 # 本轮报名受理顺序，从 1 开始（重新报名取新号）
    preferences: list[str]          # 场次 id，按偏好从高到低
    status: str = APP_WAITING
    created_at: str = ""
    updated_at: str = ""
    current_notice_id: Optional[str] = None
    close_reason: Optional[str] = None
    events: list[dict] = field(default_factory=list)

    def add_event(self, at: str, kind: str, **detail) -> None:
        self.events.append({"at": at, "kind": kind, **detail})


@dataclass
class Notice:
    id: str
    round_id: str
    application_id: str
    student_id: str
    session_id: str
    rank: int                        # 命中的是该生第几偏好（0 起）
    issued_at: str
    expires_at: str
    status: str = NOTICE_OFFERED
    confirmation_id: Optional[str] = None
    closed_at: Optional[str] = None
    close_reason: Optional[str] = None


@dataclass
class Confirmation:
    id: str
    notice_id: str
    round_id: str
    application_id: str
    student_id: str
    session_id: str
    confirmed_at: str
    status: str = CONF_CONFIRMED
    closed_at: Optional[str] = None
    close_reason: Optional[str] = None


@dataclass
class FillAllocation:
    application_id: str
    student_id: str
    session_id: str
    notice_id: str
    rank: int


@dataclass
class FillBatch:
    id: str
    round_id: str
    at: str
    by: str
    allocations: list[FillAllocation] = field(default_factory=list)
    remaining_waiting: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "id": self.id, "round": self.round_id, "at": self.at, "by": self.by,
            "allocated": [
                {"application": a.application_id, "student": a.student_id,
                 "session": a.session_id, "notice": a.notice_id, "rank": a.rank + 1}
                for a in self.allocations],
            "remaining_waiting": list(self.remaining_waiting),
            "allocated_count": len(self.allocations),
        }


@dataclass
class ExamRound:
    id: str
    title: str
    notice_ttl_seconds: int
    created_at: str
    created_by: str
    roster: dict[str, RosterEntry] = field(default_factory=dict)
    sessions: dict[str, Session] = field(default_factory=dict)
    accept_counter: int = 0
    status: str = ROUND_ACTIVE
    # 交卷对账/送评交接的三类工作人员：监考上传员、收卷上传员、评分组接收人。
    # 三者使用现有 staff 账号，且同轮互不相同。
    handover_staff: dict[str, str] = field(default_factory=dict)

    def next_accept_seq(self) -> int:
        self.accept_counter += 1
        return self.accept_counter


class ExamState:
    """挂在 :class:`Repository` 上的全部排考记录与 id 序列。"""

    def __init__(self) -> None:
        self.rounds: dict[str, ExamRound] = {}
        self.applications: dict[str, Application] = {}
        self.notices: dict[str, Notice] = {}
        self.confirmations: dict[str, Confirmation] = {}
        self.fill_batches: dict[str, FillBatch] = {}
        # 交卷对账与送评交接（app.handover）：来源修订、上传批次、交接单。
        self.records: dict[str, object] = {}
        self.record_batches: dict[str, object] = {}
        self.handovers: dict[str, object] = {}
        self.round_seq = Seq("RND")
        self.session_seq = Seq("SES")
        self.app_seq = Seq("APP")
        self.notice_seq = Seq("NTF")
        self.conf_seq = Seq("CFM")
        self.fill_seq = Seq("FILL")
        self.record_seq = Seq("REC")
        self.record_batch_seq = Seq("REB")
        self.handover_seq = Seq("HAND")


# ---------------------------------------------------------------- 时间工具


def now_dt(repo: Repository) -> datetime:
    clock = getattr(repo, "clock", None)
    if callable(clock):
        value = clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.replace(microsecond=0).isoformat()


def now_iso(repo: Repository) -> str:
    return iso(now_dt(repo))


def parse_ts(value) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _pick(raw: dict, *keys, default=None):
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            return raw[key]
    return default


# ---------------------------------------------------------------- 权限


def _need_course(principal: Principal) -> None:
    if principal.role not in _COURSE_ROLES:
        raise forbidden("只有课程组可以组织补位与登记轮次")


def _need_student(principal: Principal) -> None:
    if principal.role != "student":
        raise forbidden("只有学员本人可以报名与确认")


def _get_round(state: ExamState, round_id: str) -> ExamRound:
    rnd = state.rounds.get(round_id)
    if rnd is None:
        raise not_found("轮次 %s 不存在" % round_id)
    return rnd


# ---------------------------------------------------------------- 资格判定


def current_published_result(submission, page_id: str, item_id: str):
    """该题项当前未被替代的已发布成绩（与点评服务同一口径）。"""
    for result in submission.results.values():
        if (result.page_id == page_id and result.item_id == item_id
                and result.superseded_by is None):
            return result
    return None


def evaluate_requirement(repo: Repository, req: Requirement) -> dict:
    sub = repo.submissions.get(req.submission_id)
    base = {"submission": req.submission_id, "page": req.page_id,
            "item": req.item_id, "min_score": req.min_score}
    if sub is None:
        return {**base, "eligible": False, "status": "submission_missing",
                "message": "指定的提交不存在"}
    page = sub.pages.get(req.page_id)
    if page is None:
        return {**base, "eligible": False, "status": "page_missing",
                "message": "指定的题页不存在"}
    if page.item(req.item_id) is None:
        return {**base, "eligible": False, "status": "item_missing",
                "message": "题页上没有该题项"}
    result = current_published_result(sub, req.page_id, req.item_id)
    if result is None:
        return {**base, "eligible": False, "status": "not_published",
                "message": "必需题项尚无当前已发布成绩"}
    open_cases = [c for c in sub.rechecks.values()
                  if c.status == "open" and c.page_id == req.page_id
                  and c.item_id == req.item_id]
    if open_cases:
        case = sorted(open_cases, key=lambda c: c.created_at)[-1]
        return {**base, "eligible": False, "status": "recheck_open",
                "message": "相关题项正在复评，暂不能报名",
                "result": result.id, "score": result.score, "max": result.max_score,
                "recheck": case.id}
    passed = result.score + 1e-9 >= float(req.min_score)
    return {**base, "eligible": passed,
            "status": "passed" if passed else "below_line",
            "message": "" if passed else "成绩 %g 未达到分数线 %g" % (
                result.score, req.min_score),
            "result": result.id, "score": result.score, "max": result.max_score,
            "published_at": result.published_at}


def evaluate_entry(repo: Repository, entry: RosterEntry) -> dict:
    rows = [evaluate_requirement(repo, req) for req in entry.requirements]
    return {"student_id": entry.student_id,
            "eligible": all(r["eligible"] for r in rows),
            "requirements": rows}


# ---------------------------------------------------------------- 建轮校验


def _parse_ttl(raw: dict) -> int:
    if "notice_ttl_seconds" in raw and raw["notice_ttl_seconds"] not in (None, ""):
        try:
            ttl = int(raw["notice_ttl_seconds"])
        except (TypeError, ValueError):
            raise bad_request("bad_ttl", "通知保留时长必须是秒数整数")
    elif "notice_ttl_minutes" in raw and raw["notice_ttl_minutes"] not in (None, ""):
        try:
            ttl = int(round(float(raw["notice_ttl_minutes"]) * 60))
        except (TypeError, ValueError):
            raise bad_request("bad_ttl", "通知保留时长必须是分钟数")
    elif "ttl_seconds" in raw and raw["ttl_seconds"] not in (None, ""):
        try:
            ttl = int(raw["ttl_seconds"])
        except (TypeError, ValueError):
            raise bad_request("bad_ttl", "通知保留时长必须是秒数整数")
    else:
        ttl = DEFAULT_TTL_SECONDS
    if ttl <= 0:
        raise bad_request("bad_ttl", "通知保留时长必须为正数")
    return ttl


def _parse_requirement(raw: dict, student_id: str) -> Requirement:
    sid = _pick(raw, "submission", "submission_id", "sid", "提交", "提交号")
    pid = _pick(raw, "page", "page_id", "pid", "题页")
    iid = _pick(raw, "item", "item_id", "iid", "题项")
    line = _pick(raw, "min_score", "score_line", "threshold", "pass_score",
                 "line", "分数线")
    if not sid:
        raise bad_request("requirement_submission_required",
                          "学员 %s 的要求缺少 submission" % student_id)
    if not iid:
        raise bad_request("requirement_item_required",
                          "学员 %s 的要求缺少题项" % student_id)
    if line is None:
        raise bad_request("score_line_required",
                          "学员 %s 的题项 %s 缺少分数线" % (student_id, iid))
    try:
        line_f = float(line)
    except (TypeError, ValueError):
        raise bad_request("bad_score_line", "分数线必须是数字", item=iid)
    if line_f < 0:
        raise bad_request("bad_score_line", "分数线不能为负", item=iid)
    # page 可省略：若该提交只有一个题页且含该题项，则由 _resolve_requirement_page 定位。
    return Requirement(str(sid), str(pid or ""), str(iid), line_f)


def _resolve_requirement_page(repo: Repository, req: Requirement) -> Requirement:
    if req.page_id:
        return req
    sub = repo.submissions.get(req.submission_id)
    if sub is None:
        return req  # 资格判定时再报 submission_missing
    pages_with_item = [p for p in sub.pages.values() if p.item(req.item_id)]
    if len(pages_with_item) == 1:
        return Requirement(req.submission_id, pages_with_item[0].id,
                          req.item_id, req.min_score)
    if not pages_with_item:
        return req
    raise bad_request("ambiguous_item_page",
                      "题项 %s 出现在多个题页，请显式指定 page" % req.item_id,
                      item=req.item_id, pages=[p.id for p in pages_with_item])


def _parse_session(raw: dict, state: ExamState, round_id: str) -> Session:
    start_raw = _pick(raw, "start_at", "start_time", "start", "begin",
                      "开始时间", "开始")
    end_raw = _pick(raw, "end_at", "end_time", "end", "finish", "结束时间", "结束")
    if not start_raw or not end_raw:
        raise bad_request("session_time_required", "每场必须给出开始与结束时间")
    try:
        start = parse_ts(start_raw)
        end = parse_ts(end_raw)
    except (ValueError, TypeError):
        raise bad_request("bad_session_time", "时间必须是 ISO 8601 格式")
    if end <= start:
        raise bad_request("bad_session_time", "结束时间必须晚于开始时间")
    desk = str(_pick(raw, "desk", "workstation", "desk_id", "工位", "工位号") or "").strip()
    examiner = str(_pick(raw, "examiner", "examiner_id", "examiner_name", "考官",
                         "考官id") or "").strip()
    if not desk:
        raise bad_request("desk_required", "每场必须登记工位")
    if not examiner:
        raise bad_request("examiner_required", "每场必须登记考官")
    label = str(_pick(raw, "label", "title", "name", "场次名称") or "").strip()
    return Session(state.session_seq.next(), round_id, iso(start), iso(end),
                   desk, examiner, label)


def validate_session_resources(sessions: list[Session]) -> None:
    """同工位/同考官的时间区间不得重叠；首尾相接（end == start）允许。"""
    for resource_kind in ("desk", "examiner"):
        groups: dict[str, list[Session]] = {}
        for s in sessions:
            key = getattr(s, resource_kind)
            groups.setdefault(key, []).append(s)
        for resource, rows in groups.items():
            rows.sort(key=lambda s: s.start_dt)
            for i in range(len(rows)):
                for j in range(i + 1, len(rows)):
                    a, b = rows[i], rows[j]
                    if a.start_dt >= b.end_dt:
                        continue
                    if b.start_dt >= a.end_dt:
                        continue
                    raise conflict(
                        "resource_overlap",
                        "同一%s「%s」的场次时间重叠：%s [%s ~ %s] 与 %s [%s ~ %s]；"
                        "首尾相接可以，重叠不行" % (
                            "工位" if resource_kind == "desk" else "考官",
                            resource, a.id, a.start_at, a.end_at,
                            b.id, b.start_at, b.end_at),
                        resource_kind=resource_kind, resource=resource,
                        sessions=[a.id, b.id])


# ---------------------------------------------------------------- 交卷对账/送评交接


def round_reconciliation(repo: Repository, principal: Principal,
                         round_id: str) -> dict:
    """教务查看本轮逐人交卷对账（能否送评、采用的来源修订、阻塞原因）。"""
    from . import handover
    return handover.reconcile(repo, principal, round_id)


def board_handover_view(repo: Repository, rnd: ExamRound) -> dict:
    from . import handover
    handover.refresh_handovers(repo)
    items = sorted((ho for ho in repo.exam.handovers.values()
                    if ho.round_id == rnd.id), key=lambda h: (h.created_at, h.id))
    return {"handover_staff": dict(getattr(rnd, "handover_staff", {}) or {}),
            "handover_counts": handover._handover_counts(items),
            "handovers": [ho.as_dict() for ho in items]}


# ---------------------------------------------------------------- 建轮 / 列表


def create_round(repo: Repository, principal: Principal, payload: dict) -> ExamRound:
    _need_course(principal)
    payload = payload or {}
    with repo.lock:
        state = repo.exam
        title = str(payload.get("title") or payload.get("name")
                    or "线下实操考试轮次").strip()
        ttl = _parse_ttl(payload)
        roster_raw = payload.get("roster")
        sessions_raw = payload.get("sessions")
        if not isinstance(roster_raw, list) or not roster_raw:
            raise bad_request("roster_required", "开轮必须登记至少一名可报名学员")
        if not isinstance(sessions_raw, list) or not sessions_raw:
            raise bad_request("sessions_required", "开轮必须登记至少一个场次")

        rnd = ExamRound(state.round_seq.next(), title, ttl, now_iso(repo),
                        principal.id)
        for raw in roster_raw:
            if not isinstance(raw, dict):
                raise bad_request("roster_entry_bad", "名单条目必须是对象")
            student_id = str(_pick(raw, "student_id", "student", "studentId",
                                   "id", "student_account", "学员") or "").strip()
            if not student_id:
                raise bad_request("student_required", "名单条目缺少学员账号 id")
            display = str(_pick(raw, "display_name", "name", "display",
                                "学员姓名") or "").strip()
            acc = repo.accounts.get(student_id)
            if acc is None:
                # 课程组登记学员即开通其账号；令牌沿用本服务的确定性约定 tok-<id>。
                acc = repo.add_account(student_id, "student", display or student_id)
            elif acc.role != "student":
                raise bad_request("bad_student_account",
                                  "账号 %s 的角色是 %s，不能作为学员报名"
                                  % (student_id, acc.role), student=student_id)
            elif display:
                acc.display_name = display
            reqs_raw = raw.get("requirements") or raw.get("items") or []
            if not isinstance(reqs_raw, list) or not reqs_raw:
                raise bad_request("requirements_required",
                                  "学员 %s 必须登记至少一个必需题项与分数线"
                                  % student_id)
            reqs = []
            for rraw in reqs_raw:
                if not isinstance(rraw, dict):
                    raise bad_request("requirement_bad", "题项要求必须是对象")
                req = _parse_requirement(rraw, student_id)
                req = _resolve_requirement_page(repo, req)
                reqs.append(req)
            rnd.roster[student_id] = RosterEntry(student_id, reqs,
                                                 acc.display_name)

        sessions = [_parse_session(raw, state, rnd.id)
                    for raw in sessions_raw if isinstance(raw, dict)]
        if len(sessions) != len(sessions_raw):
            raise bad_request("session_bad", "场次条目必须是对象")
        validate_session_resources(sessions)
        for s in sessions:
            rnd.sessions[s.id] = s

        # 交卷对账/送评交接的工作人员（可选；不登记则不启用交接）。
        from .handover import parse_upload_staff, validate_upload_staff
        staff = parse_upload_staff(payload)
        if staff:
            rnd.handover_staff = validate_upload_staff(repo, staff)

        state.rounds[rnd.id] = rnd
        return rnd


def list_rounds(repo: Repository) -> list[ExamRound]:
    return sorted(repo.exam.rounds.values(), key=lambda r: r.created_at)


# ---------------------------------------------------------------- 报名


def _parse_preferences(rnd: ExamRound, raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, dict):
        raw = raw.get("preferences") or raw.get("sessions") or []
    if not isinstance(raw, list):
        raise bad_request("bad_preferences", "preferences 必须是场次 id 列表")
    prefs: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            sid = _pick(item, "session", "session_id", "id", "场次")
            rank = item.get("rank")
            if rank is not None:
                # 允许 {session, rank}，但顺序仍以数组顺序为准；rank 仅校验。
                try:
                    if int(rank) < 1:
                        raise ValueError
                except (TypeError, ValueError):
                    raise bad_request("bad_preference_rank", "偏好序号必须为正整数")
        else:
            sid = item
        sid = str(sid or "").strip()
        if not sid:
            raise bad_request("bad_preference", "偏好场次 id 不能为空")
        if sid not in rnd.sessions:
            raise bad_request("unknown_session",
                              "偏好里有不属于本轮的场次：%s" % sid, session=sid)
        if sid in seen:
            raise bad_request("duplicate_preference",
                              "同一场次在偏好中重复：%s" % sid, session=sid)
        seen.add(sid)
        prefs.append(sid)
    return prefs


def submit_application(repo: Repository, principal: Principal, round_id: str,
                        preferences) -> Application:
    _need_student(principal)
    with repo.lock:
        state = repo.exam
        rnd = _get_round(state, round_id)
        reconcile_all(repo)  # 先清理过期/失格状态，保证受理依据一致
        entry = rnd.roster.get(principal.id)
        if entry is None:
            raise forbidden("课程组没有把你登记进本轮名单，不能报名")
        mine = [a for a in state.applications.values()
                if a.round_id == rnd.id and a.student_id == principal.id]
        active = [a for a in mine if a.status in ACTIVE_APP_STATUSES]
        if active:
            a = sorted(active, key=lambda x: x.created_at)[-1]
            raise conflict("application_exists",
                           "你在本轮已有一份有效申请（%s，状态 %s）"
                           % (a.id, a.status),
                           application=a.id, status=a.status)
        prefs = _parse_preferences(rnd, preferences)
        if not prefs:
            raise bad_request("preferences_required", "请按偏好提交至少一个场次")
        eligibility = evaluate_entry(repo, entry)
        if not eligibility["eligible"]:
            raise conflict("not_eligible",
                           "当前资格不满足本轮要求，不能报名；可在成绩公布/复评"
                           "结束且达标后重新报名",
                           eligibility=eligibility)
        at = now_iso(repo)
        app = Application(state.app_seq.next(), rnd.id, principal.id,
                          rnd.next_accept_seq(), prefs, APP_WAITING, at, at)
        app.add_event(at, "applied", preferences=prefs,
                      accept_seq=app.accept_seq)
        state.applications[app.id] = app
        return app


# ---------------------------------------------------------------- 取消


def cancel_application(repo: Repository, principal: Principal,
                       application_id: str) -> Application:
    _need_student(principal)
    with repo.lock:
        state = repo.exam
        reconcile_all(repo)
        app = state.applications.get(application_id)
        if app is None:
            raise not_found("申请 %s 不存在" % application_id)
        if app.student_id != principal.id:
            raise forbidden("只能取消自己的申请")
        if app.status == APP_CANCELLED:
            return app  # 幂等
        if app.status in CLOSED_APP_STATUSES:
            raise conflict("application_closed",
                          "申请已结束（%s），不能取消" % app.status,
                          status=app.status)
        rnd = _get_round(state, app.round_id)
        at = now_iso(repo)
        notice = state.notices.get(app.current_notice_id) if app.current_notice_id else None
        session = rnd.sessions.get(notice.session_id) if notice else None

        if app.status == APP_CONFIRMED:
            if session is not None and now_dt(repo) >= session.start_dt:
                raise conflict("session_started",
                               "场次已经开始，确认的考位不能再取消")
            conf = state.confirmations.get(notice.confirmation_id) if (
                notice and notice.confirmation_id) else None
            if conf is not None and conf.status == CONF_CONFIRMED:
                conf.status = CONF_CANCELLED
                conf.closed_at = at
                conf.close_reason = "student_cancelled"
            if notice is not None and notice.status == NOTICE_CONFIRMED:
                notice.status = NOTICE_CANCELLED
                notice.closed_at = at
                notice.close_reason = "student_cancelled"
        elif app.status == APP_OFFERED and notice is not None:
            if notice.status == NOTICE_OFFERED:
                notice.status = NOTICE_CANCELLED
                notice.closed_at = at
                notice.close_reason = "student_cancelled"

        app.status = APP_CANCELLED
        app.updated_at = at
        app.close_reason = "student_cancelled"
        app.add_event(at, "cancelled",
                      released_session=session.id if session else None)
        return app


# ---------------------------------------------------------------- 确认通知


def confirm_notice(repo: Repository, principal: Principal,
                   notice_id: str) -> tuple[Notice, Optional[Confirmation], bool]:
    """确认通知。返回 (通知, 确认记录或 None, 是否本次新建)。

    同一通知已有确认记录时直接返回该记录及其当前状态（幂等重试）。
    """
    _need_student(principal)
    with repo.lock:
        state = repo.exam
        reconcile_all(repo)
        notice = state.notices.get(notice_id)
        if notice is None:
            raise not_found("通知 %s 不存在" % notice_id)
        if notice.student_id != principal.id:
            raise forbidden("只能确认发给自己的通知")
        app = state.applications.get(notice.application_id)
        if app is None:
            raise not_found("通知对应的申请不存在")

        # 已兑现过：无论确认记录当前是 confirmed / cancelled / revoked / finished，
        # 重试都返回同一条确认记录与其当前状态。
        if notice.confirmation_id:
            conf = state.confirmations.get(notice.confirmation_id)
            return notice, conf, False

        if notice.status != NOTICE_OFFERED:
            # 对账/清理已把通知置为终态；优先用记录在案的失效原因给出精确错误码。
            reason_code = {
                "notice_expired": "notice_expired",
                "session_started": "session_started",
                "student_cancelled": "notice_cancelled",
                "lost_eligibility": "notice_revoked",
            }.get(notice.close_reason or "")
            code = reason_code or {
                NOTICE_EXPIRED: "notice_expired",
                NOTICE_CANCELLED: "notice_cancelled",
                NOTICE_REVOKED: "notice_revoked"}.get(notice.status,
                                                       "notice_unavailable")
            raise conflict(code, "通知已失效（%s），不能确认" % notice.status,
                           notice=notice.status, reason=notice.close_reason)

        rnd = _get_round(state, notice.round_id)
        session = rnd.sessions.get(notice.session_id)
        at_dt = now_dt(repo)
        if at_dt >= parse_ts(notice.expires_at):
            _expire_notice_locked(state, notice, app, "notice_expired", at_dt)
            raise conflict("notice_expired", "通知保留时长已到，通知失效",
                           expires_at=notice.expires_at)
        if session is not None and at_dt >= session.start_dt:
            _expire_notice_locked(state, notice, app, "session_started", at_dt)
            raise conflict("session_started", "场次已经开始，通知失效",
                           start_at=session.start_at)

        at = iso(at_dt)
        conf = Confirmation(state.conf_seq.next(), notice.id, rnd.id, app.id,
                           notice.student_id, notice.session_id, at,
                           CONF_CONFIRMED)
        state.confirmations[conf.id] = conf
        notice.status = NOTICE_CONFIRMED
        notice.confirmation_id = conf.id
        notice.closed_at = at
        app.status = APP_CONFIRMED
        app.updated_at = at
        app.current_notice_id = notice.id
        app.add_event(at, "confirmed", confirmation=conf.id,
                      session=session.id if session else notice.session_id)
        return notice, conf, True


def _expire_notice_locked(state: ExamState, notice: Notice, app: Application,
                          reason: str, at_dt: datetime) -> None:
    at = iso(at_dt)
    if notice.status == NOTICE_OFFERED:
        notice.status = NOTICE_EXPIRED
        notice.closed_at = at
        notice.close_reason = reason
    if app is not None and app.status == APP_OFFERED:
        app.status = APP_EXPIRED
        app.updated_at = at
        app.close_reason = reason
        app.add_event(at, "notice_expired", reason=reason,
                      notice=notice.id, session=notice.session_id)


# ---------------------------------------------------------------- 时间清理与资格对账


def sweep_time(repo: Repository, at: Optional[datetime] = None) -> dict:
    """让到期通知/到点开考的未兑现通知失效；把已结束的确认标为 finished。"""
    with repo.lock:
        return _sweep_time_locked(repo, at or now_dt(repo))


def _sweep_time_locked(repo: Repository, at_dt: datetime) -> dict:
    state = repo.exam
    expired_notices: list[str] = []
    finished_confirmations: list[str] = []
    for notice in list(state.notices.values()):
        if notice.status != NOTICE_OFFERED:
            continue
        rnd = state.rounds.get(notice.round_id)
        session = rnd.sessions.get(notice.session_id) if rnd else None
        reason = None
        if at_dt >= parse_ts(notice.expires_at):
            reason = "notice_expired"
        elif session is not None and at_dt >= session.start_dt:
            reason = "session_started"
        if reason:
            app = state.applications.get(notice.application_id)
            _expire_notice_locked(state, notice, app, reason, at_dt)
            expired_notices.append(notice.id)
    for conf in state.confirmations.values():
        if conf.status != CONF_CONFIRMED:
            continue
        rnd = state.rounds.get(conf.round_id)
        session = rnd.sessions.get(conf.session_id) if rnd else None
        if session is not None and at_dt >= session.end_dt:
            conf.status = CONF_FINISHED
            conf.closed_at = iso(at_dt)
            conf.close_reason = "exam_finished"
            finished_confirmations.append(conf.id)
    return {"expired_notices": expired_notices,
            "finished_confirmations": finished_confirmations}


def reconcile_eligibility(repo: Repository, at: Optional[datetime] = None) -> dict:
    """成绩/复评状态变化后，终止失去资格者的申请、通知与开考前确认并释放占用。"""
    with repo.lock:
        return _reconcile_eligibility_locked(repo, at or now_dt(repo))


def _revoke_application_locked(state: ExamState, app: Application, reason: str,
                               at: str, detail: dict, *, revoke_confirmed: bool) -> None:
    notice = state.notices.get(app.current_notice_id) if app.current_notice_id else None
    if app.status == APP_CONFIRMED and notice is not None and notice.confirmation_id:
        conf = state.confirmations.get(notice.confirmation_id)
        if revoke_confirmed and conf is not None and conf.status == CONF_CONFIRMED:
            conf.status = CONF_REVOKED
            conf.closed_at = at
            conf.close_reason = reason
        if revoke_confirmed and notice.status == NOTICE_CONFIRMED:
            notice.status = NOTICE_REVOKED
            notice.closed_at = at
            notice.close_reason = reason
    elif notice is not None and notice.status == NOTICE_OFFERED:
        notice.status = NOTICE_REVOKED
        notice.closed_at = at
        notice.close_reason = reason
    app.status = APP_TERMINATED
    app.updated_at = at
    app.close_reason = reason
    app.add_event(at, "terminated", reason=reason, **detail)


def _reconcile_eligibility_locked(repo: Repository, at_dt: datetime) -> dict:
    state = repo.exam
    terminated: list[dict] = []
    at = iso(at_dt)
    for rnd in state.rounds.values():
        for app in list(state.applications.values()):
            if app.round_id != rnd.id or app.status in CLOSED_APP_STATUSES:
                continue
            entry = rnd.roster.get(app.student_id)
            if entry is None:
                eligible, eligibility = False, {"requirements": [],
                                                "message": "不在名单"}
            else:
                eligibility = evaluate_entry(repo, entry)
                eligible = bool(eligibility["eligible"])
            if eligible:
                continue
            notice = state.notices.get(app.current_notice_id) if app.current_notice_id else None
            session = rnd.sessions.get(notice.session_id) if notice else None
            started = bool(session and at_dt >= session.start_dt)
            # 开考后的历史确认不撤销；等待中/已通知的申请随资格变更终止。
            if app.status == APP_CONFIRMED and started:
                app.add_event(at, "eligibility_changed_after_start",
                              note="已开考，历史确认保留",
                              eligibility=eligibility["requirements"])
                continue
            _revoke_application_locked(
                state, app, "lost_eligibility", at,
                {"eligibility": eligibility["requirements"]},
                revoke_confirmed=app.status == APP_CONFIRMED)
            terminated.append({"application": app.id, "student": app.student_id,
                                "status": app.status,
                                "notice": notice.id if notice else None,
                                "session": session.id if session else None})
    return {"terminated": terminated}


def reconcile_all(repo: Repository, at: Optional[datetime] = None) -> dict:
    """时间清理 + 资格对账；所有排考写操作与成绩变更钩子都走这里。"""
    with repo.lock:
        at_dt = at or now_dt(repo)
        swept = _sweep_time_locked(repo, at_dt)
        revoked = _reconcile_eligibility_locked(repo, at_dt)
        return {**swept, **revoked}


# ---------------------------------------------------------------- 补位分配


def _tuple_add(a: tuple[int, ...], b: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(x + y for x, y in zip(a, b))


class _FlowEdge:
    __slots__ = ("to", "rev", "cap", "cost")

    def __init__(self, to: int, rev: int, cap: int, cost: tuple[int, ...]):
        self.to = to
        self.rev = rev
        self.cap = cap
        self.cost = cost


def _lex_min_cost_max_flow(n_left: int, n_right: int,
                          edges: list[tuple[int, int, int]]) -> dict[int, int]:
    """层级目标的最大基数匹配。

    目标以元组代价的字典序最小表达（每个候选 ai 对应固定分量位）：
      分量 0            每匹配一条边 -1   → 先最大化人数；
      分量 1+ai         选中 ai 时 -1     → 人数相同时按受理顺序保靠前学员；
      分量 1+n_left+ai  命中偏好序号 r     → 名单相同时按同一顺序满足偏好。
    在残量网络上用 SPFA 求字典序最短增广路（边容量均为 1），直到无增广路。
    """
    if n_left == 0 or n_right == 0 or not edges:
        return {}
    length = 1 + 2 * n_left
    zero = (0,) * length
    s = 0
    left_base = 1
    right_base = 1 + n_left
    t = right_base + n_right
    n_nodes = t + 1
    graph: list[list[_FlowEdge]] = [[] for _ in range(n_nodes)]
    forward_refs: list[_FlowEdge] = []

    def add_edge(u: int, v: int, cap: int, cost: tuple[int, ...]) -> _FlowEdge:
        fwd = _FlowEdge(v, len(graph[v]), cap, cost)
        rev = _FlowEdge(u, len(graph[u]), 0, tuple(-x for x in cost))
        graph[u].append(fwd)
        graph[v].append(rev)
        return fwd

    for ai in range(n_left):
        add_edge(s, left_base + ai, 1, zero)
    for si in range(n_right):
        add_edge(right_base + si, t, 1, zero)
    for ai, si, rank in edges:
        cost = [0] * length
        cost[0] = -1
        cost[1 + ai] = -1
        cost[1 + n_left + ai] = rank
        ref = add_edge(left_base + ai, right_base + si, 1, tuple(cost))
        forward_refs.append((ai, si, ref))

    while True:
        dist: list[Optional[tuple[int, ...]]] = [None] * n_nodes
        prev_v = [-1] * n_nodes
        prev_e = [-1] * n_nodes
        in_queue = [False] * n_nodes
        dist[s] = zero
        queue = [s]
        head = 0
        in_queue[s] = True
        while head < len(queue):
            v = queue[head]
            head += 1
            in_queue[v] = False
            dv = dist[v]
            if dv is None:
                continue
            for ei, e in enumerate(graph[v]):
                if e.cap <= 0:
                    continue
                nd = _tuple_add(dv, e.cost)
                if dist[e.to] is None or nd < dist[e.to]:
                    dist[e.to] = nd
                    prev_v[e.to] = v
                    prev_e[e.to] = ei
                    if not in_queue[e.to]:
                        in_queue[e.to] = True
                        queue.append(e.to)
        if dist[t] is None:
            break
        v = t
        while v != s:
            pv, pe = prev_v[v], prev_e[v]
            if pv < 0:
                break
            e = graph[pv][pe]
            e.cap -= 1
            graph[v][e.rev].cap += 1
            v = pv

    assignment: dict[int, int] = {}
    for ai, si, ref in forward_refs:
        if ref.cap == 0:  # 容量 1 的正向边已载流
            assignment[ai] = si
    return assignment


def plan_allocation(waiting: list[Application], available_sessions: list[Session]
                    ) -> dict[str, str]:
    """纯规划：返回 {application_id: session_id}，严格按题述层级 tie-break。"""
    avail_ids = [s.id for s in available_sessions]
    avail_pos = {sid: i for i, sid in enumerate(avail_ids)}
    edges: list[tuple[int, int, int]] = []
    for ai, app in enumerate(waiting):
        for rank, sid in enumerate(app.preferences):
            si = avail_pos.get(sid)
            if si is not None:
                edges.append((ai, si, rank))
    assigned = _lex_min_cost_max_flow(len(waiting), len(avail_ids), edges)
    return {waiting[ai].id: avail_ids[si] for ai, si in assigned.items()}


def live_session_holds(state: ExamState, rnd: ExamRound,
                       at_dt: datetime) -> dict[str, dict]:
    """当前仍占用场次资源的有效通知/确认（TTL 与开考时间都再做一次时间守卫）。"""
    holds: dict[str, dict] = {}
    for notice in state.notices.values():
        if notice.round_id != rnd.id:
            continue
        session = rnd.sessions.get(notice.session_id)
        not_started = session is None or at_dt < session.start_dt
        if notice.status == NOTICE_OFFERED:
            if at_dt < parse_ts(notice.expires_at) and not_started:
                holds[notice.session_id] = {
                    "kind": "notice", "notice": notice.id,
                    "application": notice.application_id,
                    "student": notice.student_id}
        elif notice.status == NOTICE_CONFIRMED and notice.confirmation_id:
            conf = state.confirmations.get(notice.confirmation_id)
            if conf is not None and conf.status == CONF_CONFIRMED:
                holds[notice.session_id] = {
                    "kind": "confirmation", "confirmation": conf.id,
                    "notice": notice.id, "application": notice.application_id,
                    "student": notice.student_id}
    return holds


def run_fill(repo: Repository, principal: Principal,
             round_id: str) -> tuple[FillBatch, dict]:
    """课程组发起一次补位：保留有效通知/确认，一次安排尽可能多的候补。"""
    _need_course(principal)
    with repo.lock:
        state = repo.exam
        rnd = _get_round(state, round_id)
        recon = reconcile_all(repo)
        at_dt = now_dt(repo)
        at = iso(at_dt)

        holds = live_session_holds(state, rnd, at_dt)
        available = [s for s in rnd.sessions.values()
                     if at_dt < s.start_dt and s.id not in holds]
        waiting = [a for a in state.applications.values()
                   if a.round_id == rnd.id and a.status == APP_WAITING]
        waiting.sort(key=lambda a: (a.accept_seq, a.id))

        plan = plan_allocation(waiting, available)
        sess_by_id = {s.id: s for s in available}
        app_by_id = {a.id: a for a in waiting}

        batch = FillBatch(state.fill_seq.next(), rnd.id, at, principal.id)
        assigned_app_ids: set[str] = set()
        for app in waiting:  # 按受理顺序落记录，便于阅读
            sid = plan.get(app.id)
            if sid is None:
                continue
            session = sess_by_id[sid]
            rank = app.preferences.index(sid)
            expires_dt = at_dt + timedelta(seconds=int(rnd.notice_ttl_seconds))
            notice = Notice(state.notice_seq.next(), rnd.id, app.id,
                            app.student_id, sid, rank, at, iso(expires_dt),
                            NOTICE_OFFERED)
            state.notices[notice.id] = notice
            app.status = APP_OFFERED
            app.current_notice_id = notice.id
            app.updated_at = at
            app.add_event(at, "offered", notice=notice.id, session=sid,
                          rank=rank + 1, expires_at=notice.expires_at,
                          fill=batch.id)
            batch.allocations.append(FillAllocation(
                app.id, app.student_id, sid, notice.id, rank))
            assigned_app_ids.add(app.id)

        batch.remaining_waiting = [a.id for a in waiting
                                   if a.id not in assigned_app_ids]
        state.fill_batches[batch.id] = batch
        summary = {
            "fill": batch.id, "round": rnd.id, "at": at,
            "ttl_seconds": rnd.notice_ttl_seconds,
            "available_sessions": [s.id for s in available],
            "held_sessions": sorted(holds.keys()),
            "allocated": batch.as_dict()["allocated"],
            "remaining_waiting": batch.remaining_waiting,
            "reconcile": recon,
        }
        return batch, summary


# ---------------------------------------------------------------- 只读视图


def session_view(s: Session, holds: Optional[dict] = None) -> dict:
    data = s.as_dict()
    if holds is not None:
        data["seat"] = holds.get(s.id)
    return data


def application_view(app: Application, repo: Repository) -> dict:
    state = repo.exam
    rnd = state.rounds.get(app.round_id)
    acc = repo.accounts.get(app.student_id)
    notice = state.notices.get(app.current_notice_id) if app.current_notice_id else None
    conf = None
    if notice and notice.confirmation_id:
        conf = state.confirmations.get(notice.confirmation_id)
    session = rnd.sessions.get(notice.session_id) if (rnd and notice) else None
    prefs = []
    if rnd:
        for rank, sid in enumerate(app.preferences):
            s = rnd.sessions.get(sid)
            prefs.append({"rank": rank + 1, "session": sid,
                          "start_at": s.start_at if s else None,
                          "end_at": s.end_at if s else None,
                          "desk": s.desk if s else None,
                          "examiner": s.examiner if s else None})
    return {
        "id": app.id, "round": app.round_id, "student": app.student_id,
        "student_name": acc.display_name if acc else app.student_id,
        "accept_seq": app.accept_seq, "status": app.status,
        "preferences": prefs, "created_at": app.created_at,
        "updated_at": app.updated_at, "close_reason": app.close_reason,
        "notice": notice_view(notice) if notice else None,
        "confirmation": confirmation_view(conf) if conf else None,
        "session": session.as_dict() if session else None,
        "events": list(app.events),
    }


def notice_view(n: Optional[Notice]) -> Optional[dict]:
    if n is None:
        return None
    return {"id": n.id, "round": n.round_id, "application": n.application_id,
            "student": n.student_id, "session": n.session_id, "rank": n.rank + 1,
            "issued_at": n.issued_at, "expires_at": n.expires_at,
            "status": n.status, "confirmation": n.confirmation_id,
            "closed_at": n.closed_at, "close_reason": n.close_reason}


def confirmation_view(c: Optional[Confirmation]) -> Optional[dict]:
    if c is None:
        return None
    return {"id": c.id, "notice": c.notice_id, "round": c.round_id,
            "application": c.application_id, "student": c.student_id,
            "session": c.session_id, "confirmed_at": c.confirmed_at,
            "status": c.status, "closed_at": c.closed_at,
            "close_reason": c.close_reason}


def round_public_view(repo: Repository, rnd: ExamRound) -> dict:
    """任何登录用户可见的轮次配置（不含他人申请进展）。"""
    at_dt = now_dt(repo)
    holds = live_session_holds(repo.exam, rnd, at_dt)
    return {
        "id": rnd.id, "title": rnd.title, "status": rnd.status,
        "notice_ttl_seconds": rnd.notice_ttl_seconds,
        "created_at": rnd.created_at, "created_by": rnd.created_by,
        "handover_staff": dict(getattr(rnd, "handover_staff", {}) or {}),
        "sessions": [session_view(s, holds) for s in sorted(
            rnd.sessions.values(), key=lambda x: x.start_dt)],
        "roster": [rnd.roster[s].as_dict() for s in sorted(rnd.roster)],
        "roster_size": len(rnd.roster),
    }


def round_board(repo: Repository, rnd: ExamRound) -> dict:
    """课程组视角：本轮排考与候补进展全量。"""
    reconcile_all(repo)
    at_dt = now_dt(repo)
    state = repo.exam
    holds = live_session_holds(state, rnd, at_dt)
    apps = [a for a in state.applications.values() if a.round_id == rnd.id]
    apps.sort(key=lambda a: (a.accept_seq, a.id))
    notices = sorted((n for n in state.notices.values() if n.round_id == rnd.id),
                     key=lambda n: n.issued_at)
    confs = sorted((c for c in state.confirmations.values()
                    if c.round_id == rnd.id), key=lambda c: c.confirmed_at)
    batches = sorted((b for b in state.fill_batches.values()
                      if b.round_id == rnd.id), key=lambda b: b.at)
    status_counts: dict[str, int] = {}
    for a in apps:
        status_counts[a.status] = status_counts.get(a.status, 0) + 1
    requirements_view = []
    for sid in sorted(rnd.roster):
        entry = rnd.roster[sid]
        acc = repo.accounts.get(sid)
        ev = evaluate_entry(repo, entry)
        student_apps = [a for a in apps if a.student_id == sid]  # 已按受理顺序排序
        latest = student_apps[-1] if student_apps else None
        requirements_view.append({
            "student": sid,
            "student_name": acc.display_name if acc else sid,
            "application": latest.id if latest else None,
            "application_status": latest.status if latest else None,
            "applications": [a.id for a in student_apps],
            "eligibility": ev,
        })
    return {
        **round_public_view(repo, rnd),
        "server_time": iso(at_dt),
        "counts": {"applications": len(apps), **status_counts,
                   "sessions": len(rnd.sessions),
                   "confirmed_seats": sum(1 for c in confs
                                          if c.status == CONF_CONFIRMED)},
        "occupancy": {sid: hold for sid, hold in holds.items()},
        "roster_status": requirements_view,
        "applications": [application_view(a, repo) for a in apps],
        "notices": [notice_view(n) for n in notices],
        "confirmations": [confirmation_view(c) for c in confs],
        "fill_batches": [b.as_dict() for b in batches],
        **board_handover_view(repo, rnd),
    }


def student_round_view(repo: Repository, principal: Principal,
                       rnd: ExamRound) -> dict:
    """学员视角：轮次配置 + 自己的资格与申请/通知/考位。"""
    reconcile_all(repo)
    pub = round_public_view(repo, rnd)
    entry = rnd.roster.get(principal.id)
    eligibility = evaluate_entry(repo, entry) if entry else None
    mine = [a for a in repo.exam.applications.values()
            if a.round_id == rnd.id and a.student_id == principal.id]
    mine.sort(key=lambda a: a.accept_seq)
    return {
        **pub,
        "my_rostered": entry is not None,
        "my_eligibility": eligibility,
        "my_applications": [application_view(a, repo) for a in mine],
    }


def my_exam_view(repo: Repository, principal: Principal) -> dict:
    _need_student(principal)
    reconcile_all(repo)
    apps = [a for a in repo.exam.applications.values()
            if a.student_id == principal.id]
    apps.sort(key=lambda a: (a.created_at, a.id))
    rounds = {r.id: r for r in repo.exam.rounds.values()}
    return {
        "student": principal.id,
        "applications": [
            {**application_view(a, repo),
             "round_title": rounds[a.round_id].title if a.round_id in rounds else None}
            for a in apps],
    }


def list_round_summaries(repo: Repository, principal: Principal) -> list[dict]:
    reconcile_all(repo)
    out = []
    is_course = principal.role in _COURSE_ROLES
    for rnd in list_rounds(repo):
        apps = [a for a in repo.exam.applications.values()
                if a.round_id == rnd.id]
        item = round_public_view(repo, rnd)
        if is_course:
            # 课程组需要轮次列表上的进展计数；学员列表不暴露他人/汇总进展。
            board_counts: dict[str, int] = {}
            for a in apps:
                board_counts[a.status] = board_counts.get(a.status, 0) + 1
            item["counts"] = {"applications": len(apps), **board_counts}
        if principal.role == "student":
            mine = [a for a in apps if a.student_id == principal.id]
            item["my_status"] = mine[-1].status if mine else None
            item["my_application"] = mine[-1].id if mine else None
        elif not is_course and principal.is_staff:
            board_counts = {}
            for a in apps:
                board_counts[a.status] = board_counts.get(a.status, 0) + 1
            item["counts"] = {"applications": len(apps), **board_counts}
        out.append(item)
    return out
