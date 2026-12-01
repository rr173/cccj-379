# 建筑设计牌照培训 · 人工点评服务

学员提交题页（多道题可以共用同一份指数公式），评阅员按**实际看到的那一版**打
**码点位置**的分数与扣项；学员可以发更正，更正是否影响已给出的评分由服务端判定；
课程组批量发布时，**每道题**必须有足够支撑；发布后再改题页，只开**定向复评**，
不改历史成绩。

零依赖：Python 3.11+ 标准库。测试与样例都可直接运行。

```bash
python3 -m unittest discover -s tests -v     # 44 个用例
python3 examples/demo_flow.py                # 完整场景，打印每一步
python3 -m app.server --demo --port 8000     # 载入演示数据并起 HTTP 服务
```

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
  identity.py   码点定位、规范化、稳定身份、区间相交
  validity.py   版本差异、依据锚定、逐项冻结判定
  grading.py    评分、裁决、发布闸门、定向复评、公开/评阅视图
  submissions.py 提交、公式、题页与版本
  store.py      内存仓储与领域对象
  api.py        路由、鉴权、错误映射（http.server）
  demo.py       完整演示场景（也被测试用作夹具）
examples/demo_flow.py
tests/test_rules.py
```

## 已知边界与取舍

* **存储为内存**：进程重启即清空；接生产需要一个仓储实现替换 `Repository`，
  并对发布加持久化事务。
* **“依据”完全依赖评阅员显式给出的片段**（basis 与扣项位置）。系统不去猜测
  评阅员“其实看过”哪些字。没有把某段话写进依据，就不会因为它被改而冻结评分。
* **纯插入**只有落在依据片段**内部**才冻结；贴在两端不算碰到这段文字
  （`test_insertion_at_span_edge_does_not_freeze`）。这是有意选择，宁可少冻结不可错冻结。
* **同一评阅员的多份评分取最新一份**计入支撑，其余留档。
* 复评的支撑校验只认“在工单记录的材料版本上仍有效”的评分与绑定该版本的裁决；
  若之后又改回原文字，也不自动复活工单开单时已判冻结的评分。
* HTTP 层是单进程 `ThreadingHTTPServer`，无 TLS、无限流，仅供演示与内网联调。
