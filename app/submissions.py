"""题页提交与版本管理。"""

from __future__ import annotations

from typing import Optional

from .errors import bad_request, conflict, forbidden, not_found
from .identity import normalize, occurrences
from .model import Principal
from .store import (Citation, Formula, FormulaRevision, ItemDef, Page,
                    PageVersion, Repository, Submission, now)


def _need_student(principal: Principal) -> None:
    if principal.role != "student":
        raise forbidden("只有学员可以提交题页")


def get_submission(repo: Repository, sid: str) -> Submission:
    sub = repo.submissions.get(sid)
    if sub is None:
        raise not_found("提交 %s 不存在" % sid)
    return sub


def get_page(sub: Submission, page_id: str) -> Page:
    page = sub.pages.get(page_id)
    if page is None:
        raise not_found("题页 %s 不存在" % page_id)
    return page


def owned_submission(repo: Repository, principal: Principal, sid: str) -> Submission:
    """学员只能看自己的；staff 可看全部。"""
    sub = get_submission(repo, sid)
    if principal.role == "student":
        if sub.student_id != principal.id:
            raise forbidden("无权访问他人的提交")
    elif not principal.is_staff:
        raise forbidden()
    return sub



def find_formula(sub: Submission, fid: str) -> Formula:
    formula = sub.formulas.get(fid)
    if formula is None:
        raise not_found("公式 %s 不存在" % fid)
    return formula


def _fresh_formula(sub: Submission) -> str:
    n = len(sub.formulas) + 1
    while True:
        fid = "fx_%s_%d" % (sub.id.lower().replace("-", ""), n)
        if fid not in sub.formulas:
            return fid
        n += 1


def create_submission(repo: Repository, principal: Principal, title: str) -> Submission:
    _need_student(principal)
    title = (title or "").strip()
    if not title:
        raise bad_request("empty_title", "提交标题不能为空")
    with repo.lock:
        sub = Submission(repo.new_submission_id(), principal.id, title, now())
        repo.submissions[sub.id] = sub
        return sub


def register_formula(repo: Repository, principal: Principal, sid: str,
                     text: str, display: str = "") -> Formula:
    _need_student(principal)
    sub = get_submission(repo, sid)
    if sub.student_id != principal.id:
        raise forbidden("无权修改他人的提交")
    if not normalize(text):
        raise bad_request("empty_formula", "公式正文不能为空")
    with repo.lock:
        for f in sub.formulas.values():
            if normalize(f.text) == normalize(text):
                raise conflict("formula_exists",
                               "同一规范化文字的公式已存在；请用 display 别名，"
                               "或对既有公式发修订以保留身份", id=f.id)
        fid = _fresh_formula(sub)
        formula = Formula(fid, sub.id, (display or "").strip(),
                          [FormulaRevision(1, text, "初始登记", now(), principal.id)])
        sub.formulas[fid] = formula
        return formula


def revise_formula(repo: Repository, principal: Principal, sid: str, fid: str,
                   text: str, note: str = "") -> Formula:
    """公式正文修订。id 不变，因此引用它的评分必然被冻结（版本号变化）。"""
    sub = get_submission(repo, sid)
    if sub.student_id != principal.id:
        raise forbidden("无权修改他人的提交")
    formula = find_formula(sub, fid)
    if not normalize(text):
        raise bad_request("empty_formula", "公式正文不能为空")
    if normalize(text) == normalize(formula.text):
        raise bad_request("no_change", "公式正文没有实际变化")
    with repo.lock:
        formula.revisions.append(FormulaRevision(
            len(formula.revisions) + 1, text, (note or "").strip(), now(), principal.id))
        return formula


def _resolve_citations(sub: Submission, text: str, raw: list[dict]) -> list[Citation]:
    ordinal_out: dict[str, int] = {}
    citations: list[Citation] = []
    for spec in raw:
        fid = spec.get("formula")
        quote = spec.get("quote", "")
        occ = int(spec.get("occurrence", 0))
        if fid is None:
            raise bad_request("citation_missing_formula", "引用缺少 formula")
        formula = find_formula(sub, fid)
        hits = occurrences(text, quote)
        if not (0 <= occ < len(hits)):
            raise bad_request("citation_quote_not_found",
                              "引用文字在题页中第 %d 次出现不存在" % occ,
                              quote=quote, formula=fid)
        span = hits[occ]
        ordinal = ordinal_out.get(fid, 0)
        ordinal_out[fid] = ordinal + 1
        citations.append(Citation(fid, ordinal, span.start, span.end, span.text,
                                  len(formula.revisions)))
    citations.sort(key=lambda c: (c.start, c.end))
    for index, citation in enumerate(citations):
        citation.index = index
    for a, b in zip(citations, citations[1:]):
        if a.end > b.start:
            raise bad_request("citation_overlap", "同一个公式引用区间不能与另一引用重叠",
                              first=a.as_dict(), second=b.as_dict())
    return citations


def _parse_items(page_id: str, raw: list[dict]) -> list[ItemDef]:
    items: list[ItemDef] = []
    seen: set[str] = set()
    for i, spec in enumerate(raw or []):
        iid = (spec.get("id") or "item%d" % (i + 1)).strip()
        if iid in seen:
            raise bad_request("duplicate_item", "题项 id 重复", id=iid)
        seen.add(iid)
        quote = spec.get("quote", "")
        if not normalize(quote):
            raise bad_request("item_quote_empty", "题项要求文字不能为空", id=iid)
        try:
            max_score = float(spec.get("max_score", 10))
        except (TypeError, ValueError):
            raise bad_request("bad_max_score", "题项满分必须是数字", id=iid)
        if max_score <= 0:
            raise bad_request("bad_max_score", "题项满分必须为正数", id=iid)
        items.append(ItemDef(iid, page_id, (spec.get("label") or iid).strip(),
                             max_score, quote, int(spec.get("quote_occurrence", 0)),
                             (spec.get("region") or "").strip(),
                             int(spec.get("region_occurrence", 0))))
    return items


def create_page(repo: Repository, principal: Principal, sid: str, title: str,
                text: str, citations: list[dict], items: list[dict]) -> Page:
    _need_student(principal)
    sub = get_submission(repo, sid)
    if sub.student_id != principal.id:
        raise forbidden("无权修改他人的提交")
    if not (title or "").strip():
        raise bad_request("empty_title", "题页标题不能为空")
    if not text.strip():
        raise bad_request("empty_text", "题页正文不能为空")
    with repo.lock:
        pid = repo.new_page_id()
        resolved = _resolve_citations(sub, text, citations or [])
        parsed = _parse_items(pid, items or [])
        for item in parsed:
            if not occurrences(text, item.quote):
                raise bad_request("item_quote_not_found",
                                  "题项要求在题页中找不到", item=item.id,
                                  quote=item.quote)
            if item.region_quote and not occurrences(text, item.region_quote):
                raise bad_request("item_region_not_found",
                                  "题项正文范围在题页中找不到", item=item.id,
                                  region=item.region_quote)
        page = Page(pid, sid, title.strip(), [], parsed)
        page.versions.append(PageVersion(pid, 1, text, resolved, "submit",
                                         "", now(), principal.id, None))
        sub.pages[pid] = page
        return page


def revise_page(repo: Repository, principal: Principal, sid: str, pid: str,
                text: str, citations: list[dict], note: str,
                items: Optional[list[dict]] = None, reason: str = "revision") -> PageVersion:
    """学员更正引用公式的排印／引用错误或其它文字。必然生成新版本，旧版本冻结留存。"""
    _need_student(principal)
    sub = get_submission(repo, sid)
    if sub.student_id != principal.id:
        raise forbidden("无权修改他人的提交")
    page = get_page(sub, pid)
    if not (note or "").strip():
        raise bad_request("note_required", "更正必须附说明")
    if reason not in ("revision", "citation_fix"):
        raise bad_request("bad_reason", "reason 只能是 revision 或 citation_fix")
    if not text.strip():
        raise bad_request("empty_text", "题页正文不能为空")
    with repo.lock:
        resolved = _resolve_citations(sub, text, citations or [])
        if items is None:
            items_raw = [{"id": it.id, "label": it.label, "max_score": it.max_score,
                          "quote": it.quote, "quote_occurrence": it.occurrence,
                          "region": it.region_quote,
                          "region_occurrence": it.region_occurrence}
                         for it in page.items]
        else:
            items_raw = items
        parsed = _parse_items(pid, items_raw)
        for item in parsed:
            if not occurrences(text, item.quote):
                raise bad_request("item_quote_not_found",
                                  "题项要求在题页中找不到", item=item.id,
                                  quote=item.quote)
            # 修订时题项正文可能正好因为引用被替换而变化，此时静默回退到锚点段落即可。
        version = PageVersion(pid, len(page.versions) + 1, text, resolved, reason,
                              note.strip(), now(), principal.id, page.latest.no)
        page.versions.append(version)
        page.items = parsed
        return version
