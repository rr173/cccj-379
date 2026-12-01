"""实操排考轮次的单元与集成测试（仅标准库 unittest）。

运行：python3 -m unittest tests.test_exam -v
或：  python3 -m unittest discover -s tests -v

覆盖：建轮校验、资格口径、报名唯一性、层级补位算法（含与暴力枚举对拍）、
通知 TTL/开考失效与幂等确认、取消释放、成绩/复评变更对账、重启持久化、
HTTP 端到端与并发一致性。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import exam, grading, submissions  # noqa: E402
from app.api import serve  # noqa: E402
from app.demo import F1_TEXT, PAGE_V1, build_demo  # noqa: E402
from app.errors import ApiError  # noqa: E402
from app.exam import Application, Session, _lex_min_cost_max_flow  # noqa: E402
from app.exam_demo import seed_published_student  # noqa: E402
from app.model import Principal  # noqa: E402
from app.persistence import load_repo  # noqa: E402

BASE = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
COURSE = Principal("course", "course")


class Clock:
    def __init__(self, t: datetime = BASE):
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def make_session(pos_start_min, dur_min=45, desk="D1", examiner="E1",
                 base=BASE, sid=None, rid="RND-1"):
    return Session(sid or ("SES-%d-%d" % (pos_start_min, dur_min)), rid,
                   iso(base + timedelta(minutes=pos_start_min)),
                   iso(base + timedelta(minutes=pos_start_min + dur_min)),
                   desk, examiner)


def session_payload(start_min, dur=45, desk="D1", examiner="E1", label=""):
    return {"start_at": iso(BASE + timedelta(minutes=start_min)),
            "end_at": iso(BASE + timedelta(minutes=start_min + dur)),
            "desk": desk, "examiner": examiner, "label": label}


class Scenario:
    """带注入时钟、已发布成绩学员与一个轮次的测试夹具。"""

    def __init__(self, ttl_seconds=1800, base=BASE, state_path=None):
        self.repo = build_demo()
        self.clock = Clock(base)
        self.repo.clock = self.clock
        if state_path:
            self.repo.state_path = state_path
        self.ttl = ttl_seconds
        self.students: dict[str, tuple] = {}
        self.round = None

    def add_student(self, sid, q1=8.0, q2=8.0, name=None):
        sub, page = seed_published_student(
            self.repo, sid, q1, q2, name or sid)
        self.students[sid] = (sub, page)
        return sub, page

    def student_principal(self, sid):
        return Principal(sid, "student",
                         self.repo.accounts[sid].display_name)

    def roster_add(self, sid, lines=None):
        """把已种成绩的学员补进本轮名单（默认分数线 8/8）。"""
        sub, page = self.students[sid]
        lines = lines or {"q1": 8, "q2": 8}
        reqs = [exam.Requirement(sub.id, page.id, item, float(line))
                for item, line in lines.items()]
        self.round.roster[sid] = exam.RosterEntry(
            sid, reqs, self.repo.accounts[sid].display_name)

    def make_round(self, roster_spec, sessions, ttl=None, title="测试轮"):
        roster = []
        for spec in roster_spec:
            sid = spec["sid"]
            sub, page = self.students[sid]
            lines = spec.get("lines", {"q1": 8, "q2": 8})
            reqs = [{"submission": sub.id, "page": page.id, "item": item,
                     "min_score": line} for item, line in lines.items()]
            roster.append({"student_id": sid,
                           "display_name": spec.get("name", sid),
                           "requirements": reqs})
        payload = {"title": title,
                   "notice_ttl_seconds": ttl or self.ttl,
                   "roster": roster, "sessions": sessions}
        self.round = exam.create_round(self.repo, COURSE, payload)
        return self.round

    def apply(self, sid, prefs, principal=None):
        return exam.submit_application(
            self.repo, principal or self.student_principal(sid),
            self.round.id, prefs)

    def fill(self, principal=None):
        return exam.run_fill(self.repo, principal or COURSE, self.round.id)

    def confirm(self, sid, notice_id):
        return exam.confirm_notice(self.repo, self.student_principal(sid),
                                   notice_id)

    def cancel(self, sid, app_id):
        return exam.cancel_application(self.repo, self.student_principal(sid),
                                       app_id)

    def notice_for(self, sid):
        app = [a for a in self.repo.exam.applications.values()
               if a.round_id == self.round.id and a.student_id == sid][-1]
        return self.repo.exam.notices[app.current_notice_id]

    def save(self):
        self.repo.persist()


def grade_scenario(n_students=5, scores=None, sessions=None, **kw):
    """常用：n 个达标学员 + 给定场次，返回 Scenario。"""
    sc = Scenario(**kw)
    sids = ["stu-%d" % i for i in range(n_students)]
    for i, sid in enumerate(sids):
        q1, q2 = (scores or {}).get(sid, (8.0, 8.0))
        sc.add_student(sid, q1, q2, "学员%s" % sid[-1])
    if sessions is None:
        sessions = [session_payload(0 + 60 * i, desk="D%d" % (i % 3 + 1),
                                   examiner="E%d" % (i % 2 + 1))
                    for i in range(max(2, n_students))]
    roster = [{"sid": sid} for sid in sids]
    sc.make_round(roster, sessions)
    return sc, sids


# ================================================================ 分配算法对拍


class AllocatorTest(unittest.TestCase):
    def _brute_opt(self, n_left, n_right, edges):
        adj = {i: [] for i in range(n_left)}
        for ai, si, rank in edges:
            adj[ai].append((si, rank))
        best = None
        best_assign = None

        def key_of(assign):
            selected = set(assign)
            ranks = {}
            for ai, si in assign.items():
                ranks[ai] = dict((s, r) for s, r in adj[ai])[si]
            return (-len(assign),
                    tuple(-1 if i in selected else 0 for i in range(n_left)),
                    tuple(ranks.get(i, 0) for i in range(n_left)))

        def dfs(i, used_sessions, assign):
            nonlocal best, best_assign
            if i == n_left:
                k = key_of(assign)
                if best is None or k < best:
                    best, best_assign = k, dict(assign)
                return
            dfs(i + 1, used_sessions, assign)  # 不选该候选人
            for si, rank in adj[i]:
                if si in used_sessions:
                    continue
                used_sessions.add(si)
                assign[i] = si
                dfs(i + 1, used_sessions, assign)
                del assign[i]
                used_sessions.remove(si)

        dfs(0, set(), {})
        return best_assign

    def test_matches_brute_force_on_random_graphs(self):
        import random
        rng = random.Random(20261201)
        for trial in range(300):
            nl = rng.randint(1, 4)
            nr = rng.randint(1, 4)
            edges = []
            for ai in range(nl):
                n_pref = rng.randint(0, nr)
                chosen = rng.sample(range(nr), n_pref)
                for rank, si in enumerate(chosen):
                    edges.append((ai, si, rank))
            got = _lex_min_cost_max_flow(nl, nr, edges)
            want = self._brute_opt(nl, nr, edges)
            self.assertEqual(got, want, "trial %d edges=%s" % (trial, edges))

    def test_max_cardinality_beats_greedy_order(self):
        # A 优先但只在 S1/S2；B 只认 S1；C 只认 S2。
        apps = [Application("A", "R", "A", 1, ["S1", "S2"], created_at="", updated_at=""),
                Application("B", "R", "B", 2, ["S1"], created_at="", updated_at=""),
                Application("C", "R", "C", 3, ["S2"], created_at="", updated_at="")]
        sessions = [make_session(0, sid="S1"), make_session(45, sid="S2")]
        plan = exam.plan_allocation(apps, sessions)
        # 最大人数 2；按受理顺序保 A、B（而非 A、C）：A 让到 S2，B 占 S1。
        self.assertEqual(plan, {"A": "S2", "B": "S1"})

    def test_preference_lex_tiebreak(self):
        apps = [Application("A", "R", "A", 1, ["S1", "S2"], created_at="", updated_at=""),
                Application("B", "R", "B", 2, ["S1", "S2"], created_at="", updated_at="")]
        sessions = [make_session(0, sid="S1"), make_session(45, sid="S2")]
        plan = exam.plan_allocation(apps, sessions)
        self.assertEqual(plan, {"A": "S1", "B": "S2"})

    def test_empty_inputs(self):
        self.assertEqual(exam.plan_allocation([], []), {})
        app = Application("A", "R", "A", 1, ["S1"], created_at="", updated_at="")
        self.assertEqual(exam.plan_allocation([app], []), {})

    def test_only_not_started_sessions_are_candidates(self):
        sc, sids = grade_scenario(2, sessions=[
            session_payload(-120, desk="D1", examiner="E1"),  # 相对 BASE 已开始
            session_payload(60, desk="D2", examiner="E2")])
        past_id, future_id = [s.id for s in sc.round.sessions.values()]
        sc.apply(sids[0], [past_id, future_id])
        sc.apply(sids[1], [past_id])  # 只认已开始的那场
        batch, summary = sc.fill()
        used = {a.session_id for a in batch.allocations}
        self.assertEqual(used, {future_id})
        waiting_students = {sc.repo.exam.applications[aid].student_id
                            for aid in batch.remaining_waiting}
        self.assertIn(sids[1], waiting_students)


# ================================================================ 建轮校验


class RoundSetupTest(unittest.TestCase):
    def test_overlapping_same_desk_rejected(self):
        sc = Scenario()
        sc.add_student("stu-a")
        sessions = [session_payload(0, 60, desk="D1", examiner="E1"),
                    session_payload(30, 60, desk="D1", examiner="E2")]  # 重叠
        with self.assertRaises(ApiError) as ctx:
            sc.make_round([{"sid": "stu-a"}], sessions)
        self.assertEqual(ctx.exception.code, "resource_overlap")
        self.assertEqual(ctx.exception.details["resource_kind"], "desk")

    def test_overlapping_same_examiner_rejected(self):
        sc = Scenario()
        sc.add_student("stu-a")
        sessions = [session_payload(0, 60, desk="D1", examiner="E1"),
                    session_payload(10, 60, desk="D2", examiner="E1")]
        with self.assertRaises(ApiError) as ctx:
            sc.make_round([{"sid": "stu-a"}], sessions)
        self.assertEqual(ctx.exception.code, "resource_overlap")
        self.assertEqual(ctx.exception.details["resource_kind"], "examiner")

    def test_back_to_back_allowed_for_desk_and_examiner(self):
        sc = Scenario()
        sc.add_student("stu-a")
        sessions = [
            session_payload(0, 45, desk="D1", examiner="E1"),
            session_payload(45, 45, desk="D1", examiner="E1"),  # 首尾相接，资源都相同
        ]
        rnd = sc.make_round([{"sid": "stu-a"}], sessions)
        self.assertEqual(len(rnd.sessions), 2)

    def test_parallel_sessions_different_resources_allowed(self):
        sc = Scenario()
        sc.add_student("stu-a")
        sessions = [session_payload(0, 45, desk="D1", examiner="E1"),
                    session_payload(0, 45, desk="D2", examiner="E2")]
        rnd = sc.make_round([{"sid": "stu-a"}], sessions)
        self.assertEqual(len(rnd.sessions), 2)

    def test_bad_time_and_missing_fields(self):
        sc = Scenario()
        sc.add_student("stu-a")
        with self.assertRaises(ApiError) as ctx:
            sc.make_round([{"sid": "stu-a"}], [
                {"start_at": iso(BASE + timedelta(minutes=60)),
                 "end_at": iso(BASE + timedelta(minutes=0)),
                 "desk": "D1", "examiner": "E1"}])
        self.assertEqual(ctx.exception.code, "bad_session_time")
        with self.assertRaises(ApiError) as ctx:
            sc.make_round([{"sid": "stu-a"}], [
                {"start_at": "not-a-time", "end_at": iso(BASE),
                 "desk": "D1", "examiner": "E1"}])
        self.assertEqual(ctx.exception.code, "bad_session_time")
        with self.assertRaises(ApiError) as ctx:
            sc.make_round([{"sid": "stu-a"}], [
                session_payload(0, desk="", examiner="E1")])
        self.assertEqual(ctx.exception.code, "desk_required")
        with self.assertRaises(ApiError) as ctx:
            sc.make_round([{"sid": "stu-a"}], [
                session_payload(0, desk="D1", examiner="")])
        self.assertEqual(ctx.exception.code, "examiner_required")

    def test_roster_and_sessions_required(self):
        repo = build_demo()
        with self.assertRaises(ApiError) as ctx:
            exam.create_round(repo, COURSE, {"roster": [], "sessions": []})
        self.assertEqual(ctx.exception.code, "roster_required")
        with self.assertRaises(ApiError) as ctx:
            exam.create_round(repo, COURSE,
                              {"roster": [{"student_id": "x",
                                           "requirements": []}],
                               "sessions": [session_payload(0)]})
        self.assertEqual(ctx.exception.code, "requirements_required")

    def test_unknown_student_account_auto_provisioned(self):
        sc = Scenario()
        sub, page = seed_published_student(sc.repo, "stu-new", 8, 8)
        # 直接用一个未在账号表中的 id 建轮（课程组登记学员）
        payload = {"notice_ttl_seconds": 60,
                   "roster": [{"student_id": "stu-fresh",
                               "display_name": "新同学",
                               "requirements": [
                                   {"submission": sub.id, "page": page.id,
                                    "item": "q1", "min_score": 8}]}],
                   "sessions": [session_payload(60)]}
        rnd = exam.create_round(sc.repo, COURSE, payload)
        acc = sc.repo.accounts["stu-fresh"]
        self.assertEqual(acc.role, "student")
        self.assertEqual(acc.token, "tok-stu-fresh")
        self.assertIn("stu-fresh", rnd.roster)

    def test_student_role_required(self):
        sc = Scenario()
        sc.add_student("stu-a")
        # build_demo 的 course 账号是 course 角色，不能登记为学员
        with self.assertRaises(ApiError) as ctx:
            exam.create_round(sc.repo, COURSE, {
                "roster": [{"student_id": "course", "requirements": [
                    {"submission": "SUB-X", "page": "PG-X", "item": "q1",
                     "min_score": 8}]}],
                "sessions": [session_payload(0)]})
        self.assertEqual(ctx.exception.code, "bad_student_account")

    def test_only_course_can_create(self):
        sc, sids = grade_scenario(1)
        with self.assertRaises(ApiError) as ctx:
            exam.create_round(sc.repo, sc.student_principal(sids[0]),
                              {"roster": [], "sessions": []})
        self.assertEqual(ctx.exception.status, 403)


# ================================================================ 资格口径


class EligibilityTest(unittest.TestCase):
    def test_missing_published_grade_blocks_apply(self):
        sc = Scenario()
        sc.repo.add_account("stu-nograde", "student", "无成绩")
        # 只建提交不发布
        stu = Principal("stu-nograde", "student")
        sub = submissions.create_submission(sc.repo, stu, "x")
        rnd = exam.create_round(sc.repo, COURSE, {
            "roster": [{"student_id": "stu-nograde", "requirements": [
                {"submission": sub.id, "page": "PG-X", "item": "q1",
                 "min_score": 6}]}],
            "sessions": [session_payload(60)]})
        sc.round = rnd
        with self.assertRaises(ApiError) as ctx:
            sc.apply("stu-nograde", [list(rnd.sessions)[0]])
        self.assertEqual(ctx.exception.code, "not_eligible")
        statuses = [r["status"] for r in ctx.exception.details["eligibility"]["requirements"]]
        self.assertIn("page_missing", statuses)

    def test_below_line_blocks_and_equal_passes(self):
        sc = Scenario(ttl_seconds=600)
        sc.add_student("stu-low", q1=7.0, q2=5.0)
        sc.add_student("stu-edge", q1=8.0, q2=8.0)
        sessions = [session_payload(60), session_payload(120, desk="D2")]
        sc.make_round([
            {"sid": "stu-low", "lines": {"q1": 8, "q2": 6}},
            {"sid": "stu-edge", "lines": {"q1": 8, "q2": 8}},
        ], sessions)
        with self.assertRaises(ApiError) as ctx:
            sc.apply("stu-low", [list(sc.round.sessions)[0]])
        self.assertEqual(ctx.exception.code, "not_eligible")
        rows = {r["item"]: r for r in ctx.exception.details["eligibility"]["requirements"]}
        self.assertEqual(rows["q2"]["status"], "below_line")
        app = sc.apply("stu-edge", list(sc.round.sessions))
        self.assertEqual(app.status, exam.APP_WAITING)

    def test_open_recheck_blocks_even_if_old_score_passes(self):
        sc = Scenario()
        sub, page = sc.add_student("stu-rc", q1=9.0, q2=9.0)
        sc.make_round([{"sid": "stu-rc", "lines": {"q1": 8, "q2": 8}}],
                      [session_payload(60)])
        # 学员发更正 → 课程组开定向复评（工单 open）
        text = PAGE_V1.replace("本题涉及公式", "本题给出公式")
        f1 = next(iter(sub.formulas.values()))
        submissions.revise_page(
            sc.repo, sc.student_principal("stu-rc"), sub.id, page.id, text,
            [{"formula": f1.id, "quote": F1_TEXT, "occurrence": 1},
             {"formula": f1.id, "quote": F1_TEXT, "occurrence": 2}],
            note="改开头")
        grading.open_rechecks(sc.repo, COURSE, sub.id, page.id)
        with self.assertRaises(ApiError) as ctx:
            sc.apply("stu-rc", [list(sc.round.sessions)[0]])
        self.assertEqual(ctx.exception.code, "not_eligible")
        self.assertEqual(
            ctx.exception.details["eligibility"]["requirements"][0]["status"],
            "recheck_open")

    def test_uses_current_non_superseded_result(self):
        """复评出新成绩并替代旧成绩后，资格按新成绩判定。"""
        sc = Scenario()
        sub, page = sc.add_student("stu-sup", q1=9.0, q2=9.0)
        sc.make_round([{"sid": "stu-sup", "lines": {"q1": 9, "q2": 9}}],
                      [session_payload(60)])
        # 直接把 q1 复评成 7 分（需支撑：v2 上两份有效双评）
        f1 = next(iter(sub.formulas.values()))
        text = PAGE_V1.replace("本题涉及公式", "本题给出公式")
        submissions.revise_page(
            sc.repo, sc.student_principal("stu-sup"), sub.id, page.id, text,
            [{"formula": f1.id, "quote": F1_TEXT, "occurrence": 1},
             {"formula": f1.id, "quote": F1_TEXT, "occurrence": 2}], "改措辞")
        cases = grading.open_rechecks(sc.repo, COURSE, sub.id, page.id)
        q1case = [c for c in cases if c.item_id == "q1"][0]
        grading.resolve_recheck(sc.repo, COURSE, sub.id, q1case.id, 7.0,
                                "复核降分", materials={page.id: 2})
        ev = exam.evaluate_entry(sc.repo, sc.round.roster["stu-sup"])
        q1 = [r for r in ev["requirements"] if r["item"] == "q1"][0]
        self.assertEqual(q1["status"], "below_line")
        self.assertFalse(ev["eligible"])


# ================================================================ 报名与唯一性


class ApplicationTest(unittest.TestCase):
    def test_apply_records_accept_order_and_preferences(self):
        sc, sids = grade_scenario(3, sessions=[
            session_payload(60, desk="D1"), session_payload(120, desk="D2")])
        s1, s2 = list(sc.round.sessions)
        a0 = sc.apply(sids[0], [s1])
        a1 = sc.apply(sids[1], [s2, s1])
        self.assertEqual(a0.accept_seq, 1)
        self.assertEqual(a1.accept_seq, 2)
        self.assertEqual(a1.preferences, [s2, s1])

    def test_one_active_application_per_student(self):
        sc, sids = grade_scenario(1)
        sid = sids[0]
        sc.apply(sid, list(sc.round.sessions))
        with self.assertRaises(ApiError) as ctx:
            sc.apply(sid, list(sc.round.sessions))
        self.assertEqual(ctx.exception.code, "application_exists")

    def test_cancel_then_reapply_gets_new_queue_position(self):
        sc, sids = grade_scenario(2, sessions=[
            session_payload(60), session_payload(120, desk="D2")])
        sid = sids[0]
        app = sc.apply(sid, list(sc.round.sessions))
        sc.cancel(sid, app.id)
        self.assertEqual(sc.repo.exam.applications[app.id].status,
                         exam.APP_CANCELLED)
        app2 = sc.apply(sid, list(sc.round.sessions))
        self.assertNotEqual(app2.id, app.id)
        self.assertEqual(app2.accept_seq, 2)  # 重新排队，受理顺序靠后

    def test_preference_validation(self):
        sc, sids = grade_scenario(1)
        sid = sids[0]
        with self.assertRaises(ApiError) as ctx:
            sc.apply(sid, [])
        self.assertEqual(ctx.exception.code, "preferences_required")
        with self.assertRaises(ApiError) as ctx:
            sc.apply(sid, ["SES-NOPE"])
        self.assertEqual(ctx.exception.code, "unknown_session")
        s = list(sc.round.sessions)[0]
        with self.assertRaises(ApiError) as ctx:
            sc.apply(sid, [s, s])
        self.assertEqual(ctx.exception.code, "duplicate_preference")

    def test_non_roster_student_forbidden(self):
        sc, _ = grade_scenario(1)
        sc.repo.add_account("stu-outsider", "student", "外人")
        sc.add_student("stu-outsider")
        with self.assertRaises(ApiError) as ctx:
            sc.apply("stu-outsider", list(sc.round.sessions))
        self.assertEqual(ctx.exception.status, 403)


# ================================================================ 补位全流程


class FillFlowTest(unittest.TestCase):
    def test_fill_allocates_max_and_creates_notices(self):
        sc, sids = grade_scenario(4, sessions=[
            session_payload(60, desk="D1", examiner="E1"),
            session_payload(60, desk="D2", examiner="E2"),
            session_payload(120, desk="D3", examiner="E3"),
            session_payload(180, desk="D1", examiner="E4")])
        session_ids = list(sc.round.sessions)
        prefs = {
            sids[0]: [session_ids[0], session_ids[1]],
            sids[1]: [session_ids[0]],
            sids[2]: [session_ids[1], session_ids[2]],
            sids[3]: [session_ids[2], session_ids[3]],
        }
        for sid, pf in prefs.items():
            sc.apply(sid, pf)
        batch, summary = sc.fill()
        self.assertEqual(len(batch.allocations), 4)
        # 每场最多一个通知；所有获选场次互不相同
        sessions_used = [a.session_id for a in batch.allocations]
        self.assertEqual(len(sessions_used), len(set(sessions_used)))
        for alloc in batch.allocations:
            n = sc.repo.exam.notices[alloc.notice_id]
            self.assertEqual(n.status, exam.NOTICE_OFFERED)
            self.assertGreater(n.expires_at, n.issued_at)
            app = sc.repo.exam.applications[alloc.application_id]
            self.assertEqual(app.status, exam.APP_OFFERED)
        self.assertEqual(summary["remaining_waiting"], [])

    def test_existing_notices_and_confirmations_are_kept(self):
        sc, sids = grade_scenario(3, sessions=[
            session_payload(60), session_payload(120, desk="D2"),
            session_payload(180, desk="D3")])
        s1, s2, s3 = [s.id for s in sc.round.sessions.values()]
        sc.apply(sids[0], [s1])
        sc.apply(sids[1], [s2])
        sc.apply(sids[2], [s3, s1])
        _, first = sc.fill()
        # 第一个学生确认 s1 的通知
        n0 = sc.notice_for(sids[0])
        _, c0, created = sc.confirm(sids[0], n0.id)
        self.assertTrue(created)
        # 第二次补位：s1 被确认考位占用，不能再分给任何人
        batch2, summary2 = sc.fill()
        held = set(summary2["held_sessions"])
        self.assertIn(s1, held)
        # sids[2] 的首选 s3 在第一次已获通知；第二次没有新的 waiting（都已 offered/confirmed）
        # 再制造一个新的候补：新学员报名，偏好 s1（被占）与 s3（已被通知占用）
        sc.add_student("stu-new")
        sc.roster_add("stu-new")
        sc.apply("stu-new", [s1, s3, s2])
        batch3, summary3 = sc.fill()
        # 剩余可用场次为空（s1 确认、s2/s3 有效通知），新候补仍等待
        self.assertEqual(batch3.allocations, [])
        self.assertIn(
            [a.id for a in sc.repo.exam.applications.values()
             if a.student_id == "stu-new"][0],
            summary3["remaining_waiting"])

    def test_fill_tiebreak_scenario_end_to_end(self):
        # 与 AllocatorTest 的经典样例同构，但走完整服务：3 学员 2 场。
        sc = Scenario(ttl_seconds=600)
        for sid in ("A", "B", "C"):
            sc.add_student("stu-" + sid, 8, 8)
        s1 = session_payload(60, desk="D1")
        s2 = session_payload(120, desk="D2")
        sc.make_round([{"sid": "stu-A"}, {"sid": "stu-B"}, {"sid": "stu-C"}],
                      [s1, s2])
        S = list(sc.round.sessions.values())
        sc.apply("stu-A", [S[0].id, S[1].id])
        sc.apply("stu-B", [S[0].id])
        sc.apply("stu-C", [S[1].id])
        batch, _ = sc.fill()
        got = {a.student_id: a.session_id for a in batch.allocations}
        self.assertEqual(got, {"stu-A": S[1].id, "stu-B": S[0].id})
        self.assertEqual(batch.remaining_waiting,
                         [a.id for a in sc.repo.exam.applications.values()
                          if a.student_id == "stu-C"])

    def test_fill_skips_started_sessions(self):
        sc, sids = grade_scenario(2, sessions=[
            session_payload(-30),                       # 已开始
            session_payload(120, desk="D2")])
        S = list(sc.round.sessions.values())
        sc.apply(sids[0], [S[0].id, S[1].id])
        sc.apply(sids[1], [S[0].id])  # 只认已开始的那场
        batch, summary = sc.fill()
        used = {a.session_id for a in batch.allocations}
        self.assertNotIn(S[0].id, used)
        # sids[1] 无可分配场次，仍在等待
        waiting_students = {sc.repo.exam.applications[aid].student_id
                            for aid in batch.remaining_waiting}
        self.assertIn(sids[1], waiting_students)


# ================================================================ 通知与确认


class NoticeConfirmTest(unittest.TestCase):
    def _one_notice(self, ttl=120):
        sc, sids = grade_scenario(1, ttl_seconds=ttl, sessions=[
            session_payload(60, dur=45)])
        sc.apply(sids[0], list(sc.round.sessions))
        _, summary = sc.fill()
        return sc, sids[0], sc.notice_for(sids[0])

    def test_confirm_creates_confirmation_and_idempotent_retry(self):
        sc, sid, n = self._one_notice()
        notice, conf, created = sc.confirm(sid, n.id)
        self.assertTrue(created)
        self.assertEqual(notice.status, exam.NOTICE_CONFIRMED)
        self.assertEqual(conf.status, exam.CONF_CONFIRMED)
        app = [a for a in sc.repo.exam.applications.values()
               if a.student_id == sid][0]
        self.assertEqual(app.status, exam.APP_CONFIRMED)
        # 重试：同一确认记录、同一 id，created=False
        n2, c2, created2 = sc.confirm(sid, n.id)
        self.assertFalse(created2)
        self.assertEqual(c2.id, conf.id)
        self.assertEqual(n2.confirmation_id, conf.id)

    def test_other_student_cannot_confirm(self):
        sc, sid, n = self._one_notice()
        sc.add_student("stu-other")
        with self.assertRaises(ApiError) as ctx:
            exam.confirm_notice(sc.repo, sc.student_principal("stu-other"), n.id)
        self.assertEqual(ctx.exception.status, 403)

    def test_unknown_notice_404(self):
        sc, _, _ = self._one_notice()
        with self.assertRaises(ApiError) as ctx:
            sc.confirm("stu-0", "NTF-9999")
        self.assertEqual(ctx.exception.status, 404)

    def test_ttl_expiry_invalidates_notice_and_ends_application(self):
        sc, sid, n = self._one_notice(ttl=60)
        sc.clock.advance(seconds=61)
        with self.assertRaises(ApiError) as ctx:
            sc.confirm(sid, n.id)
        self.assertEqual(ctx.exception.code, "notice_expired")
        stored_n = sc.repo.exam.notices[n.id]
        self.assertEqual(stored_n.status, exam.NOTICE_EXPIRED)
        app = [a for a in sc.repo.exam.applications.values()
               if a.student_id == sid][0]
        self.assertEqual(app.status, exam.APP_EXPIRED)
        # 过期后再补位：该生不在候补队列；场次释放给其他人
        sc.add_student("stu-late")
        sc.roster_add("stu-late")
        sc.apply("stu-late", [n.session_id])
        batch, _ = sc.fill()
        self.assertEqual([a.student_id for a in batch.allocations], ["stu-late"])

    def test_session_start_invalidates_unconfirmed_notice(self):
        sc, sid, n = self._one_notice(ttl=7200)
        # 场次 BASE+60min 开始；TTL 2h 未到，因此按“开考即失效”处理
        sc.clock.t = BASE + timedelta(minutes=60)
        with self.assertRaises(ApiError) as ctx:
            sc.confirm(sid, n.id)
        self.assertEqual(ctx.exception.code, "session_started")
        self.assertEqual(sc.repo.exam.notices[n.id].status,
                         exam.NOTICE_EXPIRED)

    def test_confirm_after_start_of_other_conditions(self):
        # 确认时 TTL 未到但场次已开 → 拒绝
        sc, sid, n = self._one_notice(ttl=7200)
        sc.clock.t = BASE + timedelta(minutes=61)  # 场次 [60,105)
        with self.assertRaises(ApiError) as ctx:
            sc.confirm(sid, n.id)
        self.assertEqual(ctx.exception.code, "session_started")

    def test_confirmed_seat_survives_until_end_and_marks_finished(self):
        sc, sid, n = self._one_notice(ttl=3600)
        sc.confirm(sid, n.id)
        sc.clock.t = BASE + timedelta(minutes=106)  # 场次结束后
        exam.reconcile_all(sc.repo)
        conf = sc.repo.exam.confirmations[
            sc.repo.exam.notices[n.id].confirmation_id]
        self.assertEqual(conf.status, exam.CONF_FINISHED)


class CancelTest(unittest.TestCase):
    def test_cancel_waiting(self):
        sc, sids = grade_scenario(1)
        app = sc.apply(sids[0], list(sc.round.sessions))
        out = sc.cancel(sids[0], app.id)
        self.assertEqual(out.status, exam.APP_CANCELLED)
        # 幂等
        again = sc.cancel(sids[0], app.id)
        self.assertEqual(again.id, app.id)

    def test_cancel_offered_releases_session(self):
        sc, sids = grade_scenario(2, sessions=[
            session_payload(60), session_payload(120, desk="D2")])
        S = list(sc.round.sessions.values())
        sc.apply(sids[0], [S[0].id])
        sc.apply(sids[1], [S[0].id, S[1].id])
        _, _ = sc.fill()  # sids[0] 按顺序优先拿 S0
        n0 = sc.notice_for(sids[0])
        app0 = [a for a in sc.repo.exam.applications.values()
                if a.student_id == sids[0]][0]
        sc.cancel(sids[0], app0.id)
        self.assertEqual(sc.repo.exam.notices[n0.id].status,
                         exam.NOTICE_CANCELLED)
        # sids[1] 在第一次补位时已按其第二偏好拿到 S1 的有效通知。
        # 再补位，释放的 S0 可被新候补使用。
        sc.add_student("stu-new")
        sc.roster_add("stu-new")
        sc.apply("stu-new", [S[0].id])
        batch, summary = sc.fill()
        self.assertIn("stu-new", [a.student_id for a in batch.allocations])

    def test_cancel_confirmed_before_start_releases(self):
        sc, sids = grade_scenario(1, sessions=[session_payload(120)])
        sid = sids[0]
        sc.apply(sid, list(sc.round.sessions))
        _, _ = sc.fill()
        n = sc.notice_for(sid)
        _, conf, _ = sc.confirm(sid, n.id)
        app = [a for a in sc.repo.exam.applications.values()
               if a.student_id == sid][0]
        sc.cancel(sid, app.id)
        self.assertEqual(sc.repo.exam.confirmations[conf.id].status,
                         exam.CONF_CANCELLED)
        holds = exam.live_session_holds(
            sc.repo.exam, sc.round, sc.clock())
        self.assertEqual(holds, {})

    def test_cancel_confirmed_after_start_rejected(self):
        sc, sids = grade_scenario(1, sessions=[session_payload(60)])
        sid = sids[0]
        sc.apply(sid, list(sc.round.sessions))
        sc.fill()
        n = sc.notice_for(sid)
        sc.confirm(sid, n.id)
        sc.clock.t = BASE + timedelta(minutes=60, seconds=1)
        app = [a for a in sc.repo.exam.applications.values()
               if a.student_id == sid][0]
        with self.assertRaises(ApiError) as ctx:
            sc.cancel(sid, app.id)
        self.assertEqual(ctx.exception.code, "session_started")

    def test_cannot_cancel_others_application(self):
        sc, sids = grade_scenario(2)
        app = sc.apply(sids[0], list(sc.round.sessions))
        with self.assertRaises(ApiError) as ctx:
            sc.cancel(sids[1], app.id)
        self.assertEqual(ctx.exception.status, 403)


# ================================================================ 成绩变更对账


class ReconcileWithGradesTest(unittest.TestCase):
    def _revising_student_round(self, sid="stu-rc", confirm_first=True):
        sc = Scenario(ttl_seconds=3600)
        sub, page = sc.add_student(sid, 9.0, 9.0)
        sessions = [session_payload(120, dur=45)]  # BASE+120min 开考
        sc.make_round([{"sid": sid, "lines": {"q1": 8, "q2": 8}}], sessions)
        sc.apply(sid, list(sc.round.sessions))
        sc.fill()
        n = sc.notice_for(sid)
        conf = None
        if confirm_first:
            _, conf, _ = sc.confirm(sid, n.id)
        return sc, sub, page, n, conf

    def _harmless_revision(self, sc, sid, sub, page):
        from app.demo import F1_TEXT, PAGE_V1
        f1 = next(iter(sub.formulas.values()))
        text = PAGE_V1.replace("本题涉及公式", "本题给出公式")
        submissions.revise_page(
            sc.repo, sc.student_principal(sid), sub.id, page.id, text,
            [{"formula": f1.id, "quote": F1_TEXT, "occurrence": 1},
             {"formula": f1.id, "quote": F1_TEXT, "occurrence": 2}],
            note="只改开头措辞")

    def test_open_recheck_revokes_confirmed_seat_before_start(self):
        sc, sub, page, n, conf = self._revising_student_round()
        self._harmless_revision(sc, "stu-rc", sub, page)
        grading.open_rechecks(sc.repo, COURSE, sub.id, page.id)
        # 钩子已在 open_rechecks 内对账
        self.assertEqual(sc.repo.exam.notices[n.id].status,
                         exam.NOTICE_REVOKED)
        self.assertEqual(sc.repo.exam.confirmations[conf.id].status,
                         exam.CONF_REVOKED)
        app = [a for a in sc.repo.exam.applications.values()
               if a.student_id == "stu-rc"][0]
        self.assertEqual(app.status, exam.APP_TERMINATED)
        holds = exam.live_session_holds(sc.repo.exam, sc.round, sc.clock())
        self.assertEqual(holds, {})

    def test_open_recheck_terminates_waiting_application(self):
        sc = Scenario()
        sub, page = sc.add_student("stu-w", 9, 9)
        sc.make_round([{"sid": "stu-w", "lines": {"q1": 8, "q2": 8}}],
                      [session_payload(120)])
        app = sc.apply("stu-w", list(sc.round.sessions))
        self._harmless_revision(sc, "stu-w", sub, page)
        grading.open_rechecks(sc.repo, COURSE, sub.id, page.id)
        self.assertEqual(sc.repo.exam.applications[app.id].status,
                         exam.APP_TERMINATED)

    def test_grade_change_after_start_keeps_historical_confirmation(self):
        sc, sub, page, n, conf = self._revising_student_round()
        sc.clock.t = BASE + timedelta(minutes=121)  # 已开考
        self._harmless_revision(sc, "stu-rc", sub, page)
        grading.open_rechecks(sc.repo, COURSE, sub.id, page.id)
        # 开考后的复评状态变更不撤销历史确认
        self.assertEqual(sc.repo.exam.confirmations[conf.id].status,
                         exam.CONF_CONFIRMED)
        app = [a for a in sc.repo.exam.applications.values()
               if a.student_id == "stu-rc"][0]
        self.assertEqual(app.status, exam.APP_CONFIRMED)

    def test_requalify_requires_new_application_old_notice_dead(self):
        sc, sub, page, n, conf = self._revising_student_round()
        self._harmless_revision(sc, "stu-rc", sub, page)
        cases = grading.open_rechecks(sc.repo, COURSE, sub.id, page.id)
        # 复评维持高分并关闭工单 → 重新具备资格
        for c in cases:
            grading.resolve_recheck(sc.repo, COURSE, sub.id, c.id, 9.0,
                                    "材料未受影响，维持 9 分",
                                    materials={page.id: 2})
        # 旧通知已兑现过且其确认记录被资格变更撤销：重试只返回同一条（已撤销的）
        # 确认记录及其当前状态，不能借此重新获得考位。
        old_notice, old_conf, created = sc.confirm("stu-rc", n.id)
        self.assertFalse(created)
        self.assertEqual(old_conf.id, conf.id)
        self.assertEqual(old_conf.status, exam.CONF_REVOKED)
        self.assertEqual(old_notice.status, exam.NOTICE_REVOKED)
        # 重新报名排队
        app2 = sc.apply("stu-rc", list(sc.round.sessions))
        self.assertEqual(app2.accept_seq, 2)
        batch, summary = sc.fill()
        self.assertEqual([a.student_id for a in batch.allocations], ["stu-rc"])
        n2 = batch.allocations[0].notice_id
        _, conf2, created = sc.confirm("stu-rc", n2)
        self.assertTrue(created)
        self.assertNotEqual(conf2.id, conf.id)


# ================================================================ 持久化重启


class PersistenceRestartTest(unittest.TestCase):
    def test_snapshot_roundtrip_and_continue(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            sc, sids = grade_scenario(3, state_path=path, sessions=[
                session_payload(60), session_payload(120, desk="D2"),
                session_payload(180, desk="D3")])
            S = list(sc.round.sessions.values())
            sc.apply(sids[0], [S[0].id])
            sc.apply(sids[1], [S[1].id, S[0].id])
            sc.apply(sids[2], [S[2].id])
            batch, _ = sc.fill()
            n0 = sc.notice_for(sids[0])
            _, conf0, _ = sc.confirm(sids[0], n0.id)
            sc.save()

            repo2 = load_repo(path)
            # 点评图也完整恢复
            self.assertEqual(len(repo2.submissions), 3)
            self.assertEqual(len(repo2.accounts), 9)  # build_demo 6 + 3 学员
            rnd2 = repo2.exam.rounds[sc.round.id]
            board = exam.round_board(repo2, rnd2)
            self.assertEqual(board["counts"]["confirmed"], 1)
            self.assertIn(conf0.id, repo2.exam.confirmations)
            # 序列计数器恢复
            before_app = repo2.exam.app_seq._n
            repo2.clock = Clock(BASE)
            # 重启后重试同一确认：返回同一记录与当前状态
            notice, conf, created = exam.confirm_notice(
                repo2, Principal(sids[0], "student"), n0.id)
            self.assertFalse(created)
            self.assertEqual(conf.id, conf0.id)
            self.assertEqual(conf.status, exam.CONF_CONFIRMED)
            # 再跑一次补位：没有新的候补时不应产生重复分配
            b2, sum2 = exam.run_fill(repo2, COURSE, rnd2.id)
            self.assertEqual(b2.allocations, [])
            confirmed_sessions = {c.session_id for c in
                                 repo2.exam.confirmations.values()
                                 if c.status == exam.CONF_CONFIRMED}
            for a in b2.allocations:
                self.assertNotIn(a.session_id, confirmed_sessions)
            self.assertGreaterEqual(repo2.exam.app_seq._n, before_app)
            repo2.persist()
            repo3 = load_repo(path)
            self.assertEqual(repo3.exam.confirmations[conf0.id].status,
                             exam.CONF_CONFIRMED)

    def test_expired_notice_not_revived_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            sc = Scenario(ttl_seconds=60, state_path=path, base=BASE)
            sc.add_student("stu-x", 8, 8)
            # 场次放在 BASE+60min；TTL 60s
            sc.make_round([{"sid": "stu-x"}], [session_payload(60)])
            sc.apply("stu-x", list(sc.round.sessions))
            sc.fill()
            nid = sc.notice_for("stu-x").id
            sc.clock.advance(seconds=61)
            exam.reconcile_all(sc.repo)
            self.assertEqual(sc.repo.exam.notices[nid].status,
                             exam.NOTICE_EXPIRED)
            sc.save()

            repo2 = load_repo(path)  # 不注入时钟，用真实时钟；状态本身是终态
            self.assertEqual(repo2.exam.notices[nid].status,
                             exam.NOTICE_EXPIRED)
            with self.assertRaises(ApiError) as ctx:
                exam.confirm_notice(repo2, Principal("stu-x", "student"), nid)
            self.assertEqual(ctx.exception.code, "notice_expired")
            # 重启后继续办理：课程组可以对释放场次补位给新学员（先种成绩）
            sub, page = seed_published_student(repo2, "stu-y", 8, 8)
            rnd = repo2.exam.rounds[sc.round.id]
            entry = exam.RosterEntry("stu-y", [
                exam.Requirement(sub.id, page.id, "q1", 8),
                exam.Requirement(sub.id, page.id, "q2", 8)])
            rnd.roster["stu-y"] = entry
            repo2.clock = Clock(BASE + timedelta(minutes=2))
            app = exam.submit_application(
                repo2, Principal("stu-y", "student"), rnd.id,
                [list(rnd.sessions.values())[0].id])
            batch, _ = exam.run_fill(repo2, COURSE, rnd.id)
            self.assertEqual([a.student_id for a in batch.allocations],
                             ["stu-y"])
            self.assertNotEqual(batch.allocations[0].notice_id, nid)


# ================================================================ HTTP 端到端


class ExamHTTPTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state_path = os.path.join(cls.tmp.name, "http_state.json")
        cls.sc, cls.sids = grade_scenario(
            5, state_path=cls.state_path,
            sessions=[session_payload(60, desk="D1", examiner="E1"),
                      session_payload(60, desk="D2", examiner="E2"),
                      session_payload(120, desk="D3", examiner="E3"),
                      session_payload(180, desk="D1", examiner="E4"),
                      session_payload(240, desk="D2", examiner="E5")])
        cls.httpd = serve(cls.sc.repo, "127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.rid = cls.sc.round.id

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, token="tok-course"):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def test_01_auth_and_board_permissions(self):
        status, body = self.call("GET", "/exam/rounds", token=None)
        self.assertEqual(status, 401)
        status, body = self.call("GET", "/exam/rounds", token="tok-course")
        self.assertEqual(status, 200)
        self.assertTrue(any(r["id"] == self.rid for r in body["rounds"]))
        status, board = self.call("GET", "/exam/rounds/%s/board" % self.rid,
                                  token="tok-course")
        self.assertEqual(status, 200)
        self.assertEqual(len(board["sessions"]), 5)
        # 学员不能看完整 board
        status, body = self.call("GET", "/exam/rounds/%s/board" % self.rid,
                                 token="tok-%s" % self.sids[0])
        self.assertEqual(status, 403)
        # 学员看轮次详情是自己的视图
        status, view = self.call("GET", "/exam/rounds/%s" % self.rid,
                                 token="tok-%s" % self.sids[0])
        self.assertEqual(status, 200)
        self.assertIn("my_eligibility", view)
        self.assertTrue(view["my_eligibility"]["eligible"])

    def test_02_apply_fill_confirm_idempotent_over_http(self):
        sid = self.sids[0]
        sessions = [s["id"] for s in self.call(
            "GET", "/exam/rounds/%s" % self.rid, token="tok-course")[1]["sessions"]]
        status, body = self.call(
            "POST", "/exam/rounds/%s/applications" % self.rid,
            {"preferences": sessions[:2]}, token="tok-%s" % sid)
        self.assertEqual(status, 201, body)
        app_id = body["application"]
        # 重复报名 409
        status, body = self.call(
            "POST", "/exam/rounds/%s/applications" % self.rid,
            {"preferences": sessions[:2]}, token="tok-%s" % sid)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "application_exists")
        # 学员不能发起补位
        status, body = self.call("POST", "/exam/rounds/%s/fill" % self.rid,
                                 {}, token="tok-%s" % sid)
        self.assertEqual(status, 403)
        # 课程组补位
        status, fill = self.call("POST", "/exam/rounds/%s/fill" % self.rid,
                                 {}, token="tok-course")
        self.assertEqual(status, 201, fill)
        alloc = [a for a in fill["allocated"] if a["student"] == sid]
        self.assertEqual(len(alloc), 1)
        nid = alloc[0]["notice"]
        # 别人不能确认
        other = self.sids[1]
        status, body = self.call("POST", "/exam/notices/%s/confirm" % nid,
                                 {}, token="tok-%s" % other)
        self.assertEqual(status, 403)
        # 本人确认
        status, conf1 = self.call("POST", "/exam/notices/%s/confirm" % nid,
                                  {}, token="tok-%s" % sid)
        self.assertEqual(status, 201, conf1)
        cid = conf1["confirmation"]["id"]
        self.assertEqual(conf1["confirmation"]["status"], "confirmed")
        # 重试：同一确认记录，200
        status, conf2 = self.call("POST", "/exam/notices/%s/confirm" % nid,
                                  {}, token="tok-%s" % sid)
        self.assertEqual(status, 200, conf2)
        self.assertEqual(conf2["confirmation"]["id"], cid)
        self.assertFalse(conf2["created"])
        # 学员视角 /exam/my
        status, my = self.call("GET", "/exam/my", token="tok-%s" % sid)
        self.assertEqual(status, 200)
        self.assertEqual(my["applications"][0]["confirmation"]["id"], cid)
        # 课程看板能看到确认
        status, board = self.call("GET", "/exam/rounds/%s/board" % self.rid,
                                  token="tok-course")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(board["counts"]["confirmed"], 1)

    def test_03_ineligible_student_over_http(self):
        # 新加一个成绩不达标的学员到轮次名单（通过服务层改名单后 HTTP 报名）
        sid = "stu-http-low"
        self.sc.add_student(sid, 7.0, 5.0)
        sub, page = self.sc.students[sid]
        self.sc.round.roster[sid] = exam.RosterEntry(sid, [
            exam.Requirement(sub.id, page.id, "q1", 8),
            exam.Requirement(sub.id, page.id, "q2", 6)])
        sessions = list(self.sc.round.sessions.values())
        status, body = self.call(
            "POST", "/exam/rounds/%s/applications" % self.rid,
            {"preferences": [sessions[0].id]}, token="tok-%s" % sid)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "not_eligible")

    def test_04_concurrent_confirms_same_notice_and_fills(self):
        # 为剩余学员各报一个偏好，然后一次性补位，再并发确认各自通知
        remaining = [s for s in self.sids if s not in
                     {a["student"] for a in self._board_allocations()}]
        sessions = list(self.sc.round.sessions.values())
        for i, sid in enumerate(remaining):
            self.call("POST", "/exam/rounds/%s/applications" % self.rid,
                      {"preferences": [sessions[i % len(sessions)].id]},
                      token="tok-%s" % sid)
        status, fill = self.call("POST", "/exam/rounds/%s/fill" % self.rid,
                                 {}, token="tok-course")
        self.assertEqual(status, 201)
        notices = [(a["student"], a["notice"]) for a in fill["allocated"]]
        # 同一通知并发确认 8 次：只有一条确认
        if notices:
            sid0, nid0 = notices[0]
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(
                    lambda _: self.call("POST", "/exam/notices/%s/confirm" % nid0,
                                        {}, token="tok-%s" % sid0),
                    range(8)))
            cids = {b["confirmation"]["id"] for st, b in results
                    if st in (200, 201)}
            self.assertEqual(len(cids), 1)
        # 各通知并发确认 + 并发看板/补位，不应出现 500 或重复占场
        def confirm_one(pair):
            sid, nid = pair
            return self.call("POST", "/exam/notices/%s/confirm" % nid,
                             {}, token="tok-%s" % sid)
        with ThreadPoolExecutor(max_workers=len(notices) + 2) as pool:
            conf_results = list(pool.map(confirm_one, notices))
            list(pool.map(lambda _: self.call(
                "POST", "/exam/rounds/%s/fill" % self.rid, {},
                token="tok-course"), range(4)))
        self.assertTrue(all(st in (200, 201) for st, _ in conf_results),
                        conf_results)
        status, board = self.call("GET", "/exam/rounds/%s/board" % self.rid,
                                  token="tok-course")
        self.assertEqual(status, 200)
        # 每个场次至多一个有效占用
        seen_sessions = {}
        for c in board["confirmations"]:
            if c["status"] == "confirmed":
                self.assertNotIn(c["session"], seen_sessions)
                seen_sessions[c["session"]] = c["id"]

    def _board_allocations(self):
        status, board = self.call("GET", "/exam/rounds/%s/board" % self.rid,
                                  token="tok-course")
        return board["applications"]


    def test_05_short_alias_routes(self):
        status, body = self.call("GET", "/rounds", token="tok-course")
        self.assertEqual(status, 200)
        self.assertTrue(any(r["id"] == self.rid for r in body["rounds"]))
        status, body = self.call("GET", "/rounds/%s/board" % self.rid,
                                 token="tok-course")
        self.assertEqual(status, 200)
        status, body = self.call("GET", "/my/rounds",
                                 token="tok-%s" % self.sids[0])
        self.assertEqual(status, 200)
        self.assertTrue(body["applications"])


class RestartHTTPServerTest(unittest.TestCase):
    """模拟进程重启：带快照的服务关闭后，用快照新建仓储与服务继续办理。"""

    def test_http_continues_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            sc, sids = grade_scenario(2, state_path=path, sessions=[
                session_payload(60), session_payload(120, desk="D2")])
            httpd = serve(sc.repo, "127.0.0.1", 0)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()

            def call(port, method, path, body=None, token="tok-course"):
                data = json.dumps(body).encode() if body is not None else None
                req = urllib.request.Request(
                    "http://127.0.0.1:%d%s" % (port, path), data=data, method=method)
                req.add_header("Content-Type", "application/json")
                req.add_header("Authorization", "Bearer " + token)
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())

            rid = sc.round.id
            sessions = [s.id for s in sc.round.sessions.values()]
            st, body = call(port, "POST",
                             "/exam/rounds/%s/applications" % rid,
                             {"preferences": sessions},
                             token="tok-%s" % sids[0])
            self.assertEqual(st, 201, body)
            st, fill = call(port, "POST", "/exam/rounds/%s/fill" % rid, {})
            self.assertEqual(st, 201, fill)
            nid = fill["allocated"][0]["notice"]
            st, conf = call(port, "POST", "/exam/notices/%s/confirm" % nid,
                            {}, token="tok-%s" % sids[0])
            self.assertEqual(st, 201, conf)
            cid = conf["confirmation"]["id"]
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)

            # —— 重启：从快照加载，起新服务 ——
            repo2 = load_repo(path)
            repo2.clock = Clock(BASE)
            httpd2 = serve(repo2, "127.0.0.1", 0)
            port2 = httpd2.server_address[1]
            t2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
            t2.start()
            try:
                st, board = call(port2, "GET",
                                 "/exam/rounds/%s/board" % rid)
                self.assertEqual(st, 200, board)
                self.assertEqual(board["confirmations"][0]["id"], cid)
                # 重试确认返回同一记录
                st, again = call(port2, "POST",
                                 "/exam/notices/%s/confirm" % nid,
                                 {}, token="tok-%s" % sids[0])
                self.assertEqual(st, 200, again)
                self.assertEqual(again["confirmation"]["id"], cid)
                # 重启后用原有成绩接口仍可查询
                sid_sub = next(iter(repo2.submissions))
                st, public = call(port2, "GET",
                                  "/public/submissions/%s" % sid_sub,
                                  token="tok-mock-audit")
                self.assertEqual(st, 200, public)
                self.assertTrue(public["results"])
            finally:
                httpd2.shutdown()
                httpd2.server_close()
                t2.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
