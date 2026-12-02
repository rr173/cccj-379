"""整仓 JSON 快照持久化（零依赖）。

服务重启后从快照恢复：账号、提交/题页/公式/评分/裁决/发布成绩/复评工单，
以及考试轮次、场次、名单、申请、通知、确认、补位批次和全部 id 序列计数器。

* 写入走 ``临时文件 + fsync + os.replace`` 原子替换，不会留下半份状态；
* 时间戳都是带时区 ISO 字符串，通知过期/开考失效在恢复后按同一时钟判定，
  已过期的通知状态本身也是终态，不会因重启复活；
* 序列计数器一并落盘，重启后发号只增不减，不会重复分配。

快照是本服务自己生成的可信状态；读取时仍按 dataclass 字段重建，
多余/缺失字段都不会污染对象图。
"""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
from typing import Any

from . import exam as exam_mod
from . import handover as handover_mod
from . import cert as cert_mod
from .identity import Span
from .store import (Account, Adjudication, Citation, Deduction, Formula,
                     FormulaRevision, ItemDef, Page, PageVersion,
                     PublishResult, Publication, RecheckCase, Repository,
                     Review, ReviewItem, Submission, now)

# 所有需要落盘的 dataclass，用“模块.类名”做类型标签。
_REGISTRY: dict[str, type] = {}
for _cls in (Span, Account, FormulaRevision, Formula, Citation, PageVersion,
             ItemDef, Page, Deduction, ReviewItem, Review, Adjudication,
             PublishResult, RecheckCase, Publication, Submission,
             exam_mod.Requirement, exam_mod.Session, exam_mod.RosterEntry,
             exam_mod.Application, exam_mod.Notice, exam_mod.Confirmation,
             exam_mod.FillAllocation, exam_mod.FillBatch, exam_mod.ExamRound,
             handover_mod.SourceRecord, handover_mod.RecordBatch,
             handover_mod.HandoverItem, handover_mod.Handover,
             cert_mod.FrozenBasis, cert_mod.Cert, cert_mod.OutboxMessage):
    _REGISTRY["%s.%s" % (_cls.__module__, _cls.__name__)] = _cls


def dump(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        out = {"__type__": "%s.%s" % (type(obj).__module__, type(obj).__name__)}
        for f in dataclasses.fields(obj):
            out[f.name] = dump(getattr(obj, f.name))
        return out
    if isinstance(obj, dict):
        return {str(k): dump(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [dump(v) for v in obj]
    return obj


def load(data: Any) -> Any:
    if isinstance(data, dict) and "__type__" in data:
        tag = data["__type__"]
        cls = _REGISTRY.get(tag)
        if cls is None:
            raise ValueError("未知的状态类型：%s" % tag)
        kwargs = {}
        for f in dataclasses.fields(cls):
            if f.name in data:
                kwargs[f.name] = load(data[f.name])
        return cls(**kwargs)
    if isinstance(data, dict):
        return {k: load(v) for k, v in data.items()}
    if isinstance(data, list):
        return [load(v) for v in data]
    return data


_SEQ_ATTRS = {
    "SUB": "_sub", "PG": "_page", "FX": "_formula", "RV": "_review",
    "ADJ": "_adj", "RES": "_result", "RC": "_recheck", "PUB": "_pub",
}
_EXAM_SEQ_ATTRS = {
    "RND": "round_seq", "SES": "session_seq", "APP": "app_seq",
    "NTF": "notice_seq", "CFM": "conf_seq", "FILL": "fill_seq",
    "REC": "record_seq", "REB": "record_batch_seq", "HAND": "handover_seq",
}
_CERT_SEQ_ATTRS = {
    "CERT": "cert_seq", "MSG": "msg_seq",
}


def snapshot(repo: Repository) -> dict:
    seqs = {name: getattr(repo, attr)._n for name, attr in _SEQ_ATTRS.items()}
    seqs.update({name: getattr(repo.exam, attr)._n
                 for name, attr in _EXAM_SEQ_ATTRS.items()})
    seqs.update({name: getattr(repo.certs, attr)._n
                 for name, attr in _CERT_SEQ_ATTRS.items()})
    return {
        "format": "arch-review-exam-state",
        "version": 3,
        "saved_at": now(),
        "accounts": [dump(a) for a in repo.accounts.values()],
        "seqs": seqs,
        "submissions": [dump(s) for s in repo.submissions.values()],
        "exam": {
            "rounds": [dump(r) for r in repo.exam.rounds.values()],
            "applications": [dump(a) for a in repo.exam.applications.values()],
            "notices": [dump(n) for n in repo.exam.notices.values()],
            "confirmations": [dump(c) for c in repo.exam.confirmations.values()],
            "fill_batches": [dump(b) for b in repo.exam.fill_batches.values()],
            "records": [dump(r) for r in repo.exam.records.values()],
            "record_batches": [dump(b) for b in repo.exam.record_batches.values()],
            "handovers": [dump(h) for h in repo.exam.handovers.values()],
        },
        "certs": {
            "certs": [dump(c) for c in repo.certs.certs.values()],
            "outbox": [dump(m) for m in repo.certs.outbox.values()],
            "by_request": dict(repo.certs.by_request),
            "subject_seq": dict(repo.certs.subject_seq),
        },
    }


def save_repo(repo: Repository, path: str | None = None) -> str:
    path = path or repo.state_path
    if not path:
        raise ValueError("未配置状态文件路径")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    payload = json.dumps(snapshot(repo), ensure_ascii=False, indent=2)
    fd, tmp_path = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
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
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return path


def load_repo(path: str) -> Repository:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    repo = Repository(state_path=path)
    accounts = [load(a) for a in data.get("accounts", [])]
    repo.accounts = {a.id: a for a in accounts}
    submissions = [load(s) for s in data.get("submissions", [])]
    repo.submissions = {s.id: s for s in submissions}
    for name, n in data.get("seqs", {}).items():
        if name in _SEQ_ATTRS:
            getattr(repo, _SEQ_ATTRS[name]).restore(int(n))
        elif name in _EXAM_SEQ_ATTRS:
            getattr(repo.exam, _EXAM_SEQ_ATTRS[name]).restore(int(n))
        elif name in _CERT_SEQ_ATTRS:
            getattr(repo.certs, _CERT_SEQ_ATTRS[name]).restore(int(n))
    exam_data = data.get("exam", {})
    rounds = [load(r) for r in exam_data.get("rounds", [])]
    repo.exam.rounds = {r.id: r for r in rounds}
    applications = [load(a) for a in exam_data.get("applications", [])]
    repo.exam.applications = {a.id: a for a in applications}
    notices = [load(n) for n in exam_data.get("notices", [])]
    repo.exam.notices = {n.id: n for n in notices}
    confirmations = [load(c) for c in exam_data.get("confirmations", [])]
    repo.exam.confirmations = {c.id: c for c in confirmations}
    batches = [load(b) for b in exam_data.get("fill_batches", [])]
    repo.exam.fill_batches = {b.id: b for b in batches}
    records = [load(r) for r in exam_data.get("records", [])]
    repo.exam.records = {r.id: r for r in records}
    record_batches = [load(b) for b in exam_data.get("record_batches", [])]
    repo.exam.record_batches = {b.id: b for b in record_batches}
    handovers = [load(h) for h in exam_data.get("handovers", [])]
    repo.exam.handovers = {h.id: h for h in handovers}
    cert_data = data.get("certs", {})
    certs = [load(c) for c in cert_data.get("certs", [])]
    repo.certs.certs = {c.cert_no: c for c in certs}
    messages = [load(m) for m in cert_data.get("outbox", [])]
    repo.certs.outbox = {m.id: m for m in messages}
    repo.certs.by_request = dict(cert_data.get("by_request", {}))
    repo.certs.subject_seq = {k: int(v)
                               for k, v in cert_data.get("subject_seq", {}).items()}
    return repo
