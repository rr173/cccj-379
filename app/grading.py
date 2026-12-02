"""评分、第三人裁决、批量发布、定向复评。

几条不可绕过的规则，全部落在代码里：

* 评分绑定“实际看到的版本”：请求必须写明 version，且服务端会原样回放该版本，
  评分里每个锚点都必须是该版本上的真实片段。
* 依据不可用（冻结）的评分，不能支撑任何发布。
* 每项发布必须有：两名不同评阅员在该项上仍有效的评分；或一份经第三人裁决的评分。
  同一评阅员两次评分只算一份。
* 已发布结果的改动不改历史成绩，只开定向复评；复评决定明确写出用了哪些版本。
* 评阅原文只在 staff 视角返回；公众接口不返回。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .errors import bad_request, conflict, forbidden, not_found
from .identity import locate, normalize
from .model import Principal
from .store import (Adjudication, Deduction, PublishResult, Publication, RecheckCase,
                    Repository, Review, ReviewItem, Submission, now)
from .submissions import get_page, get_submission
from .validity import evaluate_item, merge_reasons


# ---------------------------------------------------------------- 评分


def _need_reviewer(principal: Principal) -> None:
    if principal.role not in ("reviewer", "lead", "mock"):
        raise forbidden("需要评阅员身份")


def _resolve_span(version_text: str, spec: dict, field_name: str):
    if spec is None:
        return None
    quote = spec.get("quote", "")
    occ = int(spec.get("occurrence", 0))
    if not normalize(quote):
        raise bad_request("empty_quote", "%s 的 quote 不能为空" % field_name)
    span = locate(version_text, quote, occ)
    if span is None:
        raise bad_request("quote_not_found",
                          "%s 的文字在评阅版本中第 %d 次出现不存在" % (field_name, occ),
                          quote=quote, occurrence=occ)
    return span


def submit_review(repo: Repository, principal: Principal, sid: str, page_id: str,
                  version_no: int, items: list[dict], note: str = "") -> Review:
    _need_reviewer(principal)
    sub = get_submission(repo, sid)
    page = get_page(sub, page_id)
    version = page.version(int(version_no))
    if version is None:
        raise not_found("题页版本 v%d 不存在" % int(version_no))
    if int(version_no) != page.latest.no:
        raise conflict("stale_version",
                       "评阅必须针对当前最新版本；旧版本只能通过复评材料查看",
                       latest=page.latest.no)
    if not items:
        raise bad_request("empty_review", "评分必须包含至少一个题项")
    with repo.lock:
        review = Review(repo.new_review_id(), sid, page_id, version.no,
                        principal.id, (note or "").strip(), now())
        seen: set[str] = set()
        for raw in items:
            iid = raw.get("item")
            item_def = page.item(iid) if iid else None
            if item_def is None:
                raise bad_request("unknown_item", "题页上没有该题项", item=iid)
            if iid in seen:
                raise bad_request("duplicate_item", "同一份评分里题项重复", item=iid)
            seen.add(iid)
            review.items[iid] = _build_review_item(version.text, item_def, raw)
        sub.reviews[review.id] = review
        return review


def _build_review_item(version_text: str, item_def, raw: dict) -> ReviewItem:
    try:
        score = float(raw.get("score"))
    except (TypeError, ValueError):
        raise bad_request("bad_score", "分数必须是数字", item=item_def.id)
    if not (0 <= score <= item_def.max_score):
        raise bad_request("score_out_of_range",
                          "分数必须在 0..%g 之间" % item_def.max_score, item=item_def.id)
    deductions: list[Deduction] = []
    total = 0.0
    for d in raw.get("deductions") or []:
        try:
            points = float(d.get("points", 0))
        except (TypeError, ValueError):
            raise bad_request("bad_deduction", "扣分必须是数字", item=item_def.id)
        if points < 0:
            raise bad_request("bad_deduction", "扣分不能为负", item=item_def.id)
        reason = (d.get("reason") or "").strip()
        if not reason:
            raise bad_request("deduction_reason_required", "扣项必须写明理由",
                              item=item_def.id)
        span = _resolve_span(version_text, d.get("span"), "deduction.span")
        if span is None:
            raise bad_request("deduction_span_required",
                              "扣项必须给出有位置的依据片段", item=item_def.id)
        total += points
        deductions.append(Deduction(points, reason, span))
    # 扣项是“从满分扣到得分”，因此扣分合计不得超过满分减得分。
    allowed = item_def.max_score - score
    if total > allowed + 1e-9:
        raise bad_request("deduction_exceeds_score",
                          "扣分合计不能超过满分与得分之差",
                          item=item_def.id, deducted=total, allowed=allowed)
    basis = []
    for spec in raw.get("basis") or []:
        span = _resolve_span(version_text, spec, "basis")
        basis.append(span)
    anchor = locate(version_text, item_def.quote, item_def.occurrence)
    if anchor is None:
        raise bad_request("item_anchor_missing", "题项要求在版本中无法定位",
                          item=item_def.id)
    return ReviewItem(item_def.id, score, item_def.max_score, deductions, basis)


# ---------------------------------------------------------------- 有效性


def gather_item_reviews(sub: Submission, page, item_id: str) -> list[Review]:
    return [r for r in sub.reviews.values()
            if r.page_id == page.id and item_id in r.items]


def adjudications_for(sub: Submission, page_id: str, item_id: str) -> list[Adjudication]:
    return [a for a in sub.adjudications.values()
            if a.page_id == page_id and a.item_id == item_id]


def item_status_for_reviewer(repo: Repository, principal: Principal, sid: str,
                             page_id: str, item_id: str, target_version: Optional[int] = None):
    """给评阅员看：某题项每个评分在目标版本上是否仍然有效，以及冻结原因。"""
    sub = get_submission(repo, sid)
    page = get_page(sub, page_id)
    try:
        wanted = int(target_version) if target_version not in (None, "") else page.latest.no
    except (TypeError, ValueError):
        raise bad_request("bad_version", "target_version 必须是整数")
    target = page.version(wanted)
    if target is None:
        raise not_found("题页版本不存在")
    item_def = page.item(item_id)
    if item_def is None:
        raise not_found("题项不存在")
    rows = []
    for review in gather_item_reviews(sub, page, item_id):
        ev = evaluate_item(review.items[item_id], item_def, target,
                           sub.formulas, page.version(review.version), page.items)
        rows.append({"review": review.id, "reviewer": review.reviewer_id,
                     "version": review.version, "status": ev.status,
                     "reasons": [r.as_dict() for r in ev.reasons]})
    return {"page": page.id, "item": item_id, "target_version": target.no,
            "reviews": rows}


# ---------------------------------------------------------------- 裁决


def adjudicate(repo: Repository, principal: Principal, sid: str, page_id: str,
               item_id: str, version_no: int, score: float, note: str,
               based_on: list[str]) -> Adjudication:
    if principal.role not in ("lead", "course", "mock"):
        raise forbidden("第三人裁决需要首席评阅身份")
    sub = get_submission(repo, sid)
    page = get_page(sub, page_id)
    version = page.version(int(version_no))
    if version is None:
        raise not_found("题页版本不存在")
    item_def = page.item(item_id)
    if item_def is None:
        raise not_found("标项不存在")
    try:
        score = float(score)
    except (TypeError, ValueError):
        raise bad_request("bad_score", "分数必须是数字")
    if not (0 <= score <= item_def.max_score):
        raise bad_request("score_out_of_range", "分数超出题项满分")
    if not (note or "").strip():
        raise bad_request("note_required", "裁决必须写明理由")
    with repo.lock:
        refs = list(based_on)
        if not refs:
            raise bad_request("based_on_required", "裁决必须指明依据了哪几份评分")
        for rid in refs:
            review = sub.reviews.get(rid)
            if review is None or review.page_id != page_id or item_id not in review.items:
                raise bad_request("unknown_basis_review", "裁决依据的评分不存在或不含该题项",
                                  review=rid)
        adj = Adjudication(repo.new_adjudication_id(), sid, page_id, item_id,
                           version.no, principal.id, score, note.strip(), refs, now())
        sub.adjudications[adj.id] = adj
        return adj


# ---------------------------------------------------------------- 发布


@dataclass
class ItemDecision:
    item_id: str
    score: float
    max_score: float
    support: str
    reviews: list[Review]
    adjudication: Optional[Adjudication]
    detail: list[dict] = field(default_factory=list)


def _distinct_by_reviewer(reviews: list[Review]) -> list[Review]:
    """同一评阅员取最新一份；不同评阅员各保留一份。"""
    best: dict[str, Review] = {}
    for r in reviews:
        cur = best.get(r.reviewer_id)
        if cur is None or r.created_at >= cur.created_at:
            best[r.reviewer_id] = r
    return list(best.values())


def decide_item(repo: Repository, sub: Submission, page, item_def, target_version: int,
                explicit: Optional[dict] = None) -> ItemDecision:
    """纯计算：给定目标版本，决定该题项的发布支撑。不可行时抛冲突。

    支撑优先级：
      1. 显式指定的两份不同评阅员的有效评分；
      2. 显式指定、且绑定到目标版本的第三人裁决；
      3. 两名不同评阅员有效评分且同分 → 双评；
      4. 两人同分以外的冲突、或只有一份有效评分 → 查找绑定到目标版本的裁决，
         有则用裁决，无则拒绝发布（绝不私自取平均）。
    """
    explicit = explicit or {}
    target = page.version(target_version)
    if target is None:
        raise not_found("目标版本不存在")

    pool: list[Review] = []
    for review in gather_item_reviews(sub, page, item_def.id):
        ev = evaluate_item(review.items[item_def.id], item_def, target,
                           sub.formulas, page.version(review.version), page.items)
        if ev.valid:
            pool.append(review)
    if explicit.get("reviews"):
        wanted = set(explicit["reviews"])
        missing = wanted - {r.id for r in pool}
        if missing:
            raise conflict("review_not_valid",
                           "指定的评分在目标版本上不可用（已冻结或不存在）",
                           reviews=sorted(missing))
        picked = [r for r in pool if r.id in wanted]
        if len(picked) < 2:
            raise conflict("insufficient_reviews", "显式指定的评分不足两份")
        pair = _distinct_by_reviewer(picked)
        if len(pair) < 2:
            raise conflict("same_reviewer", "两份评分必须来自不同评阅员")
        chosen = sorted(pair[:2], key=lambda r: (r.created_at, r.id))
        score = round(sum(r.items[item_def.id].score for r in chosen) / 2, 4)
        return ItemDecision(item_def.id, score, item_def.max_score, "double", chosen, None)

    if explicit.get("adjudication"):
        adj = sub.adjudications.get(explicit["adjudication"])
        if adj is None:
            raise not_found("裁决不存在")
        return _decision_from_adjudication(adj, page, item_def, target)

    pair = _distinct_by_reviewer(pool)
    if len(pair) >= 2:
        pair.sort(key=lambda r: (r.created_at, r.id))
        chosen = pair[:2]
        if abs(chosen[0].items[item_def.id].score - chosen[1].items[item_def.id].score) < 1e-9:
            return ItemDecision(item_def.id, chosen[0].items[item_def.id].score,
                                item_def.max_score, "double", chosen, None)
        adj = _adjudication_for_version(sub, page, item_def, target)
        if adj is not None:
            return _decision_from_adjudication(adj, page, item_def, target)
        # 两人打分不一致：不允许私自取平均，必须有裁决。
        return ItemDecision(item_def.id, 0.0, item_def.max_score, "conflict",
                            chosen, None,
                            [{"reviewer": r.reviewer_id, "score": r.items[item_def.id].score}
                             for r in chosen])
    if len(pair) == 1:
        adj = _adjudication_for_version(sub, page, item_def, target)
        if adj is not None:
            return _decision_from_adjudication(adj, page, item_def, target)
        # 只有一份有效评分：必须经第三人裁决才能发布。
        return ItemDecision(item_def.id, pair[0].items[item_def.id].score,
                            item_def.max_score, "needs_adjudication", pair, None)
    return ItemDecision(item_def.id, 0.0, item_def.max_score, "unsupported", [], None)


def _adjudication_for_version(sub: Submission, page, item_def,
                              target) -> Optional[Adjudication]:
    for adj in adjudications_for(sub, page.id, item_def.id):
        if adj.version == target.no:
            return adj
    return None


def _decision_from_adjudication(adj: Adjudication, page, item_def,
                                target) -> ItemDecision:
    if adj.page_id != page.id or adj.item_id != item_def.id:
        raise bad_request("wrong_adjudication", "裁决不属于该题项")
    if adj.version != target.no:
        raise conflict("stale_adjudication",
                       "裁决绑定的版本与发布目标版本不一致",
                       adjudication_version=adj.version, target=target.no)
    reviews = [r for r in adj.based_on]
    return ItemDecision(item_def.id, adj.score, item_def.max_score,
                        "adjudicated_conflict" if len(reviews) >= 2
                        else "adjudicated_single", [], adj)


def publish(repo: Repository, principal: Principal, sid: str,
            items: Optional[list[dict]] = None, note: str = "") -> Publication:
    """批量发布。要么整批成功，要么不改动任何已发布成绩（先全部计算再落库）。"""
    if principal.role not in ("course", "mock"):
        raise forbidden("只有课程组可以发布结果")
    sub = get_submission(repo, sid)
    if not sub.pages:
        raise bad_request("no_pages", "没有可发布的题页")
    with repo.lock:
        requests = items or [{"page": p.id, "version": p.latest.no}
                             for p in sub.pages.values()]
        planned: list[tuple[object, ItemDecision, int, dict]] = []
        for spec in requests:
            page = get_page(sub, spec.get("page"))
            version_no = int(spec.get("version", page.latest.no))
            target = page.version(version_no)
            if target is None:
                raise not_found("题页版本 %s v%d 不存在" % (page.id, version_no))
            if version_no != page.latest.no:
                raise conflict("stale_publish",
                               "只能发布当前最新版本；对已发布旧版本请开复评",
                               page=page.id, latest=page.latest.no)
            explicit_items = spec.get("items") or {}
            only = spec.get("only")
            if only:
                unknown = set(only) - {i.id for i in page.items}
                if unknown:
                    raise bad_request("unknown_item", "发布范围里有不存在的题项",
                                      items=sorted(unknown))
            for item_def in page.items:
                if only and item_def.id not in only:
                    continue
                current = _current_result(sub, page.id, item_def.id)
                if current is not None and current.version != version_no:
                    # 已发布成绩对应的版本出现改动：只能走定向复评，不能靠批量发布覆盖。
                    raise conflict(
                        "requires_recheck",
                        "该题项已有其它版本的发布成绩；请开定向复评，不要直接重发",
                        page=page.id, item=item_def.id,
                        published_version=current.version, target=version_no)
                explicit = explicit_items.get(item_def.id, {})
                decision = decide_item(repo, sub, page, item_def, version_no, explicit)
                if decision.support in ("conflict", "needs_adjudication", "unsupported"):
                    raise conflict(
                        "unsupported_item",
                        _support_message(decision),
                        page=page.id, item=item_def.id, support=decision.support,
                        detail=decision.detail)
                planned.append((page, decision, version_no, explicit))

        pub = Publication(repo.new_publication_id(), sid, now(), principal.id,
                          {p.id: v for p, _, v, _ in planned}, [])
        for page, decision, version_no, _ in planned:
            previous = _current_result(sub, page.id, decision.item_id)
            result = PublishResult(
                repo.new_result_id(), sid, page.id, decision.item_id,
                version_no, decision.score, decision.max_score, decision.support,
                [r.id for r in decision.reviews],
                decision.adjudication.id if decision.adjudication else None,
                {page.id: version_no}, now(), principal.id)
            if previous is not None:
                previous.superseded_by = result.id
                result.supersedes = previous.id
            sub.results[result.id] = result
            pub.result_ids.append(result.id)
        sub.publications.append(pub)
        _exam_reconcile(repo)
        return pub


def _exam_reconcile(repo: Repository) -> None:
    """成绩/复评状态变更后，同步终止实操轮次中失去资格的申请/通知/考位，

    并办理资格证明的强制失效（冻结依据进入复评或被替代即失效，与分数是否变化
    无关，也不依赖核验台登记是否已确认）。

    惰性导入避免 app.exam / app.cert 与本模块之间的循环导入；调用方已持有
    repo.lock（RLock 可重入），对账在同一把锁内完成，与并发操作串行一致。
    """
    from . import exam
    exam.reconcile_all(repo)
    from . import cert
    cert.reconcile_basis(repo)


def _support_message(decision: ItemDecision) -> str:
    if decision.support == "conflict":
        return "两名评阅员分数不一致，且没有第三人裁决；不能发布"
    if decision.support == "needs_adjudication":
        return "只有一份有效评分，需要第三人裁决后才能发布"
    return "没有任何在目标版本上有效的评分；不能发布"


def evaluate_citations_basis(sub: Submission, page, item_def, target_version: int,
                             exclude: list[dict]) -> list[Review]:
    """复评用：找出在目标版本上仍然有效的、不同评阅员的评分。

    exclude 是复评工单里记录的冻结证据；已被工单指明为冻结的评分不再计入，
    即使现在算出来有效（例如随后又回退到原文字），也以工单当时的判定为准。
    """
    frozen_ids = {row.get("review") for row in exclude
                  if row.get("review") and row.get("status") in ("frozen", "missing")}
    target = page.version(target_version)
    valid: list[Review] = []
    seen: dict[str, Review] = {}
    for review in gather_item_reviews(sub, page, item_def.id):
        if review.id in frozen_ids:
            continue
        ev = evaluate_item(review.items[item_def.id], item_def, target,
                           sub.formulas, page.version(review.version), page.items)
        if not ev.valid:
            continue
        cur = seen.get(review.reviewer_id)
        if cur is None or review.created_at >= cur.created_at:
            seen[review.reviewer_id] = review
    valid = list(seen.values())
    return valid


def _current_result(sub: Submission, page_id: str, item_id: str) -> Optional[PublishResult]:
    for r in sub.results.values():
        if r.page_id == page_id and r.item_id == item_id and r.superseded_by is None:
            return r
    return None


# ---------------------------------------------------------------- 定向复评


def open_rechecks(repo: Repository, principal: Principal, sid: str,
                  page_id: str) -> list[RecheckCase]:
    """题页出现新版本后，为已发布、仍指向旧结果的题项开定向复评。

    历史成绩不动：只新增复评工单，并冻结当时所使用的依据片段。
    """
    sub = get_submission(repo, sid)
    page = get_page(sub, page_id)
    if page.latest.no == 1:
        raise bad_request("no_revision", "该题页还没有新版本")
    out: list[RecheckCase] = []
    with repo.lock:
        for item_def in page.items:
            result = _current_result(sub, page.id, item_def.id)
            if result is None or result.version == page.latest.no:
                continue
            existing = [c for c in sub.rechecks.values()
                        if c.result_id == result.id and c.status == "open"]
            if existing:
                out.append(existing[-1])
                continue
            old_version = page.version(result.version)
            evidence: list[dict] = []
            for rid in result.support_reviews:
                review = sub.reviews.get(rid)
                if review is None:
                    continue
                ev = evaluate_item(review.items[item_def.id], item_def,
                                   page.latest, sub.formulas, old_version, page.items)
                evidence.append({"review": rid, "reviewer": review.reviewer_id,
                                 "status": ev.status,
                                 "reasons": merge_reasons([ev])})
            if result.adjudication:
                adj = sub.adjudications.get(result.adjudication)
                if adj:
                    evidence.append({"adjudication": adj.id,
                                     "adjudicator": adj.adjudicator_id,
                                     "version": adj.version})
            case = RecheckCase(repo.new_recheck_id(), sid, page.id, item_def.id,
                               result.id, result.version, page.latest.no,
                               "已发布题页出现新版本", evidence, "open", now())
            sub.rechecks[case.id] = case
            out.append(case)
        _exam_reconcile(repo)
        return out


def resolve_recheck(repo: Repository, principal: Principal, sid: str, case_id: str,
                    score: float, note: str, materials: dict,
                    adjudication_id: Optional[str] = None) -> dict:
    """关闭复评：新结果用明确列出的当时版本材料支撑；旧结果保留为历史成绩。"""
    if principal.role not in ("course", "mock"):
        raise forbidden("只有课程组可以关闭复评")
    sub = get_submission(repo, sid)
    case = sub.rechecks.get(case_id)
    if case is None:
        raise not_found("复评工单不存在")
    if case.status != "open":
        raise conflict("recheck_closed", "复评工单已关闭")
    page = get_page(sub, case.page_id)
    item_def = page.item(case.item_id)
    if item_def is None:
        raise not_found("题项不存在")
    if not note or not note.strip():
        raise bad_request("note_required", "复评决定必须写明理由")
    if not materials:
        raise bad_request("materials_required", "复评决定必须明确使用的当时版本材料")
    for pid, ver in materials.items():
        if page.id != pid:
            raise bad_request("foreign_material", "材料只能引用该题页的版本", page=pid)
        if page.version(int(ver)) is None:
            raise not_found("材料版本不存在：%s v%d" % (pid, ver))
    try:
        score = float(score)
    except (TypeError, ValueError):
        raise bad_request("bad_score", "分数必须是数字")
    if not (0 <= score <= item_def.max_score):
        raise bad_request("score_out_of_range", "分数超出题项满分")
    with repo.lock:
        adj = None
        if adjudication_id:
            adj = sub.adjudications.get(adjudication_id)
            if adj is None:
                raise not_found("裁决不存在")
            if adj.item_id != case.item_id or adj.page_id != case.page_id:
                raise bad_request("wrong_adjudication", "裁决不属于该复评题项")
            if adj.version != int(materials[page.id]):
                raise conflict("stale_adjudication",
                               "裁决绑定的版本与复评材料版本不一致",
                               adjudication_version=adj.version,
                               material_version=int(materials[page.id]))
        # 复评决定也是一次发布：必须由“两名不同评阅员在该材料版本上仍有效的评分”
        # 或“绑定到该材料版本的裁决”支撑。
        support = "recheck_adjudicated" if adj is not None else "recheck_double"
        if adj is None:
            modified = evaluate_citations_basis(sub, page, item_def,
                                                int(materials[page.id]),
                                                case.frozen_evidence)
            if len(modified) < 2:
                raise conflict(
                    "recheck_unsupported",
                    "复评决定需要两名不同评阅员在该材料版本上的有效评分，"
                    "或一份绑定该版本的第三人裁决",
                    page=page.id, item=item_def.id,
                    valid_reviewers=sorted(r.reviewer_id for r in modified))
        result = PublishResult(
            repo.new_result_id(), sid, page.id, item_def.id,
            int(materials[page.id]), score, item_def.max_score, support,
            [r.id for r in (modified if adj is None else [])],
            adj.id if adj else None,
            {k: int(v) for k, v in materials.items()}, now(), principal.id,
            recheck_id=case.id, supersedes=case.result_id)
        previous = sub.results.get(case.result_id)
        if previous is not None:
            previous.superseded_by = result.id
        sub.results[result.id] = result
        case.status = "closed"
        case.decision = {"score": score, "note": note.strip(),
                         "materials": dict(materials),
                         "adjudication": adj.id if adj else None,
                         "result": result.id, "at": now(), "by": principal.id}
        _exam_reconcile(repo)
        return {"recheck": case, "result": result}


# ---------------------------------------------------------------- 只读视图


def reviewer_view(repo: Repository, principal: Principal, sid: str,
                  page_id: str, version_no: Optional[int] = None) -> dict:
    """评阅原文：仅 staff 可见。"""
    if not principal.is_staff:
        raise forbidden("评阅原文仅模拟账号／评阅员可见")
    sub = get_submission(repo, sid)
    page = get_page(sub, page_id)
    version = page.version(int(version_no or page.latest.no))
    if version is None:
        raise not_found("题页版本不存在")
    return {
        "submission": sub.id,
        "page": page.id,
        "title": page.title,
        "version": version.no,
        "text": version.text,
        "citations": version.citation_list(),
        "items": [{"id": i.id, "label": i.label, "max_score": i.max_score,
                   "quote": i.quote, "quote_occurrence": i.occurrence}
                  for i in page.items],
        "reviews": [
            {"id": r.id, "reviewer": r.reviewer_id, "version": r.version,
             "note": r.note, "created_at": r.created_at,
             "items": [ri.as_dict() for ri in r.items.values()]}
            for r in sub.reviews.values() if r.page_id == page.id
        ],
        "adjudications": [
            {"id": a.id, "item": a.item_id, "version": a.version,
             "score": a.score, "note": a.note, "based_on": a.based_on,
             "adjudicator": a.adjudicator_id}
            for a in sub.adjudications.values() if a.page_id == page.id
        ],
        "formulas": [
            {"id": f.id, "display": f.display,
             "revisions": [{"no": rv.no, "text": rv.text, "note": rv.note}
                           for rv in f.revisions]}
            for f in sub.formulas.values()
        ],
    }


def public_result(sub: Submission, sid: str, principal: Principal) -> dict:
    """公众/学员可见：发布成绩与复评状态，不含评阅原文、评阅员身份、依据文字。"""
    if principal.role == "student" and sub.student_id != principal.id:
        raise forbidden("无权访问他人的成绩")
    items = []
    for result in sub.results.values():
        page = sub.pages.get(result.page_id)
        item = page.item(result.item_id) if page else None
        open_cases = [c for c in sub.rechecks.values()
                      if c.result_id == result.id and c.status == "open"]
        superseded = result.superseded_by is not None
        items.append({
            "result": result.id,
            "page": result.page_id,
            "page_title": page.title if page else None,
            "item": result.item_id,
            "item_label": item.label if item else None,
            "score": result.score,
            "max": result.max_score,
            "published_version": result.version,
            "published_at": result.published_at,
            "status": ("recheck_open" if open_cases
                       else "superseded" if superseded else "current"),
            "recheck": {"open": bool(open_cases),
                        "case": open_cases[-1].id if open_cases else None,
                        "from_version": open_cases[-1].from_version if open_cases else None,
                        "to_version": open_cases[-1].to_version if open_cases else None},
            "history": superseded,
        })
    return {"submission": sub.id, "title": sub.title, "results": items}


def student_submission_view(sub: Submission) -> dict:
    return {
        "submission": sub.id,
        "title": sub.title,
        "formulas": [{"id": f.id, "display": f.display, "text": f.text,
                      "revision": f.revision} for f in sub.formulas.values()],
        "pages": [{"id": p.id, "title": p.title, "latest": p.latest.no,
                   "versions": [{"no": v.no, "reason": v.reason, "note": v.note,
                                 "created_at": v.created_at} for v in p.versions],
                   "items": [{"id": i.id, "label": i.label, "max_score": i.max_score}
                             for i in p.items]}
                  for p in sub.pages.values()],
    }
