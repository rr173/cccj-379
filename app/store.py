"""内存存储与领域对象。

全部位置字段均为 Unicode 码点下标，区间左闭右开。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .identity import Span


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Seq:
    def __init__(self, prefix: str):
        self.prefix = prefix
        self._n = 0
        self._lock = threading.Lock()

    def next(self) -> str:
        with self._lock:
            self._n += 1
            return "%s-%04d" % (self.prefix, self._n)

    def restore(self, n: int) -> None:
        """从快照恢复已发出的序号计数器，保证重启后不重复发号。"""
        with self._lock:
            self._n = max(self._n, int(n))


@dataclass
class FormulaRevision:
    no: int
    text: str
    note: str
    created_at: str
    created_by: str


@dataclass
class Formula:
    id: str
    submission_id: str
    display: str
    revisions: list[FormulaRevision] = field(default_factory=list)

    @property
    def text(self) -> str:
        return self.revisions[-1].text

    @property
    def revision(self) -> int:
        return self.revisions[-1].no


@dataclass
class Citation:
    """题页正文里对某个公式的一次引用。

    ordinal 是同一公式在本页第几次被引用；frev 是引用发生时的公式修订号，
    用于判断“同一 id 的公式正文是否在该引用上发生了变化”。
    """

    fid: str
    ordinal: int
    start: int
    end: int
    text: str
    frev: int = 1
    index: int = 0          # 本页第几个引用标记（按出现位置排序）

    @property
    def range(self) -> tuple[int, int]:
        return (self.start, self.end)

    def as_dict(self) -> dict:
        return {"formula": self.fid, "ordinal": self.ordinal, "frev": self.frev,
                "index": self.index, "start": self.start, "end": self.end,
                "text": self.text}


@dataclass
class PageVersion:
    page_id: str
    no: int
    text: str
    citations: list[Citation]
    reason: str
    note: str
    created_at: str
    created_by: str
    parent: Optional[int]

    def citation_list(self) -> list[dict]:
        return [c.as_dict() for c in self.citations]


@dataclass
class ItemDef:
    """题项：题页上一处需要独立评分的要求。

    quote 是稳定的识别锚点（短句），用于跨版本认出“这是同一题项”。
    region_quote 是本题正文（可跨段），用于界定本题材料范围：只有落在本题
    正文内的公式引用，才会因改动而冻结本题的评分。未给出时退化为 quote。
    """

    id: str
    page_id: str
    label: str
    max_score: float
    quote: str
    occurrence: int
    region_quote: str = ""
    region_occurrence: int = 0

    def as_dict(self) -> dict:
        return {"id": self.id, "label": self.label, "max_score": self.max_score,
                "quote": self.quote, "quote_occurrence": self.occurrence,
                "region": self.region_quote or None,
                "region_occurrence": self.region_occurrence}


@dataclass
class Page:
    id: str
    submission_id: str
    title: str
    versions: list[PageVersion] = field(default_factory=list)
    items: list[ItemDef] = field(default_factory=list)

    @property
    def latest(self) -> PageVersion:
        return self.versions[-1]

    def version(self, no: int) -> Optional[PageVersion]:
        for v in self.versions:
            if v.no == no:
                return v
        return None

    def item(self, item_id: str) -> Optional[ItemDef]:
        for it in self.items:
            if it.id == item_id:
                return it
        return None


@dataclass
class Deduction:
    points: float
    reason: str
    span: Optional[Span]


@dataclass
class ReviewItem:
    item_id: str
    score: float
    max_score: float
    deductions: list[Deduction]
    basis: list[Span]

    def evidence(self) -> list[Span]:
        """评分员明确看过并用作依据的全部文字：评分锚点、扣项位置、显式依据。"""
        spans = list(self.basis)
        for d in self.deductions:
            if d.span is not None:
                spans.append(d.span)
        return spans

    def as_dict(self) -> dict:
        return {
            "item": self.item_id,
            "score": self.score,
            "max": self.max_score,
            "deductions": [
                {"points": d.points, "reason": d.reason,
                 "span": d.span.as_dict() if d.span else None}
                for d in self.deductions
            ],
            "basis": [s.as_dict() for s in self.basis],
        }


@dataclass
class Review:
    id: str
    submission_id: str
    page_id: str
    version: int
    reviewer_id: str
    note: str
    created_at: str
    items: dict[str, ReviewItem] = field(default_factory=dict)


@dataclass
class Adjudication:
    id: str
    submission_id: str
    page_id: str
    item_id: str
    version: int
    adjudicator_id: str
    score: float
    note: str
    based_on: list[str]
    created_at: str


@dataclass
class PublishResult:
    id: str
    submission_id: str
    page_id: str
    item_id: str
    version: int
    score: float
    max_score: float
    support: str                  # double / adjudicated_single / adjudicated_conflict / recheck
    support_reviews: list[str]
    adjudication: Optional[str]
    materials: dict[str, int]
    published_at: str
    published_by: str
    recheck_id: Optional[str] = None
    supersedes: Optional[str] = None
    superseded_by: Optional[str] = None


@dataclass
class RecheckCase:
    id: str
    submission_id: str
    page_id: str
    item_id: str
    result_id: str
    from_version: int
    to_version: int
    reason: str
    frozen_evidence: list[dict]
    status: str = "open"          # open / closed
    created_at: str = ""
    decision: Optional[dict] = None


@dataclass
class Publication:
    id: str
    submission_id: str
    at: str
    by: str
    materials: dict[str, int]
    result_ids: list[str]


@dataclass
class Submission:
    id: str
    student_id: str
    title: str
    created_at: str
    formulas: dict[str, Formula] = field(default_factory=dict)
    pages: dict[str, Page] = field(default_factory=dict)
    reviews: dict[str, Review] = field(default_factory=dict)
    adjudications: dict[str, Adjudication] = field(default_factory=dict)
    results: dict[str, PublishResult] = field(default_factory=dict)
    rechecks: dict[str, RecheckCase] = field(default_factory=dict)
    publications: list[Publication] = field(default_factory=list)


@dataclass
class Account:
    id: str
    role: str
    display_name: str
    token: str


class Repository:
    def __init__(self, state_path: Optional[str] = None):
        self.accounts: dict[str, Account] = {}
        self.submissions: dict[str, Submission] = {}
        self._sub = Seq("SUB")
        self._page = Seq("PG")
        self._formula = Seq("FX")
        self._review = Seq("RV")
        self._adj = Seq("ADJ")
        self._result = Seq("RES")
        self._recheck = Seq("RC")
        self._pub = Seq("PUB")
        self.lock = threading.RLock()
        # 持久化快照路径；None 表示纯内存（既有测试与临时场景）。
        self.state_path = state_path
        # 可注入时钟：返回带时区的 datetime；None 时用真实 UTC。
        self.clock = None
        # 实操考试轮次状态（延迟导入避免循环依赖）。
        from .exam import ExamState
        self.exam = ExamState()
        # 实操报考资格证明（申请签发 / 依据冻结 / 失效联动 / 核验台发件箱）。
        from .cert import CertState
        self.certs = CertState()

    def persist(self) -> None:
        """把整个仓储（点评 + 排考）原子写入 state_path；未配置路径时无操作。"""
        if not self.state_path:
            return
        from .persistence import save_repo
        save_repo(self)

    # ---- 账号 ----
    def add_account(self, account_id: str, role: str, display: str) -> Account:
        from .model import ROLES
        if role not in ROLES:
            raise ValueError("未知角色：%s" % role)
        acc = Account(account_id, role, display, "tok-" + account_id)
        self.accounts[account_id] = acc
        return acc

    def by_token(self, token: str) -> Optional[Account]:
        for acc in self.accounts.values():
            if acc.token == token:
                return acc
        return None

    # ---- id ----
    def new_submission_id(self) -> str:
        return self._sub.next()

    def new_page_id(self) -> str:
        return self._page.next()

    def new_review_id(self) -> str:
        return self._review.next()

    def new_adjudication_id(self) -> str:
        return self._adj.next()

    def new_result_id(self) -> str:
        return self._result.next()

    def new_recheck_id(self) -> str:
        return self._recheck.next()

    def new_publication_id(self) -> str:
        return self._pub.next()
