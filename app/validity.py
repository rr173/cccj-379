"""版本差异与依据冻结。

判定逐项进行（同一份评分里不同题项可以一边冻结、一边有效）。一道题项与一个公式
“绑定”的途径只有两种，且都必须是该题项自己的材料：

* 依据片段／扣项片段／题项要求，与某次公式引用的位置相交；
* 依据片段／扣项片段的文字本身出现在某公式的正文里（评阅员抄了公式的行文）。

绑定的公式，其**该题项范围内的**引用槽位若被改指、删除，或其修订版变化，该项冻结。
题项范围 = 从本题要求锚点到下一题要求锚点之间的正文。这样，同一公式在别的题里
被改指不会误伤本题；而本题的引用被换成一个“长得一样”的公式时，必然冻结。

不发生相交的改动不影响评分：插入只有严格落在依据片段内部才算碰到
（贴在片段两端的插入不算改到这段文字）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Optional

from .identity import Span, intersects, locate, normalize
from .store import Citation, Formula, ItemDef, PageVersion, ReviewItem


@dataclass(frozen=True)
class Change:
    tag: str
    reviewed: tuple[int, int]
    target: tuple[int, int]


@dataclass
class Reason:
    kind: str
    detail: str
    reviewed_range: Optional[tuple[int, int]] = None
    target_range: Optional[tuple[int, int]] = None
    evidence: Optional[dict] = None

    def as_dict(self) -> dict:
        return {"kind": self.kind, "detail": self.detail,
                "reviewed": list(self.reviewed_range) if self.reviewed_range else None,
                "target": list(self.target_range) if self.target_range else None,
                "evidence": self.evidence}


@dataclass
class ItemEvaluation:
    status: str                 # valid / frozen / missing
    reasons: list[Reason] = field(default_factory=list)
    item_anchor: Optional[Span] = None

    @property
    def valid(self) -> bool:
        return self.status == "valid"

    def as_dict(self) -> dict:
        return {"status": self.status,
                "reasons": [r.as_dict() for r in self.reasons],
                "anchor": self.item_anchor.as_dict() if self.item_anchor else None}


def diff_changes(reviewed: str, target: str) -> tuple[list[tuple], list[Change]]:
    ops = SequenceMatcher(None, reviewed, target, autojunk=False).get_opcodes()
    changes = [
        Change(tag, (i1, i2), (j1, j2))
        for tag, i1, i2, j1, j2 in ops
        if tag != "equal"
    ]
    return ops, changes


def map_range(ops: list[tuple], reviewed_range: tuple[int, int]) -> Optional[tuple[int, int]]:
    """仅在结果整体落在某个 equal 块内时给出目标坐标，否则视为被改动覆盖。"""
    s, e = reviewed_range
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal" and i1 <= s and e <= i2:
            return (j1 + (s - i1), j1 + (e - i1))
    return None


def _affects(change: Change, span: tuple[int, int]) -> bool:
    s, e = span
    cs, ce = change.reviewed
    if cs == ce:                     # 纯插入：只有插到片段内部才算碰到
        return s < cs < e
    return max(s, cs) < min(e, ce)


def item_region(version: PageVersion, items: list[ItemDef],
                item_def: ItemDef) -> Optional[tuple[int, int]]:
    """题项在正文中的材料范围。

    优先用题项显式声明的 region（题项正文，可跨段）；否则从本题锚点起，
    到同一段落内下一题锚点或段末为止。
    """
    if item_def.region_quote:
        span = locate(version.text, item_def.region_quote, item_def.region_occurrence)
        if span is not None:
            return span.range
    anchor = locate(version.text, item_def.quote, item_def.occurrence)
    if anchor is None:
        return None
    paragraph_end = version.text.find("\n", anchor.start)
    if paragraph_end == -1:
        paragraph_end = len(version.text)
    for other in items:
        if other.id == item_def.id:
            continue
        span = locate(version.text, other.quote, other.occurrence)
        if span is not None and anchor.start < span.start < paragraph_end:
            paragraph_end = span.start
    return (anchor.start, paragraph_end)


def _evidence_texts(evidence: list[Span]) -> list[str]:
    return [t for t in (normalize(ev.text) for ev in evidence) if len(t) >= 2]


def _formula_set(evidence: list[Span], formulas: dict[str, Formula]) -> set[str]:
    """依据所依赖的公式：引用与依据相交，或依据文字出现在公式正文中。"""
    ids: set[str] = set()
    texts = _evidence_texts(evidence)
    for fid, formula in formulas.items():
        for rev in formula.revisions:
            body = normalize(rev.text)
            if any(t in body for t in texts):
                ids.add(fid)
                break
    return ids


def _material_citations(version: PageVersion,
                        region: tuple[int, int], formula_set: set[str]) -> list[Citation]:
    """本题真正当作材料使用的引用槽位。

    依据里出现的公式（正文被抄进依据，或依据与某次引用相交），只要它的引用
    落在本题正文范围内，就属于本题材料；这些引用被改指、删除或换修订版时本题冻结。
    """
    return [
        c for c in version.citations
        if intersects(c.range, region) and c.fid in formula_set
    ]


def _citation_at(version: PageVersion, span: tuple[int, int]) -> Optional[Citation]:
    for c in version.citations:
        if (c.start, c.end) == span:
            return c
    return None


def evaluate_item(review_item: ReviewItem, item_def: ItemDef,
                  target: PageVersion, formulas: dict[str, Formula],
                  reviewed_version: PageVersion,
                  all_items: Optional[list[ItemDef]] = None) -> ItemEvaluation:
    reasons: list[Reason] = []

    old_anchor = locate(reviewed_version.text, item_def.quote, item_def.occurrence)
    new_anchor = locate(target.text, item_def.quote, item_def.occurrence)
    if old_anchor is None or new_anchor is None:
        return ItemEvaluation("missing", [Reason(
            "item_missing", "题项要求在评阅版或目标版中无法定位")], new_anchor)

    ops, changes = diff_changes(reviewed_version.text, target.text)
    evidence = review_item.evidence() + [old_anchor]

    for ch in changes:
        hit = next((ev for ev in evidence if _affects(ch, ev.range)), None)
        if hit is not None:
            reasons.append(Reason(
                "text_change", "改动与评分依据或题项要求相交",
                ch.reviewed, ch.target, hit.as_dict()))

    items = all_items or [item_def]
    region = item_region(reviewed_version, items, item_def) or (
        old_anchor.start, len(reviewed_version.text))
    formula_set = _formula_set(evidence, formulas)
    material = _material_citations(reviewed_version, region, formula_set)

    for c in material:
        mapped = map_range(ops, c.range)
        if mapped is None:
            reasons.append(Reason(
                "citation_touched", "依据所引用的公式文字落在改动区内",
                c.range, None, {"formula": c.fid, "text": c.text}))
            continue
        counterpart = _citation_at(target, mapped)
        if counterpart is None:
            reasons.append(Reason(
                "citation_removed", "依据所引用的公式引用在目标版中消失",
                c.range, mapped, {"formula": c.fid, "text": c.text}))
        elif counterpart.fid != c.fid:
            reasons.append(Reason(
                "citation_retarget", "同一位置的引用改指了另一个公式身份",
                c.range, mapped,
                {"formula_from": c.fid, "formula_to": counterpart.fid,
                 "text": c.text, "target_text": counterpart.text}))
        elif counterpart.frev != c.frev:
            reasons.append(Reason(
                "formula_revision", "所引用公式的修订版发生变化",
                c.range, mapped,
                {"formula": c.fid, "revision_from": c.frev,
                 "revision_to": counterpart.frev}))

    status = "frozen" if reasons else "valid"
    return ItemEvaluation(status, reasons, new_anchor)


def merge_reasons(evaluations: list[ItemEvaluation]) -> list[dict]:
    out = []
    for ev in evaluations:
        for r in ev.reasons:
            out.append(r.as_dict())
    return out
