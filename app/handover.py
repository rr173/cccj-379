"""交卷对账与送评交接。

链条：监考端 / 收卷扫描端离线批量补传 → 按确认号与来源修订对账 → 教务挑选
可送评答卷发起交接单 → 评分组接收人整单签收（或教务撤回 / 登记退回）。

规则要点
--------
* 每条来源记录以 ``(本轮考位确认号, 来源, 修订号)`` 标识；来源只有
  ``monitor``（监考：签到时间或缺席）与 ``collection``（收卷：卷袋条码+收卷时间
  或撤销）两种。同一修订号原样重传是幂等的；内容不同则整批退回，任何一处
  无效同样整批退回（不做部分落库）。
* 只接收“确实持有考位到开考且场次已结束”的确认号：确认记录必须是
  ``confirmed``/``finished``，且场次结束时刻已到。
* 每个来源以最高修订号为准；迟到的旧修订留档，不改变现行记录。
* 对账逐确认号给出能否送评、采用的来源修订与阻塞原因。可送评要求签到与收卷
  都落在场次 ``[start, end]`` 内、签到不晚于收卷；同轮多个确认号的现行收卷
  记录共用同一条码时，全部涉及的卷都阻塞（即使某人缺签到）。
* 交接单固定交接时的学员、考位、条码和两份依据；发起时整批必须仍可送评且
  依据仍是现行修订。交接单占用其确认号与条码，直到撤回或登记退回。
* 签收前依据被替换或条码与别的确认号现行收卷冲突 → 整单待撤回（粘滞，
  后来更正也不自动恢复，须教务撤回后重新交接）。签收后出现同类差异 →
  保留原回执并标记待核查，直到教务登记整单退回才能重新办理。
* 同一轮同一请求号原样重传返回原单；内容不同报冲突。签收重试返回原回执。
* 所有写操作都在 ``repo.lock`` 内整体生效，读操作先刷新交接单差异。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

from . import exam
from .errors import bad_request, conflict, forbidden, not_found
from .model import Principal, STAFF_ROLES
from .store import Repository

MONITOR = "monitor"
COLLECTION = "collection"
SOURCES = (MONITOR, COLLECTION)

SOURCE_UPLOADER_KEY = {MONITOR: "monitor_uploader",
                       COLLECTION: "collection_uploader"}
RECEIVER_KEY = "grading_receiver"
STAFF_KEYS = ("monitor_uploader", "collection_uploader", "grading_receiver")

KIND_CHECKIN = "checkin"
KIND_ABSENT = "absent"
KIND_COLLECTED = "collected"
KIND_RETRACTED = "retracted"

HANDOVER_SUBMITTED = "submitted"
HANDOVER_PENDING_WITHDRAW = "pending_withdraw"
HANDOVER_SIGNED = "signed"
HANDOVER_WITHDRAWN = "withdrawn"
HANDOVER_RETURNED = "returned"

OCCUPYING_STATUSES = frozenset({HANDOVER_SUBMITTED, HANDOVER_PENDING_WITHDRAW,
                                HANDOVER_SIGNED})
# 这两类阻塞说明确认号/条码已被某张交接单占用；发起交接时不算“不能送评”，
# 留给请求号幂等判定（同一请求原样重传返回原单，不同请求报占用冲突）。
HANDOVER_OCCUPY_BLOCKERS = frozenset({"confirmation_in_handover",
                                      "barcode_in_handover"})
COURSE_ROLES = exam._COURSE_ROLES

# 阻塞原因按固定次序输出，便于阅读与断言。
BLOCKER_ORDER = (
    "confirmation_unknown",
    "confirmation_wrong_round",
    "confirmation_not_held",
    "session_not_finished",
    "monitor_missing",
    "absent",
    "checkin_out_of_window",
    "collection_missing",
    "collection_retracted",
    "collection_out_of_window",
    "checkin_after_collection",
    "barcode_conflict",
    "confirmation_in_handover",
    "barcode_in_handover",
)

BLOCKER_TEXT = {
    "confirmation_unknown": "确认号不存在",
    "confirmation_wrong_round": "确认号不属于本轮",
    "confirmation_not_held": "确认号未持有考位到开考（已取消/撤销）",
    "session_not_finished": "场次尚未结束",
    "monitor_missing": "尚无监考签到来源记录",
    "absent": "监考记录为缺席",
    "checkin_out_of_window": "签到时间不在场次起止时间内",
    "collection_missing": "尚无有效收卷来源记录",
    "collection_retracted": "收卷来源记录已撤销",
    "collection_out_of_window": "收卷时间不在场次起止时间内",
    "checkin_after_collection": "签到时间晚于收卷时间",
    "barcode_conflict": "卷袋条码与同轮其他确认号的现行收卷记录冲突",
    "confirmation_in_handover": "确认号已被交接单占用",
    "barcode_in_handover": "卷袋条码已被交接单占用",
}


# ---------------------------------------------------------------- 领域对象


@dataclass
class SourceRecord:
    id: str
    round_id: str
    confirmation_id: str
    source: str
    revision: int
    kind: str
    checked_in_at: Optional[str] = None
    barcode: Optional[str] = None
    collected_at: Optional[str] = None
    reason: str = ""
    submitted_at: str = ""
    submitted_by: str = ""
    batch_id: str = ""

    def content(self) -> dict:
        """用于判定“同一修订号内容是否冲突”的规范化内容。"""
        return {"kind": self.kind, "checked_in_at": self.checked_in_at,
                "barcode": self.barcode, "collected_at": self.collected_at,
                "reason": self.reason}

    def as_dict(self) -> dict:
        return {
            "id": self.id, "round": self.round_id,
            "confirmation": self.confirmation_id, "source": self.source,
            "revision": self.revision, "kind": self.kind,
            "checked_in_at": self.checked_in_at, "absent": self.kind == KIND_ABSENT,
            "barcode": self.barcode, "collected_at": self.collected_at,
            "retracted": self.kind == KIND_RETRACTED, "reason": self.reason,
            "submitted_at": self.submitted_at, "submitted_by": self.submitted_by,
            "batch": self.batch_id,
        }


@dataclass
class RecordBatch:
    id: str
    round_id: str
    source: str
    at: str
    by: str
    accepted: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    record_count: int = 0

    def as_dict(self) -> dict:
        return {"id": self.id, "round": self.round_id, "source": self.source,
                "at": self.at, "by": self.by,
                "accepted": list(self.accepted),
                "duplicates": list(self.duplicates),
                "record_count": self.record_count,
                "status": "accepted"}


@dataclass
class HandoverItem:
    """交接单里的一卷：冻结交接时的学员、考位、条码与两份依据。"""

    confirmation_id: str
    student_id: str
    session_id: str
    barcode: str
    monitor_record_id: str
    monitor_revision: int
    collection_record_id: str
    collection_revision: int
    checked_in_at: Optional[str]
    collected_at: str
    desk: str = ""
    examiner: str = ""
    session_start: str = ""
    session_end: str = ""

    def as_dict(self) -> dict:
        return {
            "confirmation": self.confirmation_id,
            "student": self.student_id,
            "session": self.session_id,
            "seat": {"desk": self.desk, "examiner": self.examiner,
                     "start_at": self.session_start, "end_at": self.session_end},
            "barcode": self.barcode,
            "basis": {
                MONITOR: {"record": self.monitor_record_id,
                          "revision": self.monitor_revision,
                          "checked_in_at": self.checked_in_at},
                COLLECTION: {"record": self.collection_record_id,
                             "revision": self.collection_revision,
                             "collected_at": self.collected_at},
            },
        }


@dataclass
class Handover:
    id: str
    round_id: str
    request_id: str
    request_fingerprint: str
    created_at: str
    created_by: str
    items: list[HandoverItem] = field(default_factory=list)
    status: str = HANDOVER_SUBMITTED
    signed_at: Optional[str] = None
    signed_by: Optional[str] = None
    receipt_id: Optional[str] = None
    closed_at: Optional[str] = None
    close_reason: str = ""
    # 签收后出现同类差异：保留原回执，标记待核查。
    check_required: bool = False
    check_reasons: list[dict] = field(default_factory=list)
    pending_withdraw_at: Optional[str] = None
    pending_withdraw_reasons: list[dict] = field(default_factory=list)

    @property
    def occupying(self) -> bool:
        return self.status in OCCUPYING_STATUSES

    def as_dict(self) -> dict:
        return {
            "id": self.id, "round": self.round_id, "request_id": self.request_id,
            "status": self.status, "created_at": self.created_at,
            "created_by": self.created_by,
            "items": [i.as_dict() for i in self.items],
            "receipt": self.receipt_id,
            "signed_at": self.signed_at, "signed_by": self.signed_by,
            "closed_at": self.closed_at, "close_reason": self.close_reason,
            "check_required": self.check_required,
            "check_reasons": list(self.check_reasons),
            "pending_withdraw_at": self.pending_withdraw_at,
            "pending_withdraw_reasons": list(self.pending_withdraw_reasons),
        }


# ---------------------------------------------------------------- 小工具


def _pick(raw: dict, *keys, default=None):
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            return raw[key]
    return default


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "是", "缺席",
                                          "撤销", "retracted", "cancelled",
                                          "canceled", "withdrawn"}


def _norm_text(value) -> str:
    return str(value or "").strip()


def _parse_time(value, *, field_name: str, cid: str, revision: int):
    if value in (None, ""):
        raise bad_request("record_time_required",
                          "记录 %s 修订 %s 缺少 %s" % (cid, revision, field_name),
                          confirmation=cid, revision=revision)
    try:
        return exam.iso(exam.parse_ts(value))
    except (TypeError, ValueError):
        raise bad_request("bad_record_time",
                          "记录 %s 修订 %s 的 %s 必须是 ISO 8601 时间"
                          % (cid, revision, field_name),
                          confirmation=cid, revision=revision)


def _parse_revision(value, cid: str) -> int:
    try:
        revision = int(value)
    except (TypeError, ValueError):
        raise bad_request("bad_revision", "确认号 %s 的修订号必须是整数" % cid,
                          confirmation=cid)
    if revision < 1:
        raise bad_request("bad_revision", "确认号 %s 的修订号必须为正整数" % cid,
                          confirmation=cid)
    return revision


def _get_round(repo: Repository, round_id: str) -> exam.ExamRound:
    return exam._get_round(repo.exam, round_id)


def _get_handover(repo: Repository, handover_id: str) -> Handover:
    ho = repo.exam.handovers.get(handover_id)
    if ho is None:
        raise not_found("交接单 %s 不存在" % handover_id)
    return ho


def handover_staff(repo: Repository, rnd: exam.ExamRound) -> dict:
    staff = dict(getattr(rnd, "handover_staff", {}) or {})
    missing = [k for k in STAFF_KEYS if not staff.get(k)]
    if missing:
        raise conflict("handover_staff_missing",
                       "本轮尚未指定全部交接工作人员（%s）" % "、".join(missing),
                       missing=missing)
    return staff


def _need_staff_role(repo: Repository, principal: Principal,
                     rnd: exam.ExamRound, key: str) -> str:
    staff = handover_staff(repo, rnd)
    expected = staff.get(key)
    if principal.id != expected:
        raise forbidden("本轮%s不是 %s，不能执行该操作"
                        % ({"monitor_uploader": "监考上传员",
                            "collection_uploader": "收卷上传员",
                            "grading_receiver": "评分组接收人"}.get(key, key),
                           principal.id))
    return expected


def _need_course(principal: Principal) -> None:
    if principal.role not in COURSE_ROLES:
        raise forbidden("只有教务（课程组）可以发起、撤回或登记退回交接单")


# ---------------------------------------------------------------- 来源记录


def parse_upload_staff(payload: dict) -> dict:
    """开轮时解析三类工作人员；未提供则返回空字典（旧调用不受影响）。"""
    raw = payload.get("handover_staff") or payload.get("staff") or {}
    if isinstance(raw, str):
        raw = {}
    if not isinstance(raw, dict):
        raise bad_request("bad_handover_staff", "handover_staff 必须是对象")
    aliases = {
        "monitor_uploader": ("monitor_uploader", "monitor", "监考上传员"),
        "collection_uploader": ("collection_uploader", "collection",
                                "收卷上传员"),
        "grading_receiver": ("grading_receiver", "receiver", "grader",
                             "评分组接收人"),
    }
    out: dict[str, str] = {}
    for key, names in aliases.items():
        value = _pick(raw, *names)
        if value not in (None, ""):
            out[key] = str(value).strip()
    if not out:
        return {}
    return out


def validate_upload_staff(repo: Repository, staff: dict) -> dict:
    if not staff:
        return {}
    present = [staff.get(k) for k in STAFF_KEYS if staff.get(k)]
    if len(present) != len(set(present)):
        raise bad_request("handover_staff_not_distinct",
                          "监考上传员、收卷上传员、评分组接收人必须是不同的人")
    for key in STAFF_KEYS:
        person = staff.get(key)
        if not person:
            raise bad_request("handover_staff_incomplete",
                              "缺少 %s" % key)
        acc = repo.accounts.get(person)
        if acc is None:
            raise bad_request("handover_staff_unknown",
                              "工作人员账号 %s 不存在" % person, staff=key)
        if acc.role not in STAFF_ROLES:
            raise bad_request("handover_staff_not_staff",
                              "账号 %s 的角色是 %s，不能担任 %s"
                              % (person, acc.role, key), staff=key)
    return dict(staff)


def _confirmation_check(repo: Repository, rnd: exam.ExamRound,
                        confirmation_id: str) -> tuple[Optional[exam.Confirmation],
                                                       Optional[exam.Session], list[dict]]:
    """确认号是否属于本轮、是否持有考位到开考、场次是否已结束。"""
    state = repo.exam
    conf = state.confirmations.get(confirmation_id)
    if conf is None:
        return None, None, [_blocker("confirmation_unknown", confirmation_id)]
    if conf.round_id != rnd.id:
        return conf, None, [_blocker("confirmation_wrong_round", confirmation_id)]
    session = rnd.sessions.get(conf.session_id)
    held = conf.status in (exam.CONF_CONFIRMED, exam.CONF_FINISHED)
    blockers = []
    if not held:
        blockers.append(_blocker("confirmation_not_held", confirmation_id,
                                 status=conf.status))
    if session is not None and exam.now_dt(repo) < session.end_dt:
        blockers.append(_blocker("session_not_finished", confirmation_id,
                                 end_at=session.end_at))
    return conf, session, blockers


def _blocker(code: str, confirmation_id: str, **detail) -> dict:
    return {"code": code, "message": BLOCKER_TEXT.get(code, code),
            "confirmation": confirmation_id, **detail}


def _normalize_monitor(payload: dict, cid: str) -> tuple[str, Optional[str], str]:
    absent = _as_bool(_pick(payload, "absent", "was_absent", "缺考", "缺席"))
    status = _norm_text(_pick(payload, "status", "state")).lower()
    if status in {"absent", "no_show", "noshow", "缺席", "缺考"}:
        absent = True
    if absent:
        return KIND_ABSENT, None, _norm_text(payload.get("reason"))
    at = _parse_time(_pick(payload, "checked_in_at", "check_in_at", "checkin_at",
                           "signed_in_at", "签到时间", "签到"),
                     field_name="签到时间", cid=cid,
                     revision=int(payload.get("revision") or 0))
    return KIND_CHECKIN, at, _norm_text(payload.get("reason"))


def _normalize_collection(payload: dict, cid: str, revision: int
                          ) -> tuple[str, Optional[str], Optional[str], str]:
    status = _norm_text(_pick(payload, "status", "state")).lower()
    retracted = _as_bool(_pick(payload, "retracted", "cancelled", "canceled",
                               "withdrawn", "revoked", "撤销", "撤回"))
    if status in {"retracted", "cancelled", "canceled", "withdrawn", "revoked",
                  "撤销", "撤回"}:
        retracted = True
    if retracted:
        return (KIND_RETRACTED, None, None,
                _norm_text(_pick(payload, "reason", "note", "撤销原因")))
    barcode = _norm_text(_pick(payload, "barcode", "bag_barcode", "bag",
                               "条码", "卷袋条码"))
    if not barcode:
        raise bad_request("barcode_required",
                          "确认号 %s 修订 %s 缺少卷袋条码" % (cid, revision),
                          confirmation=cid, revision=revision)
    at = _parse_time(_pick(payload, "collected_at", "collection_at",
                           "collected_time", "received_at", "收卷时间"),
                     field_name="收卷时间", cid=cid, revision=revision)
    return KIND_COLLECTED, barcode, at, _norm_text(payload.get("reason"))


def _normalize_record(payload: dict, source: str) -> dict:
    cid = _norm_text(_pick(payload, "confirmation", "confirmation_id", "cfm",
                           "考位确认号", "确认号"))
    if not cid:
        raise bad_request("confirmation_required", "每条记录必须给出确认号")
    revision = _parse_revision(_pick(payload, "revision", "rev", "修订号"), cid)
    if source == MONITOR:
        kind, checked_in_at, reason = _normalize_monitor(payload, cid)
        return {"confirmation_id": cid, "revision": revision, "kind": kind,
                "checked_in_at": checked_in_at, "barcode": None,
                "collected_at": None, "reason": reason}
    kind, barcode, collected_at, reason = _normalize_collection(
        payload, cid, revision)
    return {"confirmation_id": cid, "revision": revision, "kind": kind,
            "checked_in_at": None, "barcode": barcode,
            "collected_at": collected_at, "reason": reason}


def current_records(repo: Repository, round_id: str) -> dict[tuple[str, str],
                                                             SourceRecord]:
    """每个 (确认号, 来源) 的最高修订号记录（旧修订只留档）。"""
    current: dict[tuple[str, str], SourceRecord] = {}
    for rec in repo.exam.records.values():
        if rec.round_id != round_id:
            continue
        key = (rec.confirmation_id, rec.source)
        existing = current.get(key)
        if existing is None or rec.revision > existing.revision:
            current[key] = rec
    return current


def submit_records(repo: Repository, principal: Principal, round_id: str,
                   payload: dict) -> RecordBatch:
    """上传员批量补传。整批校验、整批落库；任一行无效或修订冲突即整批退回。"""
    with repo.lock:
        state = repo.exam
        rnd = _get_round(repo, round_id)
        source = _norm_text(payload.get("source") or payload.get("kind"))
        if source not in SOURCES:
            raise bad_request("bad_source", "source 必须是 monitor 或 collection")
        _need_staff_role(repo, principal, rnd,
                         SOURCE_UPLOADER_KEY[source])
        rows = payload.get("records")
        if isinstance(rows, dict):
            rows = rows.get("records")
        if not isinstance(rows, list) or not rows:
            raise bad_request("records_required", "必须提交至少一条来源记录")
        # 先刷新交接单差异，保证落库前的占用判断基于最新来源。
        refresh_handovers(repo)

        errors: list[dict] = []
        staged: list[dict] = []
        seen: dict[tuple[str, int], dict] = {}
        for index, raw in enumerate(rows):
            try:
                if not isinstance(raw, dict):
                    raise bad_request("record_bad", "记录必须是对象")
                norm = _normalize_record(raw, source)
            except Exception as exc:  # ApiError 或意外字段错误都按行报告
                code = getattr(exc, "code", "bad_record")
                errors.append({"index": index, "code": code,
                               "message": getattr(exc, "message", str(exc))})
                continue
            cid, revision = norm["confirmation_id"], norm["revision"]
            key = (cid, revision)
            if key in seen:
                # 同一批里重复出现的同一修订：原样重复忽略，内容不同整批退回。
                if seen[key]["content"] != norm:
                    errors.append({
                        "index": index, "confirmation": cid,
                        "revision": revision, "code": "revision_conflict",
                        "message": "同一修订号在本批内出现内容冲突"})
                continue
            # 重复判断先于考位有效性：原样重传是幂等的，不因场次后续变化
            # 而被误判为新修订。
            candidates = [
                r for r in state.records.values()
                if r.round_id == rnd.id and r.confirmation_id == cid
                and r.source == source and r.revision == revision]
            conflict_found = False
            for existing in candidates:
                if existing.content() != {k: norm[k]
                                          for k in existing.content()}:
                    errors.append({
                        "index": index, "confirmation": cid,
                        "revision": revision, "code": "revision_conflict",
                        "message": "同一修订号内容与已接受记录冲突"})
                    conflict_found = True
                    break
            if conflict_found:
                continue
            if not candidates:
                _conf, _session, blockers = _confirmation_check(repo, rnd, cid)
                if blockers:
                    for b in blockers:
                        errors.append({"index": index, "confirmation": cid,
                                       "revision": revision, "code": b["code"],
                                       "message": b["message"]})
                    continue
            seen[key] = norm
            staged.append(norm)

        if errors:
            codes = [e["code"] for e in errors]
            raise conflict(
                "record_batch_rejected",
                "整批退回：存在 %d 处无效行或修订冲突，本批未落库" % len(errors),
                errors=errors, error_codes=sorted(set(codes)),
                rejected=len(errors), total=len(rows))

        at = exam.now_iso(repo)
        batch = RecordBatch(state.record_batch_seq.next(), rnd.id, source, at,
                            principal.id)
        for norm in staged:
            cid, revision = norm["confirmation_id"], norm["revision"]
            existing = next(
                (r for r in state.records.values()
                 if r.round_id == rnd.id and r.confirmation_id == cid
                 and r.source == source and r.revision == revision), None)
            if existing is not None:
                batch.duplicates.append(existing.id)  # 原样重传：幂等
                continue
            rec = SourceRecord(
                state.record_seq.next(), rnd.id, norm["confirmation_id"],
                source, norm["revision"], norm["kind"],
                norm["checked_in_at"], norm["barcode"], norm["collected_at"],
                norm["reason"], at, principal.id, batch.id)
            state.records[rec.id] = rec
            batch.accepted.append(rec.id)
        batch.record_count = len(staged)
        state.record_batches[batch.id] = batch
        # 新来源可能改变交接单的依据：立刻刷新，签收前差异转为待撤回。
        refresh_handovers(repo)
        return batch


def list_records(repo: Repository, principal: Principal, round_id: str,
                 source: Optional[str] = None) -> dict:
    """上传员只核对自己负责的来源；教务可查看全部来源。"""
    with repo.lock:
        rnd = _get_round(repo, round_id)
        refresh_handovers(repo)
        staff = handover_staff(repo, rnd)
        mine = None
        for src in SOURCES:
            if principal.id == staff.get(SOURCE_UPLOADER_KEY[src]):
                mine = src
                break
        if principal.role in COURSE_ROLES:
            wanted = source if source in SOURCES else None
        else:
            if mine is None:
                raise forbidden("你既不是本轮监考上传员也不是收卷上传员")
            wanted = mine
            if source and source != mine:
                raise forbidden("你只能核对自己负责的 %s 来源" % mine)
        current = current_records(repo, rnd.id)
        rows = []
        for rec in sorted(repo.exam.records.values(),
                          key=lambda r: (r.confirmation_id, r.source, r.revision)):
            if rec.round_id != rnd.id:
                continue
            if wanted and rec.source != wanted:
                continue
            adopted = current.get((rec.confirmation_id, rec.source))
            data = rec.as_dict()
            data["current"] = bool(adopted and adopted.id == rec.id)
            rows.append(data)
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["source"]] = counts.get(row["source"], 0) + 1
        return {"round": rnd.id, "source": wanted or "all", "counts": counts,
                "records": rows,
                "my_sources": [mine] if mine else list(SOURCES)}


# ---------------------------------------------------------------- 对账


def _handover_occupancy(repo: Repository, round_id: str
                        ) -> tuple[dict[str, str], dict[str, str]]:
    by_conf: dict[str, str] = {}
    by_barcode: dict[str, str] = {}
    for ho in repo.exam.handovers.values():
        if ho.round_id != round_id or not ho.occupying:
            continue
        for item in ho.items:
            by_conf.setdefault(item.confirmation_id, ho.id)
            if item.barcode:
                by_barcode.setdefault(item.barcode, ho.id)
    return by_conf, by_barcode


def _barcode_conflicts(repo: Repository, round_id: str) -> dict[str, set[str]]:
    """同轮现行收卷记录共用条码的确认号映射（含自身，用于逐行提示）。"""
    groups: dict[str, set[str]] = {}
    for (cid, source), rec in current_records(repo, round_id).items():
        if source != COLLECTION or rec.kind != KIND_COLLECTED or not rec.barcode:
            continue
        groups.setdefault(rec.barcode, set()).add(cid)
    conflicts: dict[str, set[str]] = {}
    for cids in groups.values():
        if len(cids) < 2:
            continue
        for cid in cids:
            conflicts[cid] = set(cids) - {cid}
    return conflicts


def _row_blockers(repo: Repository, rnd: exam.ExamRound,
                  conf: exam.Confirmation) -> tuple[dict, list[dict]]:
    state = repo.exam
    session = rnd.sessions.get(conf.session_id)
    current = current_records(repo, rnd.id)
    monitor = current.get((conf.id, MONITOR))
    collection = current.get((conf.id, COLLECTION))
    occ_conf, occ_barcode = _handover_occupancy(repo, rnd.id)
    barcode_conflicts = _barcode_conflicts(repo, rnd.id)

    blockers: list[dict] = []
    if conf.status not in (exam.CONF_CONFIRMED, exam.CONF_FINISHED):
        blockers.append(_blocker("confirmation_not_held", conf.id,
                                 status=conf.status))
    if session is not None and exam.now_dt(repo) < session.end_dt:
        blockers.append(_blocker("session_not_finished", conf.id,
                                 end_at=session.end_at))
    if monitor is None:
        blockers.append(_blocker("monitor_missing", conf.id))
    elif monitor.kind == KIND_ABSENT:
        blockers.append(_blocker("absent", conf.id, revision=monitor.revision))
    elif session is not None and monitor.checked_in_at:
        at = exam.parse_ts(monitor.checked_in_at)
        if at < session.start_dt or at > session.end_dt:
            blockers.append(_blocker("checkin_out_of_window", conf.id,
                                     revision=monitor.revision,
                                     at=monitor.checked_in_at,
                                     start_at=session.start_at,
                                     end_at=session.end_at))
    if collection is None:
        blockers.append(_blocker("collection_missing", conf.id))
    elif collection.kind == KIND_RETRACTED:
        blockers.append(_blocker("collection_retracted", conf.id,
                                 revision=collection.revision))
    else:
        if session is not None and collection.collected_at:
            at = exam.parse_ts(collection.collected_at)
            if at < session.start_dt or at > session.end_dt:
                blockers.append(_blocker("collection_out_of_window", conf.id,
                                         revision=collection.revision,
                                         at=collection.collected_at,
                                         start_at=session.start_at,
                                         end_at=session.end_at))
        if (monitor is not None and monitor.kind == KIND_CHECKIN
                and monitor.checked_in_at and collection.collected_at
                and exam.parse_ts(monitor.checked_in_at)
                > exam.parse_ts(collection.collected_at)):
            blockers.append(_blocker("checkin_after_collection", conf.id,
                                     checked_in_at=monitor.checked_in_at,
                                     collected_at=collection.collected_at))
    others = barcode_conflicts.get(conf.id)
    if others:
        blockers.append(_blocker(
            "barcode_conflict", conf.id,
            barcode=collection.barcode if collection else None,
            other_confirmations=sorted(others)))
    if conf.id in occ_conf:
        blockers.append(_blocker("confirmation_in_handover", conf.id,
                                 handover=occ_conf[conf.id]))
    if (collection is not None and collection.kind == KIND_COLLECTED
            and collection.barcode in occ_barcode):
        blockers.append(_blocker("barcode_in_handover", conf.id,
                                 barcode=collection.barcode,
                                 handover=occ_barcode[collection.barcode]))
    blockers.sort(key=lambda b: (BLOCKER_ORDER.index(b["code"])
                                 if b["code"] in BLOCKER_ORDER else 99,
                                 b.get("confirmation", "")))
    row = {
        "confirmation": conf.id,
        "student": conf.student_id,
        "session": conf.session_id,
        "seat": ({"desk": session.desk, "examiner": session.examiner,
                  "start_at": session.start_at, "end_at": session.end_at}
                 if session else None),
        "confirmation_status": conf.status,
        "ready": not blockers,
        "basis": {
            MONITOR: ({"record": monitor.id, "revision": monitor.revision,
                       "kind": monitor.kind,
                       "checked_in_at": monitor.checked_in_at}
                      if monitor else None),
            COLLECTION: ({"record": collection.id,
                          "revision": collection.revision,
                          "kind": collection.kind,
                          "barcode": collection.barcode,
                          "collected_at": collection.collected_at}
                         if collection else None),
        },
        "blockers": blockers,
    }
    return row, blockers


def reconcile(repo: Repository, principal: Principal, round_id: str) -> dict:
    """逐确认号（逐人）显示能否送评、采用的来源修订与阻塞原因。"""
    with repo.lock:
        rnd = _get_round(repo, round_id)
        if principal.role not in COURSE_ROLES:
            # 工作人员可看与自己相关的来源，但不能看整轮名单对账；教务专用。
            raise forbidden("只有教务可以查看整轮交卷对账")
        refresh_handovers(repo)
        confirmations = sorted(
            (c for c in repo.exam.confirmations.values() if c.round_id == rnd.id),
            key=lambda c: c.id)

        rows = []
        for conf in confirmations:
            row, _ = _row_blockers(repo, rnd, conf)
            acc = repo.accounts.get(conf.student_id)
            row["student_name"] = acc.display_name if acc else conf.student_id
            rows.append(row)
        by_student: dict[str, list[str]] = {}
        for row in rows:
            by_student.setdefault(row["student"], []).append(row["confirmation"])
        return {
            "round": rnd.id, "title": rnd.title,
            "generated_at": exam.now_iso(repo),
            "handover_staff": dict(getattr(rnd, "handover_staff", {}) or {}),
            "rows": rows,
            "students": [{"student": sid, "confirmations": cids}
                         for sid, cids in sorted(by_student.items())],
            "counts": {
                "confirmations": len(rows),
                "ready": sum(1 for r in rows if r["ready"]),
                "blocked": sum(1 for r in rows if not r["ready"]),
            },
        }


# ---------------------------------------------------------------- 交接单


def _canonical_fingerprint(items: list[dict]) -> str:
    norm = sorted(
        ({"confirmation": i["confirmation"],
          "monitor": i["monitor"],
          "collection": i["collection"]} for i in items),
        key=lambda x: x["confirmation"])
    return json.dumps(norm, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _basis_token(entry, cid: str, source: str) -> Optional[str]:
    """依据可以是修订号、记录 id 或 {revision|record}；统一成字符串比较。"""
    if entry in (None, ""):
        return None
    if isinstance(entry, dict):
        value = _pick(entry, "revision", "rev", "record", "id")
    else:
        value = entry
    if value in (None, ""):
        return None
    return str(value).strip()


def _basis_matches(entry, rec: SourceRecord, cid: str, source: str) -> bool:
    token = _basis_token(entry, cid, source)
    if token is None:
        return True
    return token == str(rec.revision) or token == rec.id


def _resolve_basis(cid: str, monitor_rec: Optional[SourceRecord],
                   collection_rec: Optional[SourceRecord],
                   raw_basis: Optional[dict]) -> tuple[int, int]:
    """校验两份依据仍是现行修订；未给依据时采用当前修订。"""
    if monitor_rec is None or collection_rec is None:
        raise conflict("handover_not_ready",
                       "确认号 %s 缺少监考或收卷来源记录，不能送评" % cid,
                       confirmation=cid)
    raw_basis = raw_basis if isinstance(raw_basis, dict) else {}
    for source, rec, keys in (
            (MONITOR, monitor_rec, (MONITOR, "monitor_revision", "监考")),
            (COLLECTION, collection_rec,
             (COLLECTION, "collection_revision", "收卷"))):
        entry = _pick(raw_basis, *keys)
        if entry is not None and not _basis_matches(entry, rec, cid, source):
            raise conflict("stale_basis",
                           "确认号 %s 的%s依据已不是现行修订"
                           % (cid, "监考" if source == MONITOR else "收卷"),
                           confirmation=cid, source=source,
                           expected=rec.revision, record=rec.id)
    return monitor_rec.revision, collection_rec.revision


def create_handover(repo: Repository, principal: Principal, round_id: str,
                    payload: dict) -> tuple[Handover, bool]:
    """教务按对账结果发起交接；返回 (交接单, 是否本次新建)。"""
    _need_course(principal)
    with repo.lock:
        state = repo.exam
        rnd = _get_round(repo, round_id)
        handover_staff(repo, rnd)  # 必须先指定接收人，否则无人能签收
        refresh_handovers(repo)
        request_id = _norm_text(_pick(payload, "request_id", "request",
                                      "requestId", "请求号"))
        if not request_id:
            raise bad_request("request_id_required", "发起交接必须提供请求号")
        raw_items = payload.get("items") or payload.get("selections")
        if not isinstance(raw_items, list) or not raw_items:
            raise bad_request("items_required", "至少选择一份可送评答卷")

        prepared: list[dict] = []
        seen: set[str] = set()
        for index, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                raise bad_request("item_bad", "交接项目必须是对象")
            cid = _norm_text(_pick(raw, "confirmation", "confirmation_id",
                                   "cfm", "确认号"))
            if not cid:
                raise bad_request("confirmation_required",
                                  "交接项目缺少确认号")
            if cid in seen:
                raise bad_request("duplicate_handover_item",
                                  "同一确认号在交接单中重复：%s" % cid,
                                  confirmation=cid)
            seen.add(cid)
            basis = raw.get("basis") if isinstance(raw.get("basis"), dict) else raw
            prepared.append({"confirmation": cid, "basis": basis,
                             "index": index})

        # 指纹只取决于选择与依据修订，用于请求号幂等判定。
        fingerprint_input = []
        errors: list[dict] = []
        current = current_records(repo, rnd.id)
        resolved: list[tuple[dict, exam.Confirmation, exam.Session,
                             SourceRecord, SourceRecord, int, int]] = []
        for item in prepared:
            cid = item["confirmation"]
            conf = state.confirmations.get(cid)
            if conf is None or conf.round_id != rnd.id:
                errors.append({"confirmation": cid, "code": "confirmation_unknown",
                               "message": "确认号不存在或不属于本轮"})
                continue
            session = rnd.sessions.get(conf.session_id)
            row, blockers = _row_blockers(repo, rnd, conf)
            monitor = current.get((cid, MONITOR))
            collection = current.get((cid, COLLECTION))
            # 只把“非占用类”阻塞算进这次选择；占用类留给请求号幂等判定
            # （原样重传必须返回原单）。
            item_errors = [b for b in blockers
                           if b["code"] not in HANDOVER_OCCUPY_BLOCKERS]
            if item_errors:
                errors.extend([{**b, "confirmation": cid}
                               for b in item_errors])
                continue
            try:
                mrev, crev = _resolve_basis(cid, monitor, collection,
                                            item["basis"])
            except Exception as exc:
                errors.append({"confirmation": cid,
                               "code": getattr(exc, "code", "bad_basis"),
                               "message": getattr(exc, "message", str(exc))})
                continue
            fingerprint_input.append({"confirmation": cid, "monitor": mrev,
                                      "collection": crev})
            resolved.append((item, conf, session, monitor, collection, mrev, crev))

        # 先按请求号做幂等：同一轮同一请求号原样重传返回原单（即使这些答卷
        # 已被该单占用），内容不同则报冲突。原单已撤回/退回后不再返回旧单，
        # 允许教务用同一请求号重新发起。
        fingerprint = _canonical_fingerprint(fingerprint_input)
        replay = None
        for existing in state.handovers.values():
            if (existing.round_id == rnd.id
                    and existing.request_id == request_id
                    and existing.status in OCCUPYING_STATUSES):
                if existing.request_fingerprint == fingerprint:
                    replay = existing
                else:
                    raise conflict(
                        "request_conflict",
                        "本轮请求号 %s 已用于不同的交接内容" % request_id,
                        request=request_id, handover=existing.id)
        if replay is not None:
            return replay, False
        if errors:
            raise conflict("handover_rejected",
                           "整单未生成：有 %d 份答卷不能送评或依据已失效"
                           % len({e["confirmation"] for e in errors}),
                           errors=errors)

        # 这些确认号/条码若被别的现行交接单占用，则不能重复送评。
        occupied: list[dict] = []
        occ_conf, occ_barcode = _handover_occupancy(repo, rnd.id)
        if replay is None:
            for item, conf, session, monitor, collection, mrev, crev in resolved:
                if conf.id in occ_conf:
                    occupied.append({"confirmation": conf.id,
                                     "code": "confirmation_in_handover",
                                     "handover": occ_conf[conf.id]})
                elif collection is not None and collection.barcode in occ_barcode:
                    occupied.append({"confirmation": conf.id,
                                     "code": "barcode_in_handover",
                                     "barcode": collection.barcode,
                                     "handover": occ_barcode[collection.barcode]})
        if occupied:
            raise conflict("handover_conflict",
                           "有 %d 份答卷已被其他交接单占用"
                           % len({o["confirmation"] for o in occupied}),
                           errors=occupied)


        at = exam.now_iso(repo)
        ho = Handover(state.handover_seq.next(), rnd.id, request_id,
                      fingerprint, at, principal.id)
        for item, conf, session, monitor, collection, mrev, crev in resolved:
            ho.items.append(HandoverItem(
                conf.id, conf.student_id, conf.session_id,
                collection.barcode or "", monitor.id, mrev,
                collection.id, crev,
                monitor.checked_in_at, collection.collected_at or "",
                session.desk if session else "", session.examiner if session else "",
                session.start_at if session else "",
                session.end_at if session else ""))
        state.handovers[ho.id] = ho
        return ho, True


def _handover_diffs(repo: Repository, ho: Handover) -> list[dict]:
    """交接时冻结的两份来源修订被替换，或条码与别的确认号现行收卷冲突。"""
    round_records = current_records(repo, ho.round_id)
    barcode_conflicts = _barcode_conflicts(repo, ho.round_id)
    diffs: list[dict] = []
    for item in ho.items:
        monitor = round_records.get((item.confirmation_id, MONITOR))
        collection = round_records.get((item.confirmation_id, COLLECTION))
        if (monitor is None or monitor.revision != item.monitor_revision
                or monitor.id != item.monitor_record_id):
            diffs.append({"confirmation": item.confirmation_id,
                          "kind": "source_revision_replaced",
                          "source": MONITOR,
                          "frozen": item.monitor_revision,
                          "current": monitor.revision if monitor else None})
        if (collection is None
                or collection.revision != item.collection_revision
                or collection.id != item.collection_record_id):
            diffs.append({"confirmation": item.confirmation_id,
                          "kind": "source_revision_replaced",
                          "source": COLLECTION,
                          "frozen": item.collection_revision,
                          "current": collection.revision if collection else None})
        others = barcode_conflicts.get(item.confirmation_id)
        if others:
            diffs.append({"confirmation": item.confirmation_id,
                          "kind": "barcode_conflict",
                          "barcode": item.barcode,
                          "other_confirmations": sorted(others)})
    return diffs


def refresh_handovers(repo: Repository, at: Optional[str] = None) -> dict:
    """把签收前的差异转为待撤回（粘滞），把签收后的差异标记为待核查。"""
    at = at or exam.now_iso(repo)
    marked_withdraw: list[str] = []
    flagged: list[str] = []
    for ho in repo.exam.handovers.values():
        if ho.status == HANDOVER_SUBMITTED:
            diffs = _handover_diffs(repo, ho)
            if diffs:
                ho.status = HANDOVER_PENDING_WITHDRAW
                ho.pending_withdraw_at = at
                ho.pending_withdraw_reasons = diffs
                marked_withdraw.append(ho.id)
        elif ho.status == HANDOVER_SIGNED and not ho.check_required:
            diffs = _handover_diffs(repo, ho)
            if diffs:
                ho.check_required = True
                ho.check_reasons = diffs
                flagged.append(ho.id)
    return {"pending_withdraw": marked_withdraw, "needs_review": flagged}


def _receipt(ho: Handover) -> dict:
    return {
        "receipt": ho.receipt_id, "handover": ho.id, "round": ho.round_id,
        "status": ho.status, "signed_at": ho.signed_at,
        "signed_by": ho.signed_by,
        "checked": not ho.check_required,
        "check_required": ho.check_required,
        "check_reasons": list(ho.check_reasons),
        "items": [i.as_dict() for i in ho.items],
    }


def sign_handover(repo: Repository, principal: Principal, handover_id: str
                  ) -> tuple[Handover, bool]:
    """评分组指定接收人整单签收；重试返回原回执。"""
    with repo.lock:
        ho = _get_handover(repo, handover_id)
        rnd = _get_round(repo, ho.round_id)
        _need_staff_role(repo, principal, rnd, RECEIVER_KEY)
        refresh_handovers(repo)
        if ho.status == HANDOVER_SIGNED:
            return ho, False  # 幂等重试：原回执与当前核查标记
        if ho.status == HANDOVER_PENDING_WITHDRAW:
            raise conflict("handover_pending_withdraw",
                           "交接单 %s 已进入待撤回，不能签收" % ho.id,
                           handover=ho.id,
                           reasons=ho.pending_withdraw_reasons)
        if ho.status in (HANDOVER_WITHDRAWN, HANDOVER_RETURNED):
            raise conflict("handover_closed",
                           "交接单 %s 已结束（%s），不能签收" % (ho.id, ho.status),
                           handover=ho.id, status=ho.status)
        at = exam.now_iso(repo)
        ho.status = HANDOVER_SIGNED
        ho.signed_at = at
        ho.signed_by = principal.id
        ho.receipt_id = rnd.id + "-" + ho.id + "-R1"
        # 签收时再查一次：签收这一刻之前出现的差异也算“签收前”。
        diffs = _handover_diffs(repo, ho)
        if diffs:
            ho.check_required = True
            ho.check_reasons = diffs
        return ho, True


def withdraw_handover(repo: Repository, principal: Principal, handover_id: str,
                      reason: str = "") -> Handover:
    """教务撤回未签收交接单，释放确认号与条码占用。"""
    _need_course(principal)
    with repo.lock:
        ho = _get_handover(repo, handover_id)
        if ho.status == HANDOVER_WITHDRAWN:
            return ho  # 幂等
        if ho.status == HANDOVER_SIGNED:
            raise conflict("handover_signed",
                           "交接单 %s 已签收，只能登记整单退回" % ho.id,
                           handover=ho.id)
        if ho.status == HANDOVER_RETURNED:
            raise conflict("handover_closed", "交接单已退回，不能撤回",
                           handover=ho.id, status=ho.status)
        at = exam.now_iso(repo)
        ho.status = HANDOVER_WITHDRAWN
        ho.closed_at = at
        ho.close_reason = reason or "withdrawn_by_course"
        return ho


def return_handover(repo: Repository, principal: Principal, handover_id: str,
                    reason: str = "") -> Handover:
    """教务登记整单退回（已签收后释放占用，允许重新交接）。"""
    _need_course(principal)
    with repo.lock:
        ho = _get_handover(repo, handover_id)
        if ho.status == HANDOVER_RETURNED:
            return ho  # 幂等
        if ho.status != HANDOVER_SIGNED:
            raise conflict("handover_not_signed",
                           "交接单 %s 尚未签收，请使用撤回" % ho.id,
                           handover=ho.id, status=ho.status)
        refresh_handovers(repo)
        at = exam.now_iso(repo)
        ho.status = HANDOVER_RETURNED
        ho.closed_at = at
        ho.close_reason = reason or "returned_by_course"
        # 回执原样保留（receipt_id / signed_at / signed_by 不清空）。
        return ho


# ---------------------------------------------------------------- 视图


def handover_view(repo: Repository, principal: Principal, ho: Handover) -> dict:
    rnd = repo.exam.rounds.get(ho.round_id)
    staff = dict(getattr(rnd, "handover_staff", {}) or {}) if rnd else {}
    is_course = principal.role in COURSE_ROLES
    is_receiver = staff.get(RECEIVER_KEY) == principal.id
    if not (is_course or is_receiver):
        raise forbidden("只有教务或本轮评分组接收人可以查看该交接单")
    data = ho.as_dict()
    data["receiver"] = staff.get(RECEIVER_KEY)
    data["round_title"] = rnd.title if rnd else None
    return data


def list_handovers(repo: Repository, principal: Principal,
                   round_id: Optional[str] = None,
                   mine: bool = False) -> dict:
    with repo.lock:
        refresh_handovers(repo)
        if mine:
            items = [ho for ho in repo.exam.handovers.values()
                     if not round_id or ho.round_id == round_id]
            items = [ho for ho in items
                     if repo.exam.rounds.get(ho.round_id)
                     and repo.exam.rounds[ho.round_id].handover_staff.get(
                         RECEIVER_KEY) == principal.id]
        else:
            if principal.role not in COURSE_ROLES:
                raise forbidden("只有教务可以查看全部交接单")
            items = [ho for ho in repo.exam.handovers.values()
                     if not round_id or ho.round_id == round_id]
        items.sort(key=lambda h: (h.created_at, h.id))
        return {"handovers": [ho.as_dict() for ho in items],
                "counts": _handover_counts(items)}


def _handover_counts(items: list[Handover]) -> dict:
    counts: dict[str, int] = {}
    for ho in items:
        counts[ho.status] = counts.get(ho.status, 0) + 1
    counts["total"] = len(items)
    # 只有已签收且差异尚未通过“整单退回”关闭的单仍需提示核查。
    counts["needs_review"] = sum(
        1 for ho in items
        if ho.check_required and ho.status == HANDOVER_SIGNED)
    return counts
