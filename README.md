# 建筑设计牌照培训 · 人工点评服务

学员提交题页（多道题可以共用同一份指数公式），评阅员按**实际看到的那一版**打
**码点位置**的分数与扣项；学员可以发更正，更正是否影响已给出的评分由服务端判定；
课程组批量发布时，**每道题**必须有足够支撑；发布后再改题页，只开**定向复评**，
不改历史成绩。

零依赖：Python 3.11+ 标准库。测试与样例都可直接运行。

```bash
python3 -m unittest discover -s tests -v     # 153 个用例（点评 47 + 排考 51 + 交接 35 + 资格证明 20）
python3 examples/demo_flow.py                # 点评完整场景，打印每一步
python3 examples/exam_flow.py                # 实操排考全流程（含重启续办），打印每一步
python3 examples/handover_flow.py            # 交卷对账 → 送评交接 → 签收/撤回/退回
python3 examples/cert_flow.py                # 资格证明：自动拉起校内服务+核验台两个进程，
                                             # 演示签发查询/复评失效/丢响应与双端重启续办（82 项断言）
python3 -m app.server --demo --port 8000     # 载入点评+排考+交卷演示数据并起 HTTP 服务
python3 examples/exam_flow.py --serve --port 8000   # 只载入排考演示轮并起服务
python3 examples/handover_flow.py --serve --port 8000  # 只载入交卷演示轮并起服务
```

资格证明是**两个独立 HTTP 进程 + 各自数据文件**的联调形态：校内服务（沿用
`app.server` 管理成绩/复评/排考，新增 `/certs/*`）默认 8200；外部核验台
（`python3 -m app.console_server`，独立账本）默认 8201。`examples/cert_flow.py`
会自己拉起、杀停、重启这两个进程并演完规定剧本；手动双进程体验见下文
“实操报考资格证明”一节。

排考轮次的状态默认快照到 `data/state.json`（`--state` / `APP_STATE_FILE` 可改，
`--no-state` 纯内存，`--reset` 重新播种）；**重启进程后自动从快照续办同一轮**。

---

## 线下实操考试排考（报名 → 候补 → 补位通知 → 确认考位）

课程组用本服务已发布的成绩组织一轮线下实操考试。排考模块在 `app/exam.py`，
持久化在 `app/persistence.py`，演示数据在 `app/exam_demo.py`，
测试在 `tests/test_exam.py`（51 个用例，含分配算法与暴力枚举对拍、
真实 socket 的 HTTP 端到端、并发确认、重启恢复）。

### 规则与实现对照

1. **开轮登记**：`POST /exam/rounds` 一次登记
   * 可报名学员名单，每人的必需题项 `(submission, page, item)` 与分数线 `min_score`
     （`page` 可省略，提交里只有一个含该题项的题页时自动定位）；
   * 每场的 `start_at / end_at`（ISO 8601）、`desk`（工位）、`examiner`（考官）；
   * 通知保留时长 `notice_ttl_seconds`（或 `notice_ttl_minutes`，默认 900 秒）。
   名单里的学员账号不存在时自动开通（令牌沿用 `tok-<学员id>` 约定）。
2. **资源冲突闸门**：同工位或同考官的场次区间按 `[start, end)` 判定重叠；
   重叠一律 `409 resource_overlap`（响应里给出冲突资源与两场 id），
   **首尾相接**（`a.end == b.start`）合法。每场容量 1，占用按“有效通知 + 已确认考位”
   计算，天然不会超卖。
3. **资格口径**：报名（以及每次补位/确认/对账）都取各指定题项
   **当前未被替代的已发布成绩**（`superseded_by is None`，与复评新结果同一口径）
   及其复评状态：成绩不存在 → `not_published`；有进行中复评工单 → `recheck_open`；
   分数低于线 → `below_line`；全部通过才允许报名，否则 `409 not_eligible`
   并带回每题的判定明细。
4. **一份有效申请**：同一学员在同一轮有 `waiting/offered/confirmed` 申请时，
   再次报名 → `409 application_exists`。申请被取消/通知过期/失格终止后可以重新报名，
   但会拿到**新的受理序号**排到队尾；曾经确认过考位（含已结束）的轮次不能再报名。
5. **学员偏好**：`POST /exam/rounds/{rid}/applications` 的 `preferences` 是有序
   场次 id 列表；只校验属于本轮、不重复、非空；能否获选还要求该场在补位时
   **尚未开始**且仍有剩余资源。
6. **补位算法**（`exam.run_fill`，课程组 `POST .../fill`，每次补位一个原子批次）：
   * 先做时间清理（到期/开考的未兑现通知失效）与资格对账；
   * **保留**所有尚有效的 `offered` 通知与 `confirmed` 考位对应的场次；
   * 从剩余、未开始的场次与 `waiting` 申请之间构造“学员→其填报偏好场次”的二分图，
     用带层级元组代价的最小费用最大流求最优匹配，目标严格按题述次序：
     ① 安排人数最多；② 人数相同时按报名受理顺序逐人优先让靠前学员入选
     （字典序最大化入选向量）；③ 入选名单相同时按同一顺序逐人最小化偏好序号
     （越靠前学员越先满足第一偏好）。`tests/test_exam.py` 用 300 组随机图与
     暴力枚举对拍验证该最优性。
   * 每个获选人生成一条 `NTF-` 通知（`issued_at + TTL = expires_at`），
     申请转 `offered`；本批安排与剩余等待名单写入 `FILL-` 补位批次并出现在看板。
7. **通知与确认**：通知在 TTL 内保留原场次（该场计入占用）；
   到期（`notice_expired`）或场次开考（`session_started`）即失效，
   申请同时结束为 `expired`。只有通知本人能 `POST /exam/notices/{nid}/confirm`：
   * 首次确认生成 `CFM-` 确认记录，通知/申请转 `confirmed`，考位占用到该场结束；
   * **对同一通知重试确认返回同一条确认记录及其当前状态**（`created:false`，HTTP 200），
     即使该记录之后被取消/撤销/结束也原样返回当前状态；
   * 通知已失效 → `409`（错误码带精确原因）；确认他人通知 → `403`。
8. **取消**：学员可在开考前取消自己的 `waiting` 申请、`offered` 通知或
   `confirmed` 考位（`POST /exam/applications/{aid}/cancel`，幂等）；
   取消即释放场次，之后的补位可安排候补。开考后取消已确认考位 → `409 session_started`。
9. **成绩/复评变更联动**：`publish`、`open_rechecks`、`resolve_recheck` 三个原有
   成绩操作在落库后都会调用 `exam.reconcile_all`（同一把仓储锁内）：
   * 必需成绩被新结果替代后分数线不再满足、或指定题项出现进行中复评 →
     该学员的 `waiting` 申请、未兑现 `offered` 通知、以及**开考前**的
     `confirmed` 考位全部置为 `terminated/revoked` 并释放场次；
   * **开考后的成绩变化不撤销历史确认**（确认记录保留 `confirmed`，
     场次结束后由清理转 `finished`）；
   * 重新具备资格后必须重新报名排队；旧通知重试只会返回已撤销的旧确认记录，
     不能用于新申请。
10. **并发与持久化**：HTTP 层是 `ThreadingHTTPServer` + 进程内 `RLock`，
    每个请求在同一把锁内完成处理并写一次 JSON 快照；确认幂等 + 锁串行化保证
    并行确认/补位/成绩操作结果一致（测试含 8 线程同通知并发确认、
    多通知并发确认与并发补位）。快照覆盖账号、点评对象图、复评工单与全部排考
    记录及 id 序列计数器，原子 `临时文件+fsync+os.replace` 写入；重启后
    状态与序号连续，过期通知保持终态，**不会重复分配或复活过期通知**
    （`PersistenceRestartTest` 与 `RestartHTTPServerTest` 覆盖）。

### 排考 HTTP 接口

鉴权同样是 `Authorization: Bearer <token>`。课程组角色 `course`（审计用 `mock`
同权）；报名/确认/取消/`/exam/my` 只接受 `student` 且只能操作本人记录。

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/exam/rounds` | course/mock | 开轮：名单+分数线+场次+TTL，返回轮次配置 |
| GET | `/exam/rounds` | 登录用户 | 轮次列表；课程组带进展计数，学员只带自己的状态 |
| GET | `/exam/rounds/{rid}` | 登录用户 | 课程组=完整看板；学员=轮次配置+本人资格与申请；其他 staff=配置 |
| GET | `/exam/rounds/{rid}/board` | course/mock | 课程组完整排考/候补/通知/确认/补位批次看板 |
| GET | `/exam/rounds/{rid}/eligibility` | 学员本人 | 自己在本轮每题的资格明细 |
| POST | `/exam/rounds/{rid}/applications` | student | 提交偏好 `{"preferences":[sid,...]}` |
| POST | `/exam/rounds/{rid}/fill` | course/mock | 发起一次补位，返回本批安排与剩余等待 |
| POST | `/exam/rounds/{rid}/reconcile` | course/mock | 手动触发时间清理+资格对账（一般自动执行） |
| POST | `/exam/applications/{aid}/cancel` | 学员本人 | 开考前取消申请/通知/考位（幂等） |
| POST | `/exam/notices/{nid}/confirm` | 学员本人 | 确认通知；重试返回同一确认记录 |
| GET | `/exam/my` | student | 自己跨轮的全部申请、通知与考位 |

交卷对账与送评交接另有 10 个接口，见下文“交接 HTTP 接口”。

演示服务令牌（`--demo` 或 `examples/exam_flow.py --serve` 播种）：
`tok-course`；学员 `tok-stu-lin / tok-stu-wang / tok-stu-zhao / tok-stu-chen /
tok-stu-zhou / tok-stu-wu / tok-stu-zheng`（`tok-stu-liu` 成绩不达标，用于演示
报名被拒）；点评链路另有 `tok-rev-a / tok-rev-b / tok-lead-c / tok-mock-audit`。

### 一段可复制的排考 curl

先按前文把某学员的提交与题项发布出成绩（演示轮里这些数据已由 `--demo` 种好），
然后：

```bash
H='-H Content-Type:application/json'
A='-H Authorization:Bearer\ tok-course'
S='-H Authorization:Bearer\ tok-stu-wang'

# 课程组开轮（时间用 ISO 8601；同工位/考官重叠会 409）
curl -s -X POST localhost:8000/exam/rounds $H $A -d '{
  "title": "2026 秋实操考试", "notice_ttl_seconds": 1800,
  "roster": [{
    "student_id": "stu-wang", "display_name": "王同学",
    "requirements": [
      {"submission": "SUB-0002", "page": "PG-0001", "item": "q1", "min_score": 8},
      {"submission": "SUB-0002", "page": "PG-0001", "item": "q2", "min_score": 8}]}],
  "sessions": [
    {"start_at": "2026-12-10T10:00:00+00:00", "end_at": "2026-12-10T10:45:00+00:00",
     "desk": "DESK-1", "examiner": "EXAM-LI"},
    {"start_at": "2026-12-10T10:45:00+00:00", "end_at": "2026-12-10T11:30:00+00:00",
     "desk": "DESK-1", "examiner": "EXAM-ZHAO"}]}'
# -> {"round":"RND-0001", "sessions":[{"id":"SES-0001",...},{"id":"SES-0002",...}]}

# 学员查自己的资格并按偏好报名
curl -s localhost:8000/exam/rounds/RND-0001/eligibility -H 'Authorization: Bearer tok-stu-wang'
curl -s -X POST localhost:8000/exam/rounds/RND-0001/applications $H \
  -H 'Authorization: Bearer tok-stu-wang' \
  -d '{"preferences":["SES-0001","SES-0002"]}'

# 课程组补位：返回 allocated（谁拿到哪场哪条通知）与 remaining_waiting
curl -s -X POST localhost:8000/exam/rounds/RND-0001/fill $H $A -d '{}'

# 学员确认通知（重试同一 nid 返回同一 confirmation）
curl -s -X POST localhost:8000/exam/notices/NTF-0001/confirm $H \
  -H 'Authorization: Bearer tok-stu-wang' -d '{}'

# 课程组看全量排考与候补进展；学员只看自己
curl -s localhost:8000/exam/rounds/RND-0001/board $A
curl -s localhost:8000/exam/my -H 'Authorization: Bearer tok-stu-wang'
```

完整、带时间线与断言的剧本见 `examples/exam_flow.py`（直接跑会演示：资格拒绝、
层级补位、幂等确认、取消释放、TTL 过期、复评失格撤销、重新报名、重启续办）。

---

## 交卷对账与送评交接（补传 → 对账 → 交接单 → 签收/退回）

实操考试结束后，教务要把现场纸质答卷按批交给评分组。监考端和收卷扫描端可能
离线，记录会晚到、重传或更正。交接模块在 `app/handover.py`，随排考轮次一起
持久化，样例在 `examples/handover_flow.py`，测试在 `tests/test_handover.py`
（35 个用例，含并发、重启与真实 socket 的 HTTP 端到端）。

开轮时通过 `handover_staff` 指定本轮三名工作人员（沿用现有 staff 账号，且必须
互不相同）：

```json
"handover_staff": {
  "monitor_uploader": "rev-a",     // 监考上传员
  "collection_uploader": "rev-b",  // 收卷上传员
  "grading_receiver": "lead-c"     // 评分组接收人
}
```

### 规则与实现对照

1. **来源记录**：每条记录以 `(本轮考位确认号, 来源, 来源内递增修订号)` 标识。
   `monitor` 记 `checked_in_at` 或 `absent:true`；`collection` 记
   `barcode + collected_at`，或用 `status:"retracted"` 撤销。上传按批原子生效：
   只有 `monitor_uploader` 能传监考来源、`collection_uploader` 能传收卷来源。
2. **只收已结束的考位**：确认记录必须是 `confirmed`/`finished`，且场次结束时刻
   已到。未知确认号、别的轮次、已取消/撤销的确认号都拒收。
3. **整批退回**：任一行无效（缺时间、缺条码、考位不可用……）或同一修订号内容
   冲突，整批 `409 record_batch_rejected`，库里不留半批。**已接受的修订可原样
   重传**：返回 `duplicates`（幂等，不新增记录）；内容不同则冲突。
4. **旧修订迟到**：任何修订都留档；每个来源以**最高修订号**为现行记录
   （`handover.current_records`）。
5. **逐人对账** `GET /exam/rounds/{rid}/reconciliation`：每个确认号给出
   `ready`、采用的 `basis`（监考/收卷各是哪条记录、第几修订）与阻塞原因。
   可送评要求：有签到与收卷；两者时间都落在场次 `[start_at, end_at]` 内
   （含起止时刻）；签到不晚于收卷；收卷未撤销；监考非缺席。
6. **条码冲突**：同轮多个确认号的**现行收卷记录**出现同一条码时，涉及的卷
   **全部**阻塞（`barcode_conflict`），即使其中一人缺签到。更正后自动恢复。
7. **交接单** `POST /exam/rounds/{rid}/handovers`：教务按对账结果选若干答卷和
   依据（`basis: {monitor: 修订/记录id, collection: ...}`，省略则取现行修订）
   发起。整批必须仍可送评、依据仍有效，才生成一张 `HANDOVER-*` 单，并占用这些
   确认号与条码（对账显示 `confirmation_in_handover` / `barcode_in_handover`，
   其他单再用同一确认号/条码返回 `409 handover_conflict`）。
8. **冻结内容**：交接单固定交接时的学员、考位（工位/考官/起止）、条码和两份
   依据（记录 id + 修订号 + 时间）。
9. **签收前差异 → 待撤回**：任何一卷的现行来源修订被替换，或其条码因其他确认号
   的现行收卷记录而发生冲突，整单转 `pending_withdraw` 并拒绝签收。该状态是
   **粘滞**的：后来更正恢复也不自动恢复，必须教务撤回后重新交接。
10. **签收** `POST /exam/handovers/{hid}/sign`：只有本轮 `grading_receiver` 能
    整单签收，生成回执 `RND-xxxx-HAND-xxxx-R1`。**签收重试返回原回执**
    （`created:false`）。
11. **签收后差异 → 待核查**：签收后出现同类差异时，保留原回执并标记
    `check_required`/`check_reasons`，重试签收仍返回原回执；直到教务
    `POST .../return` 登记整单退回，占用才释放、才能重新办理。
12. **撤回与退回**：教务 `POST .../withdraw` 撤回未签收单（幂等）释放占用；
    已签收单只能 `POST .../return` 登记退回（幂等），回执原样保留。
    两者都结束后才允许用同一确认号重新发起。
13. **请求号幂等**：发起交接必须给 `request_id`。同一轮同一请求号**原样重传
    返回原单**（`created:false`，即使这些答卷已被该单占用）；内容不同返回
    `409 request_conflict`。原单撤回/退回后，同一请求号可以重新发起。
14. **并发与持久化**：上传、对账、交接、签收、撤回、退回都在 `repo.lock` 内
    整体生效；来源记录、上传批次、交接单与新增 id 序列一并落盘，重启后未完
    交接、重传与退回都可继续（`tests/test_handover.py` 覆盖）。

### 交接 HTTP 接口

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/exam/rounds/{rid}/records` | 本轮上传员 | 批量补传 `{"source":"monitor|collection","records":[...]}` |
| GET | `/exam/rounds/{rid}/records` | 本轮上传员 / 教务 | 上传员只看到自己负责的来源；教务看全部 |
| GET | `/exam/rounds/{rid}/reconciliation` | 教务 | 逐确认号对账：能否送评、采用修订、阻塞原因 |
| POST | `/exam/rounds/{rid}/handovers` | 教务 | 发起交接 `{"request_id","items":[{"confirmation","basis"}]}` |
| GET | `/exam/handovers` | 教务 | 交接单列表与状态计数 |
| GET | `/exam/handovers/{hid}` | 教务 / 本轮接收人 | 单张交接单（含冻结内容与差异标记） |
| POST | `/exam/handovers/{hid}/sign` | 本轮接收人 | 整单签收；重试返回原回执 |
| POST | `/exam/handovers/{hid}/withdraw` | 教务 | 撤回未签收单，释放占用（幂等） |
| POST | `/exam/handovers/{hid}/return` | 教务 | 登记整单退回，释放占用并保留回执（幂等） |
| GET | `/exam/my/handovers` | 评分组接收人 | 与自己有关的交接单 |

### 一段可复制的交接 curl

`examples/handover_flow.py --serve` 会种一轮**已结束**的交卷演示轮（`RND-0002`），
可直接体验：

```bash
# 教务对账：lin 可送评；wang/chen 同条码冲突；zhao 缺签到；wu 签到晚于收卷
curl -s -H 'Authorization: Bearer tok-course' \
  localhost:8000/exam/rounds/RND-0002/reconciliation

# 上传员核对自己负责的来源（监考 / 收卷）
curl -s -H 'Authorization: Bearer tok-rev-a' \
  localhost:8000/exam/rounds/RND-0002/records
curl -s -H 'Authorization: Bearer tok-rev-b' \
  localhost:8000/exam/rounds/RND-0002/records

# 教务按对账结果发起交接（依据省略即取现行修订）
curl -s -X POST localhost:8000/exam/rounds/RND-0002/handovers \
  -H 'Authorization: Bearer tok-course' -H 'Content-Type: application/json' \
  -d '{"request_id":"REQ-001","items":[{"confirmation":"CFM-0003"}]}'

# 评分组接收人查看与自己有关的交接单并整单签收
curl -s -H 'Authorization: Bearer tok-lead-c' localhost:8000/exam/my/handovers
curl -s -X POST localhost:8000/exam/handovers/HAND-0001/sign \
  -H 'Authorization: Bearer tok-lead-c' -d '{}'

# 撤回未签收单 / 登记整单退回（教务）
curl -s -X POST localhost:8000/exam/handovers/HAND-0001/withdraw \
  -H 'Authorization: Bearer tok-course' -d '{"reason":"依据变更"}'
curl -s -X POST localhost:8000/exam/handovers/HAND-0001/return \
  -H 'Authorization: Bearer tok-course' -d '{"reason":"材料不全"}'
```

完整剧本见 `examples/handover_flow.py`（幂等重传、同修订冲突整批退回、条码冲突、
交接冻结与占用、请求号幂等、签收前替换→待撤回、签收后差异→待核查、重启续办）。

---

## 实操报考资格证明（申请签发 → 核验台登记 → 证号核验 → 失效办理）

培训方向学员出具可对外查询的实操报考资格证明。校内继续用本服务管理成绩与复评；
外部**核验台是另一个可独立重启的 HTTP 进程、持有独立数据文件**，校内服务停机时
公众仍可按证号核验。实现位于 `app/cert.py`（校内签发/发件箱）、
`app/console.py` + `app/console_server.py`（核验台账与 HTTP）、
`app/cert_demo.py`（演示轮播种），剧本在 `examples/cert_flow.py`，
测试在 `tests/test_cert.py`（20 个用例，含双真实 socket、故障丢响应、
双端快照重启与子进程跑通示例剧本）。

### 一键运行可运行示例

```bash
python3 examples/cert_flow.py            # 默认 校内 8200 / 核验台 8201，临时数据目录
# 自动：起两个进程 → 签发 CERT-0001 并查询 → 开复评（分数不变）致失效 →
#       重新申请 CERT-0002 → 故障注入丢一条登记响应 → 杀核验台/校内服务并各自重启
#       → 重试幂等收敛 3 条待办 → 乱序/旧消息防御 → 校内停机后核验台独立查询
# 退出码 0 且打印“全部断言通过”（82 项 [OK]）。
python3 examples/cert_flow.py --keep    # 演完保留两个进程与数据目录，可继续 curl
```

手动起两个进程（各自数据，可分别 `Ctrl-C` 后用同一命令重启续办）：

```bash
# 终端 A：校内服务（载入资格证明演示轮：stu-wang / stu-lin / stu-zhao 已发布达标成绩）
python3 -m app.server --cert-demo --port 8200 \
  --state /tmp/cert-school.json --reset \
  --verify-url http://127.0.0.1:8201 --console-token tok-console-ingest

# 终端 B：外部核验台（独立账本）
python3 -m app.console_server --port 8201 \
  --state /tmp/cert-console.json --reset --ingest-token tok-console-ingest
```

### 规则与实现对照

1. **以轮次+学员为单位申请**：课程组 `POST /certs/applications` 必须给
   `request_id / round_id / student_id`。受理时直接复用排考口径
   `exam.evaluate_entry`（当前未被替代的已发布成绩 + 无进行中复评 + 达标线），
   不另造资格规则；不达标 → `409 not_eligible` 并带回每题明细。
2. **固定受理依据**：受理瞬间把每名必需题项当前通过的已发布结果逐条冻结进证明
   （`FrozenBasis`：submission/page/item、分数线、`result_id`、分数、满分、
   发布版本与时间），之后失效联动只认这些结果 id；看板与学员视图可查冻结明细。
3. **申请号幂等与冲突**：同一 `request_id` 且内容（轮次+学员）一致，重发返回
   同一张证明（HTTP 200 `created:false`，追加 `application_replayed` 事件）；
   同号改内容 → `409 request_conflict`。
4. **同轮同生唯一受理**：同一 `(round, student)` 已存在 `invalid_reason` 为空
   的受理记录（哪怕登记还在途）时，另一申请号 → `409 cert_exists`。
5. **证号先分配、交付看确认**：受理即发 `CERT-####`（序号随快照持久化，重启不回退），
   但学员 `GET /certs/my` 在核验台确认登记前返回 `cert_no:null / delivered:false`；
   只有收到核验台登记确认（`register_confirmed`）后才交付证号。
6. **公众最小投影**：核验台 `GET /v1/certs/{cert_no}` 无需令牌，只返回
   `{cert_no, status: valid|invalid, round:{id,title}, issued_at}`；
   不含学员 id、姓名、分数、结果、题页或任何账号信息。核验台进程根本不加载
   成绩/点评模块，只读自己的账本。未知证号 → `404 cert_not_found`。
7. **依据变动强制失效**：成绩发布/开复评/复评决定三个落库点在原有
   `_exam_reconcile` 钩子内追加 `cert.reconcile_basis`（同一把仓储锁）：
   冻结依据对应的结果出现 open 复评工单（`recheck_opened`）或被新结果替代
   （`result_superseded`），证明立即转 `invalid_pending`、记录失效事由与命中明细，
   并生成**一条**失效消息。即使复评后分数不变、即使此刻登记响应尚未收到，也照样
   办理；复评维持原分后重新达标可申请新证，旧证号永久保留可查。
8. **两端各记已确认状态 + 可靠发件箱**：校内 `CertState.outbox` 是 FIFO 持久消息
   （`MSG-####` 即幂等消息号，消息体随校内 JSON 快照落盘）；`POST /certs/sync`
   （或可选 `--cert-sync-interval` 后台线程）按序投递，传输失败/非 2xx 停在第一条
   并保留 `pending`、记录 `attempts/last_error`，下次原样重发。核验台对每条消息按
   `message_id` 去重并保存首次响应（响应丢失后重试拿到同一结果），证号级再去重。
9. **乱序与旧消息防御（核验台权威）**：核验台为每个 `(round,student)` 维护单调
   `subject_seq`：① 已 `invalid` 的证，其登记（含换消息号的重试）绝不复活，只回当前
   状态；② 序号更旧的早先签发迟到且同主体已有更新证 → `409 stale_registration`，
   不能顶掉较新有效证；③ 更新登记到达时旧证在本台仍 valid →
   `409 prior_cert_still_valid`，要求先送达失效；④ 失效先到则记 tombstone，登记落地
   即 born-invalid；⑤ 失效粘滞且幂等。收敛后每主体至多一张 valid
   （`ConsoleLedger.consistency_check` 与测试覆盖）。
10. **停机窗口的校内可用性与待办可视**：核验台不可用时，校内成绩/复评开关、证明
    受理全部照常（写校内快照）；课程组 `GET /certs/board` 看到计数、每条 pending
    消息的 `awaiting`（`console_registration_confirmation` /
    `console_invalidation_confirmation`）、尝试次数与最后错误，以及每张证的阶段、
    冻结依据和事件时间线。通信恢复后一次 sync 按 FIFO 排空；两端一致前待办不消失。
11. **独立重启续办**：校内状态在 `data/state.json`（沿用整仓快照，含 certs/outbox/
    序列）；核验台状态在自己的 JSON 账本（原子写）。两端分别杀进程、用同一数据文件
    重启后，证号、历史、pending 消息与核验台已确认状态都在；重试/续办最终完成
    当前应登记或失效的事项（`RestartContinuationTest` 与示例剧本第 5 幕覆盖
    “一端已写入、另一端没收到回应”的完整路径）。
12. **权限隔离**：申请/看板/同步/明细仅 `course`/`mock`；`GET /certs/my` 仅
    `student` 且只返回本人记录；核验台写入与账本/故障接口用独立接入令牌
    （`--ingest-token` / `CERT_CONSOLE_TOKEN`，默认 `tok-console-ingest`），
    公众查询无需令牌。

### 校内服务新增 HTTP 接口（`Authorization: Bearer <校内令牌>`）

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/certs/applications` | course/mock | 申请签发 `{request_id, round_id, student_id}`；同号同内容返回原证（200 created:false），改内容 409，重复主体 409，不达标 409 |
| GET | `/certs/board` | course/mock | 全部证明、阶段计数、pending 待办（含 awaiting/attempts/last_error）、全量发件箱（含消息体） |
| POST | `/certs/sync` | course/mock | 投递发件箱一轮；返回 `{processed, failed, pending}`；传输失败不抛 5xx，保留待办 |
| POST | `/certs/reconcile` | course/mock | 手动扫描冻结依据并登记失效（成绩钩子已自动调用） |
| GET | `/certs/my` | student | 本人全部办理结果；登记确认前 `cert_no=null` |
| GET | `/certs/{cert_no}` | course/mock | 单张证明完整明细（冻结依据、资格快照、事件、消息号） |

### 核验台 HTTP 接口（独立进程，默认 8201）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/v1/health` | 公开 | 健康检查与已登记证数 |
| GET | `/v1/certs/{cert_no}` | 公开 | 公众核验：仅 `cert_no/status/round/issued_at` |
| POST | `/v1/registrations` | 接入令牌 | 登记证明（消息号幂等；顺序守卫；失效证不复活） |
| POST | `/v1/invalidations` | 接入令牌 | 登记失效（幂等粘滞；可先于登记留 tombstone） |
| GET | `/v1/ledger` | 接入令牌 | 完整账本与按主体分组的序号/状态（联调运维） |
| POST | `/v1/_fault` | 接入令牌 | 演示/测试故障：`{"drop_responses":N}` 让接下来 N 条写入落盘后丢响应；`{"clear":true}` 清除 |

### 一段可复制的 curl（先按上面双进程起好）

```bash
H='-H Content-Type:application/json'
A='-H Authorization:Bearer\ tok-course'
S='-H Authorization:Bearer\ tok-stu-wang'
V='-H Authorization:Bearer\ tok-console-ingest'

# 课程组申请王同学的证明（演示轮 id 见 GET /exam/rounds，通常 RND-0001）
curl -s -X POST localhost:8200/certs/applications $H $A -d '{
  "request_id":"CERTREQ-WANG-001", "round_id":"RND-0001", "student_id":"stu-wang"}'
# -> 201，cert.cert_no = CERT-0001，stage=register_pending（此时学员还看不到证号）

curl -s -X POST localhost:8200/certs/sync $H $A -d '{}'     # 投递登记并确认
curl -s localhost:8200/certs/my $S                          # 王同学拿到 CERT-0001 / valid
curl -s localhost:8201/v1/certs/CERT-0001                   # 公众核验（无需令牌）
# -> {"cert_no":"CERT-0001","status":"valid",
#     "round":{"id":"RND-0001","title":"2026 秋 · 建筑设计实操资格证明演示轮"},
#     "issued_at":"2026-12-02T11:28:27+00:00"}

# 王同学题页更正 -> 课程组开复评（现有成绩接口，钩子自动把 CERT-0001 置 invalid_pending）
curl -s -X POST localhost:8200/submissions/SUB-0001/pages/PG-0001/revisions $H \
  -H 'Authorization: Bearer tok-stu-wang' -d '{...}'
curl -s -X POST localhost:8200/submissions/SUB-0001/rechecks $H $A -d '{"page":"PG-0001"}'
curl -s localhost:8200/certs/board $A                        # 看待办：CERT-0001 invalidate pending
curl -s -X POST localhost:8200/certs/sync $H $A -d '{}'     # 失效送达核验台
curl -s localhost:8201/v1/certs/CERT-0001                   # -> status invalid（证号仍可查）

# 复评维持原分关闭后，重新申请 -> CERT-0002；旧号 CERT-0001 保留，同主体仅 CERT-0002 valid
curl -s -X POST localhost:8200/certs/applications $H $A -d '{
  "request_id":"CERTREQ-WANG-002", "round_id":"RND-0001", "student_id":"stu-wang"}'
curl -s -X POST localhost:8200/certs/sync $H $A -d '{}'
curl -s localhost:8201/v1/certs/CERT-0002                   # valid
curl -s localhost:8201/v1/ledger $V                          # 核验台完整账本/主体守卫
```

丢响应续办的人工演练：`curl -X POST localhost:8201/v1/_fault $H $V -d '{"drop_responses":1}'`
后再申请并 sync，首次 sync 的 `failed` 会记录连接中断而核验台已写入；再 sync 一次即靠
消息号幂等确认。杀掉任一进程并用原 `--state` 重启，`POST /certs/sync` 继续排空待办。

---

## 规则与实现对照

### 1. 公式身份：稳定 id，显示名只是别名

* 公式由 `Formula.id` 认身份（`fx_<提交号>_<序号>`）。`F1`、`F2` 是 `display`，
  换名不换身份。
* **同一规范化文字在同一提交里只能有一个公式**。想表达“面积口径不同”，必须登记
  另一个正文，得到一个**不同 id**；无法把“长得一样”的文字认领成同一个公式。
* 同一公式可以被任意多张题页、同一题页的任意多处引用。

### 2. 文字片段身份：码点定位 + 文字+出现序号

* 所有位置都是 **Unicode 码点**下标（`[start, end)` 左闭右开），不是 UTF-8 字节，
  也不是 UTF-16 码元。`app.identity.codepoint_slice` 显式做边界检查。
* 片段身份 = `规范化文字 + 该文字在文档中第几次出现`。**位置不参与身份**：
  学员在别处插入字符导致位置漂移，片段仍是同一片段（`test_position_drift_keeps_span_identity`）。
* 规范化只折叠排印差异（NFKC + 空白 + 首尾），不做大小写折叠（公式大小写有别）。

### 3. 评分：绑定版本，锚点必须在该版本上真实存在

`POST /submissions/{sid}/reviews` 必须写明 `page` 与 `version`：

* 只能评**当前最新版本**；目标版本不是最新 → `409 stale_version`。
* 每个扣项必须有 `points`、`reason`、以及**落在该版本正文里的**位置片段；
  扣项合计不得超过 `满分 − 得分`。
* 评分自身还带 `basis`（评分员明确看过并用作依据的文字片段）。服务端把这些
  **依据锚点**（basis + 扣项位置 + 题项要求锚点）一起记下，后续判定是否冻结时只用它们。

### 4. 更正的影响：逐项判定，不碰依据不影响

判定的对象是“评阅版 → 目标版”的逐字符差异（`difflib` 的 opcodes），对每道题项
各自计算：

| 情形 | 结果 |
|---|---|
| 改动与本题依据／题项要求**不相交** | 评分**继续有效**，可支撑新版本发布 |
| 改动落在依据片段**内部** | 本题**冻结**（`text_change`） |
| 只在依据片段**两端**插入 | 不算碰到该文字，继续有效 |
| 本题范围内引用的公式被改指到另一个 id | 本题**冻结**（`citation_touched`） |
| 本题范围内引用的公式被删除 | 本题**冻结**（`citation_removed`） |
| 本题范围内引用的公式修订版号变化 | 本题**冻结**（`formula_revision`） |

“本题范围”由题项声明的 `region`（本题正文，可跨段）界定；未声明时退化为
“从本题锚点到同段下一题锚点”。这样**同一公式在别题里的引用被改动，不会误伤本题**
（`test_retarget_one_item_freezes_only_that_item`、`test_other_pages_citation_does_not_freeze`）。

逐项判定意味着：一次更正可以让题 1 的评分继续有效、同时冻结题 2 的评分
（`status_v3` 样例）。冻结的评分**不会被算作任何发布支撑**。

### 5. 发布闸门：每项都要有支撑

`POST /submissions/{sid}/publications` 是**批量、原子**的：先为所有题项算出支撑，
任何一项不达标就整批拒绝，库里不会留下半套成绩（`test_batch_is_all_or_nothing`）。

每道题的支撑必须是下列之一：

1. **两名不同评阅员**在该版本上仍有效的评分，且**分数一致** → `double`；
2. 一份**经第三人裁决**的评分 → `adjudicated_single` / `adjudicated_conflict`。

细节：

* 同一评阅员提交多份，按“一份”计（`_distinct_by_reviewer`）。
* 两人分数不一致**不会**被私自取平均，必须裁决（`test_disagreement_requires_adjudication`）。
* 裁决绑定 `(题项, 版本)`。绑在 v1 的裁决**不能**支撑 v2 的发布
  （`stale_adjudication`）。
* 冻结的评分、或指定了不可用的评分 → 拒绝（`review_not_valid`）。
* 已发布过某一版本的题项，不能靠再次发布覆盖；只能走定向复评（`requires_recheck`）。

### 6. 发布后的改动：定向复评，不改历史

* 题页出新版本后，`POST /submissions/{sid}/rechecks` 为**已发布且版本已过期**的题项
  开工单，并在工单里冻结“当时用了哪几份评分、各自现在是否仍有效”。
* `POST .../rechecks/{cid}/decision` 关闭工单，要求：
  * **明确写出材料版本** `materials: {page_id: version}`；不能引用别的题页或不存在版本；
  * 新结果本身也要有支撑：**两名不同评阅员在该材料版本上仍有效的评分**，
    或**一份绑定该材料版本的裁决**（`recheck_unsupported`）。
  * 裁决版本与材料版本不一致 → `stale_adjudication`。
* 旧结果是不可变的历史记录：新结果用 `supersedes` 指向它，它自己被标 `superseded_by`，
  **分数、版本、发布时间都不改**（`test_recheck_old_result_kept_and_new_supersedes`）。

### 7. 可见性：评阅原文只给模拟账号

* `GET /submissions/{sid}/pages/{pid}/review-text`：`reviewer` / `lead` / `course` /
  `mock` 可看；学员 403。
* `GET /public/submissions/{sid}`：只返回**发布成绩**（分数、满分、发布版本、支撑类型
  的内部值不外露）与**复评状态**（`current` / `recheck_open` / `superseded`）。
  不返回评阅原文、评阅员 id、扣项理由、依据文字、评分 id
  （`test_public_view_hides_review_text_and_reviewer`）。

---

## HTTP 接口

鉴权：`Authorization: Bearer <token>`。演示数据里的令牌见下。

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/submissions` | student | 新建提交 |
| GET | `/submissions/{sid}` | owner/staff | 学员视角的提交概览 |
| POST | `/submissions/{sid}/formulas` | student | 登记公式 |
| POST | `/submissions/{sid}/formulas/{fid}/revisions` | student | 公式正文修订（id 不变） |
| POST | `/submissions/{sid}/pages` | student | 提交题页 v1 |
| POST | `/submissions/{sid}/pages/{pid}/revisions` | student | 更正题页（新版本） |
| POST | `/submissions/{sid}/reviews` | reviewer/lead | 按版本评分 |
| GET | `/submissions/{sid}/pages/{pid}/items/{item}/status` | staff | 各评分在目标版本上的有效性 |
| POST | `/submissions/{sid}/adjudications` | lead | 第三人裁决 |
| POST | `/submissions/{sid}/publications` | course | 批量发布 |
| POST | `/submissions/{sid}/rechecks` | course | 开定向复评 |
| POST | `/submissions/{sid}/rechecks/{cid}/decision` | course | 关闭复评并出新结果 |
| GET | `/submissions/{sid}/pages/{pid}/review-text` | staff | 评阅原文 |
| GET | `/public/submissions/{sid}` | 任意登录用户 | 公众视图 |

演示令牌：`tok-stu-lin`、`tok-rev-a`、`tok-rev-b`、`tok-lead-c`、`tok-course`、`tok-mock-audit`。

### 一次完整的 curl

```bash
H='-H Content-Type:application/json'
A='-H Authorization:Bearer\ tok-stu-lin'

# 1. 学员建提交、登记公式
curl -s -X POST localhost:8000/submissions -H 'Authorization: Bearer tok-stu-lin' \
  -H 'Content-Type: application/json' -d '{"title":"作业点评"}'
# -> {"submission":"SUB-0002", ...}

curl -s -X POST localhost:8000/submissions/SUB-0002/formulas \
  -H 'Authorization: Bearer tok-stu-lin' -H 'Content-Type: application/json' \
  -d '{"text":"FAR_eff = FAR_base * (1 - k_area)","display":"F1"}'

# 2. 提交题页（两道题共用 F1）
curl -s -X POST localhost:8000/submissions/SUB-0002/pages \
  -H 'Authorization: Bearer tok-stu-lin' -H 'Content-Type: application/json' -d '{
  "title":"容积率题页",
  "text":"第 1 问 请说明 FAR_eff = FAR_base * (1 - k_area) 的适用条件。\n第 2 问 请用同一公式 FAR_eff = FAR_base * (1 - k_area) 估算上限。",
  "citations":[{"formula":"<FID>","quote":"FAR_eff = FAR_base * (1 - k_area)","occurrence":0},
               {"formula":"<FID>","quote":"FAR_eff = FAR_base * (1 - k_area)","occurrence":1}],
  "items":[{"id":"q1","max_score":10,"quote":"请说明","region":"第 1 问 请说明 FAR_eff = FAR_base * (1 - k_area) 的适用条件。"},
           {"id":"q2","max_score":10,"quote":"估算上限","region":"第 2 问 请用同一公式 FAR_eff = FAR_base * (1 - k_area) 估算上限。"}]
}'

# 3. 两名评阅员各自评分（省略；见 examples/demo_flow.py）
# 4. 课程组发布
curl -s -X POST localhost:8000/submissions/SUB-0002/publications \
  -H 'Authorization: Bearer tok-course' -H 'Content-Type: application/json' \
  -d '{"items":[{"page":"<PID>"}]}'

# 5. 公众视图
curl -s localhost:8000/public/submissions/SUB-0002 \
  -H 'Authorization: Bearer tok-stu-lin'
```

完整、可复制的请求序列见 `examples/demo_flow.py`（直接调用服务层）与
`tests/test_rules.py::HTTPTest`（真实 socket）。

---

## 代码结构

```
app/
  identity.py    码点定位、规范化、稳定身份、区间相交
  validity.py    版本差异、依据锚定、逐项冻结判定
  grading.py     评分、裁决、发布闸门、定向复评、公开/评阅视图；成绩变更后触发排考对账与证明失效
  submissions.py 提交、公式、题页与版本
  exam.py        实操轮次：建轮校验、资格口径、报名、层级补位匹配、通知/确认、
                 取消、时间清理、资格对账、看板与学员视图
  handover.py    交卷对账与送评交接：来源修订、上传批次、逐人对账、交接单冻结/
                 占用、待撤回/待核查、签收、撤回、退回、请求号幂等
  cert.py        资格证明（校内侧）：轮次+学员受理、申请号幂等/主体唯一、依据冻结、
                 复评/替代联动失效、MSG 发件箱 FIFO 与重试泵、课程看板/学员视图
  console.py     外部核验台账本：证号登记/失效、消息号幂等、subject_seq 顺序守卫、
                 失效粘滞/tombstone、公众白名单投影、独立 JSON 快照
  console_server.py  核验台独立 HTTP 进程（/v1/certs 公开查询、/v1/registrations
                 与 /v1/invalidations 接入、/v1/ledger、/v1/_fault 丢响应故障开关）
  cert_demo.py   资格证明演示轮：wang/lin/zhao 三名已发布达标成绩学员与剧本常量
  persistence.py 整仓 JSON 快照（类型标签编解码、原子写、重启恢复、序列计数器；含 certs/outbox）
  exam_demo.py   多学员已发布成绩 + 演示轮次（含已结束的交卷演示轮）播种
  store.py       仓储与领域对象（含 state_path/clock 挂钩、repo.exam、repo.certs）
  api.py         校内服务路由、鉴权、错误映射（http.server）；每个请求后落快照
  demo.py        点评完整演示场景（也被测试用作夹具）
  server.py      校内服务启动入口（--demo/--exam-demo/--cert-demo/--state/--no-state/
                 --reset/--verify-url/--console-token/--cert-sync-interval）
examples/demo_flow.py      点评完整场景
examples/exam_flow.py      排考全流程剧本（含重启续办）与 --serve HTTP 样例
examples/handover_flow.py  交卷对账/送评交接剧本（含重启续办）与 --serve HTTP 样例
examples/cert_flow.py      资格证明两进程端到端剧本（自动拉起/重启校内服务与核验台、
                           丢响应故障、82 项断言；--keep/--workdir/端口参数）
tests/test_rules.py        点评 47 个用例
tests/test_exam.py         排考 51 个用例（算法对拍、HTTP、并发、重启）
tests/test_handover.py     交接 35 个用例（整批退回、条码冲突、幂等、并发、重启、HTTP）
tests/test_cert.py         资格证明 20 个用例（服务规则、台账守卫、双 HTTP、丢响应重试、
                           双端快照重启、子进程跑通 cert_flow.py）
```

## 已知边界与取舍

* **持久化为 JSON 快照**：默认 `data/state.json`，每个 HTTP 请求在仓储锁内原子写一次；
  重启即从快照恢复全部点评与排考记录。它适合单进程内网演示与联调；多进程/多副本
  部署需要换成带事务的数据库仓储（`Repository` 的领域接口与 `persistence.py` 的
  编解码可作为迁移参照）。
* **服务为单进程 `ThreadingHTTPServer`**：所有请求经同一把 `RLock` 串行处理，
  因此并行确认/补位/成绩操作结果一致、确认天然幂等；无 TLS、无限流。
* **“依据”完全依赖评阅员显式给出的片段**（basis 与扣项位置）。系统不去猜测
  评阅员“其实看过”哪些字。没有把某段话写进依据，就不会因为它被改而冻结评分。
* **纯插入**只有落在依据片段**内部**才冻结；贴在两端不算碰到这段文字
  （`test_insertion_at_span_edge_does_not_freeze`）。这是有意选择，宁可少冻结不可错冻结。
* **同一评阅员的多份评分取最新一份**计入支撑，其余留档。
* 复评的支撑校验只认“在工单记录的材料版本上仍有效”的评分与绑定该版本的裁决；
  若之后又改回原文字，也不自动复活工单开单时已判冻结的评分。
* 排考时间判定使用带时区的 ISO 时钟；测试可在 `repo.clock` 注入固定时钟，
  生产使用真实 UTC。TTL 与场次开考/结束按同一时钟判定，重启不改变通知终态。
* **交卷对账只认“现行修订”**：每个 `(确认号, 来源)` 取最高修订号，旧修订仅留档；
  因此晚到的旧修订不会改变送评资格，也不会让已交接的单“回溯性失效”。
* **待撤回是粘滞状态**：签收前出现依据替换/条码冲突后，即便更正回原样也不自动
  恢复，必须教务撤回并重新发起——这样签收时的依据一定与交接时一致。
  签收后的同类差异不改变状态，只标记 `check_required` 并保留原回执。
* **条码冲突按轮次全局判定**：同一轮里两个确认号现行收卷用同一条码，两者都阻塞；
  更正任一方的收卷修订即可解除。交接单占用条码期间，其他确认号不能使用该条码送评。
* HTTP 层是单进程 `ThreadingHTTPServer`，无 TLS、无限流，仅供演示与内网联调。
* **资格证明的跨进程协同是“持久发件箱 + 幂等消息 + 核验台顺序守卫”**：校内侧消息
  按 `MSG` 序号 FIFO 投递，`POST /certs/sync` 一轮遇到传输错误或 4xx 即停在第一条
  保留待办（也可用 `--cert-sync-interval` 开后台泵）；核验台只认自己账本里已确认的
  状态。演示用的 `/v1/_fault` 丢响应开关仅由接入令牌保护，**生产部署必须移除或加
  更强鉴权**；默认令牌 `tok-console-ingest` 与校内演示令牌一样只适用于本机演示。
* **核验台不持有也不访问成绩/账号数据**：登记报文里带内部 `student_id` 仅用于
  `(轮次,学员)` 唯一性与顺序守卫，公众投影严格白名单不外露；核验台进程不导入
  点评/排考模块。真实部署中核验台应是独立库 + 独立鉴权 + 签名/审计，本实现用两个
  独立进程与两份 JSON 快照模拟这一边界。
* 证明失效以“冻结的结果记录是否出现 open 复评工单 / 是否被 `superseded_by`”为准，
  不比较新旧分数——题目明确要求即使分数不变也必须失效；复评关闭并产生替代结果后，
  旧证保持失效，重新满足资格走新申请新证，旧证号永久保留。
