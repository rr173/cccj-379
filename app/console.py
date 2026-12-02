"""外部核验台：证号登记/失效账本与公众查询投影（独立进程、独立数据文件）。

核验台只保存对外核验所需的最小事实：证号、所属轮次（id+标题）、签发日期、
当前已确认状态（valid/invalid），以及内部用于“同轮同生至多一张有效证”排序
守卫的 ``student_id`` 与受理序号。它**不访问**校内成绩、题页或学员账号服务。

一致性规则（由本模块强制，HTTP 层只做鉴权与序列化）
----------------------------------------------------
1. 登记与失效消息都带稳定 ``message_id``：同一消息号原样重发返回首次结果
   （响应可能在网络上丢失，调用方重试时据此去重）；同号不同内容 409。
2. 证号唯一：同一证号的登记重复到达，绝不把已确认失效的证改回有效，
   也不改动任何其它证；只回当前已确认状态。
3. 每个 (轮次, 学员) 有单调 ``subject_seq``：序号更旧的“早先签发消息”迟到时
   拒绝（``stale_registration``），不能顶掉序号更新的有效证；序号更新的登记
   到达时若旧证在本台仍为 valid，则要求先送达失效（``prior_cert_still_valid``），
   保证收敛后同轮同生至多一张有效证。
4. 失效粘滞：证一旦被本台确认 invalid，任何登记/重试都不能复活它；
   失效消息本身幂等。失效先于登记到达时记 tombstone，登记落地即 born-invalid。
5. 公众查询 :meth:`ConsoleLedger.public_view` 只返回
   ``cert_no / status / round{id,title} / issued_at`` 五个字段。

持久化为该进程私有的 JSON 快照（原子替换），重启后账本与已处理消息完整保留。
"""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .errors import ApiError, bad_request, conflict

STATUS_VALID = "valid"
STATUS_INVALID = "invalid"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class ConsoleCert:
    cert_no: str
    request_id: str
    round_id: str
    round_title: str
    student_id: str
    subject_seq: int
    issued_at: str
    status: str = STATUS_VALID
    registered_at: str = ""
    invalid_reason: str = ""
    invalidated_at: str = ""
    register_message_id: str = ""
    invalidate_message_id: str = ""
    events: list[dict] = field(default_factory=list)


class ConsoleLedger:
    """核验台已确认状态的唯一账本。所有公共方法自带锁并在写后落盘。"""

    def __init__(self, state_path: Optional[str] = None) -> None:
        self.state_path = state_path
        self.lock = threading.RLock()
        self.certs: dict[str, ConsoleCert] = {}
        # message_id -> {"status": int, "body": dict, "response": dict}
        self.messages: dict[str, dict] = {}
        # cert_no -> 失效请求体（失效先于登记到达时的暂存墓碑）。
        self.tombstones: dict[str, dict] = {}

    # ------------------------------------------------------------ 持久化

    def save(self) -> str | None:
        if not self.state_path:
            return None
        directory = os.path.dirname(os.path.abspath(self.state_path))
        os.makedirs(directory, exist_ok=True)
        payload = {
            "format": "cert-console-ledger",
            "version": 1,
            "saved_at": now_iso(),
            "certs": [dataclasses.asdict(c) for c in self.certs.values()],
            "messages": self.messages,
            "tombstones": self.tombstones,
        }
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".console-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.state_path)
            try:
                dir_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return self.state_path

    @classmethod
    def load(cls, path: str) -> "ConsoleLedger":
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        ledger = cls(state_path=path)
        for raw in data.get("certs", []):
            cert = ConsoleCert(**{k: v for k, v in raw.items()
                                  if k in ConsoleCert.__dataclass_fields__})
            ledger.certs[cert.cert_no] = cert
        ledger.messages = dict(data.get("messages", {}))
        ledger.tombstones = dict(data.get("tombstones", {}))
        return ledger

    # ------------------------------------------------------------ 校验工具

    @staticmethod
    def _require(body: dict, keys: tuple[str, ...]) -> None:
        for key in keys:
            if body.get(key) in (None, ""):
                raise bad_request("bad_registration", "登记消息缺少字段：%s" % key,
                                  field=key)

    def _replay_or_conflict(self, mid: str, body: dict) -> Optional[tuple[int, dict]]:
        rec = self.messages.get(mid)
        if rec is None:
            return None
        if rec.get("body") != body:
            raise conflict("message_conflict",
                           "消息号 %s 已以不同内容处理过，拒绝同号改内容" % mid,
                           message_id=mid)
        return int(rec["status"]), dict(rec["response"])

    def _store_message(self, mid: str, body: dict, status: int,
                        response: dict) -> None:
        self.messages[mid] = {"status": status, "body": body, "response": response}

    # ------------------------------------------------------------ 登记

    def register(self, body: dict) -> tuple[int, dict]:
        """处理一条签发登记。返回 ``(HTTP 状态码, 响应体)``。"""
        self._require(body, ("message_id", "cert_no", "request_id", "round_id",
                             "round_title", "student_id", "subject_seq",
                             "issued_at"))
        try:
            seq = int(body["subject_seq"])
            if seq < 1:
                raise ValueError
        except (TypeError, ValueError):
            raise bad_request("bad_subject_seq", "subject_seq 必须是正整数")
        mid = str(body["message_id"])
        cert_no = str(body["cert_no"])
        with self.lock:
            replay = self._replay_or_conflict(mid, body)
            if replay is not None:
                return replay

            # 同一证号的重复登记（可能是新消息号的重发）：状态以账本为准，绝不复活。
            existing = self.certs.get(cert_no)
            if existing is not None:
                resp = {
                    "cert_no": cert_no, "status": existing.status,
                    "created": False, "replayed": True,
                    "round": {"id": existing.round_id, "title": existing.round_title},
                    "issued_at": existing.issued_at,
                    "message_id": mid,
                }
                self._store_message(mid, body, 200, resp)
                self.save()
                return 200, resp

            rid = str(body["round_id"])
            sid = str(body["student_id"])
            subject = lambda c: (c.round_id, c.student_id)  # noqa: E731

            # 顺序守卫 1：更旧序号的早先签发消息迟到，不能顶掉更新的有效证。
            newer = [c for c in self.certs.values()
                     if subject(c) == (rid, sid) and c.subject_seq > seq]
            if newer:
                raise conflict(
                    "stale_registration",
                    "登记消息的受理序号 %d 早于本台已登记的更新证明 %s（序号 %s）；"
                    "早先签发消息不能覆盖较新的有效证" % (
                        seq, ", ".join(c.cert_no for c in newer),
                        ", ".join(str(c.subject_seq) for c in newer)),
                    cert_no=cert_no, subject_seq=seq,
                    newer_certs=[c.cert_no for c in newer])

            # 顺序守卫 2：更新的登记到达时，同主体旧证在本台仍有效且未收到失效。
            older_valid = [c for c in self.certs.values()
                           if subject(c) == (rid, sid) and c.subject_seq < seq
                           and c.status == STATUS_VALID]
            if older_valid:
                raise conflict(
                    "prior_cert_still_valid",
                    "同轮同学员的旧证 %s 在核验台仍为有效，应先送达其失效登记，"
                    "再登记新证 %s（序号 %d）" % (
                        ", ".join(c.cert_no for c in older_valid), cert_no, seq),
                    cert_no=cert_no, subject_seq=seq,
                    prior_valid_certs=[c.cert_no for c in older_valid])

            at = now_iso()
            tomb = self.tombstones.pop(cert_no, None)
            cert = ConsoleCert(
                cert_no=cert_no, request_id=str(body["request_id"]),
                round_id=rid, round_title=str(body["round_title"]),
                student_id=sid, subject_seq=seq, issued_at=str(body["issued_at"]),
                status=STATUS_INVALID if tomb is not None else STATUS_VALID,
                registered_at=at,
                invalid_reason=(tomb or {}).get("reason", "") if tomb else "",
                invalidated_at=(tomb or {}).get("at", "") if tomb else "",
                register_message_id=mid)
            cert.events.append({"at": at, "kind": "registered", "message": mid,
                                "via": "tombstone" if tomb else "registration"})
            if tomb is not None:
                cert.events.append({"at": at, "kind": "invalidated_by_prior_message",
                                    "message": (tomb.get("message_id") or ""),
                                    "reason": tomb.get("reason", "")})
            self.certs[cert_no] = cert
            resp = {
                "cert_no": cert_no, "status": cert.status, "created": True,
                "registered_at": at, "round": {"id": rid, "title": cert.round_title},
                "issued_at": cert.issued_at, "message_id": mid,
            }
            self._store_message(mid, body, 201, resp)
            self.save()
            return 201, resp

    # ------------------------------------------------------------ 失效

    def invalidate(self, body: dict) -> tuple[int, dict]:
        self._require(body, ("message_id", "cert_no"))
        mid = str(body["message_id"])
        cert_no = str(body["cert_no"])
        with self.lock:
            replay = self._replay_or_conflict(mid, body)
            if replay is not None:
                return replay

            at = str(body.get("at") or now_iso())
            reason = str(body.get("reason") or "basis_changed")
            cert = self.certs.get(cert_no)
            if cert is None:
                # 失效先于登记到达：留墓碑；登记落地时该证直接 born-invalid。
                self.tombstones[cert_no] = dict(body)
                resp = {"cert_no": cert_no, "status": STATUS_INVALID,
                        "recorded": "tombstone", "applied": False,
                        "message_id": mid, "at": at}
                self._store_message(mid, body, 200, resp)
                self.save()
                return 200, resp

            if cert.status == STATUS_VALID:
                cert.status = STATUS_INVALID
                cert.invalid_reason = reason
                cert.invalidated_at = at
                cert.invalidate_message_id = mid
                cert.events.append({"at": at, "kind": "invalidated",
                                    "message": mid, "reason": reason,
                                    "reasons": body.get("reasons") or []})
            # 已失效：粘滞且幂等，重复失效只回当前状态。
            resp = {"cert_no": cert_no, "status": cert.status, "created": False,
                    "invalidated_at": cert.invalidated_at,
                    "message_id": mid}
            self._store_message(mid, body, 200, resp)
            self.save()
            return 200, resp

    # ------------------------------------------------------------ 查询

    def public_view(self, cert_no: str) -> dict:
        """公众投影：严格白名单字段，不含学员 id、成绩、依据或任何账号信息。"""
        with self.lock:
            cert = self.certs.get(cert_no)
            if cert is None:
                raise ApiError(404, "cert_not_found",
                               "核验台没有证号 %s 的登记记录" % cert_no,
                               {"cert_no": cert_no})
            return {
                "cert_no": cert.cert_no,
                "status": cert.status,
                "round": {"id": cert.round_id, "title": cert.round_title},
                "issued_at": cert.issued_at,
            }

    def ledger_view(self) -> dict:
        """课程组/联调视角的完整账本（含内部 subject 键与消息去重记录）。"""
        with self.lock:
            per_subject: dict[str, list[dict]] = {}
            for c in self.certs.values():
                per_subject.setdefault("%s|%s" % (c.round_id, c.student_id), []).append(
                    {"cert_no": c.cert_no, "subject_seq": c.subject_seq,
                     "status": c.status, "issued_at": c.issued_at})
            return {
                "service": "cert-console",
                "cert_count": len(self.certs),
                "message_count": len(self.messages),
                "tombstone_count": len(self.tombstones),
                "certs": [dataclasses.asdict(c) for c in
                          sorted(self.certs.values(), key=lambda c: c.issued_at)],
                "subjects": {k: sorted(v, key=lambda x: x["subject_seq"])
                             for k, v in sorted(per_subject.items())},
                "tombstones": dict(self.tombstones),
            }

    def consistency_check(self) -> list[str]:
        """自检：每个 (轮次,学员) 至多一张 valid 证。返回违规描述列表（空=一致）。"""
        problems: list[str] = []
        groups: dict[str, list[ConsoleCert]] = {}
        for c in self.certs.values():
            groups.setdefault("%s|%s" % (c.round_id, c.student_id), []).append(c)
        for key, certs in groups.items():
            valids = [c.cert_no for c in certs if c.status == STATUS_VALID]
            if len(valids) > 1:
                problems.append("subject %s has multiple valid certs: %s"
                                 % (key, valids))
        return problems
