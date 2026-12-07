# 合唱团分声部试录合成后端

本地 HTTP 后端（Python 标准库 + SQLite，无第三方依赖，不做音频处理）。
输入分句音高（允许移调数）与起止拍，管理「发布规则 → 分区批准 → 登记实录 →
后续替补 → 交付」全流程；句间延音/同唱音程约束在全曲范围内保持一致。

## 运行

```bash
python3 choir_server.py --port 8000 --db choir.db
python3 demo.py          # 小样例（自起服务，走完整业务流）
python3 test_choir.py    # 测试（求解取舍 / 版本复用 / 冲突 / 幂等 / 并发全序）
python3 demo_cutlist.py  # 剪辑单合稿+签发+领取可复跑示例（21 步自检）
python3 test_cutlist.py  # 剪辑单测试（切分/三方合稿/冲突/重叠/签发幂等/弃用联动/并发/重启）
```

## 数据模型

- **句（phrase）**：`id`、`part`（声部）、`start`/`end`（起止拍）、
  `allowed`（允许移调数，整数半音；也可用 `allowed_range: [lo, hi]`）。
- **约束（constraint）**：`{"a","b","kind","semitones"}`，语义 `t_b - t_a = semitones`。
  - `sustain`（延音）：两句须同一移调（k=0）；
  - `interval`（同唱指定音程）：两句移调相差给定半音。
- **批准（approval）**：指挥分区确认的移调（软偏好，重解时优先保留）。
- **实录（recording）**：录音师登记的实际移调 + 节拍版本，一旦登记即固定，
  任何接口都不会把它改成新版值；录错标 `deprecated` 单独弃用，原记录保留可查。
- **版本（version）**：每次发布规则生成新节拍版本。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/projects` | 建项目 `{project_id?, name?}` |
| POST | `/projects/{pid}/rules` | **发布规则**（新版）：`{phrases, constraints}`；返回实录复用/弃用判定与新方案 |
| GET | `/projects/{pid}/rules?version=N` | 查看规则（默认当前版） |
| POST | `/projects/{pid}/approvals` | **分区批准**：`{region, values?}`；region 支持 `phrase_ids`/`part`/`from_id`/`to_id`；`values` 可显式钉值 |
| GET | `/projects/{pid}/approvals` | 当前批准 |
| POST | `/projects/{pid}/recordings` | **登记实录**：`{phrase_id, transposition, beat_version, receipt_key}`；同一 `receipt_key` 重复登记返回原回执 |
| GET | `/projects/{pid}/recordings` | 实录台账（含已弃用原记录；过滤：`phrase_id`/`version`/`active_only=1`） |
| POST | `/projects/{pid}/recordings/{id}/deprecate` | 录错标弃用（按同一段实录级联到各版复用副本） |
| GET | `/projects/{pid}/receipts` · `/receipts/{key}` | 回执列表 / 单查（重复回执可查） |
| POST | `/projects/{pid}/reassign` | **后续替补**：`{reason, allowed_updates?, part_updates?}`；无可行解时 409 并回滚 |
| GET | `/projects/{pid}/plan` | 当前方案（含冲突） |
| GET | `/projects/{pid}/delivery` | **交付**：`ready` + 逐句移调与来源（recorded/approved/proposed） |
| GET | `/projects/{pid}/ops` | 全序操作日志 |
| POST | `/projects/{pid}/cutlists` | **建剪辑单 + 初稿**：`{cutlist_id?, name?, segments[]}`（片段见下） |
| GET | `/projects/{pid}/cutlists` | 剪辑单列表（当前稿次/片段数/签发数） |
| GET | `/projects/{pid}/cutlists/{cid}` | 剪辑单 + 当前稿完整片段视图（含实时重叠检测、实录弃用状态） |
| GET | `/projects/{pid}/cutlists/{cid}/drafts` | **历次存稿**列表（revision / kind / base_draft_id / 片段数） |
| GET | `/projects/{pid}/cutlists/{cid}/drafts/{did}` | 查某一历史稿（`did` 为 draft_id） |
| POST | `/projects/{pid}/cutlists/{cid}/submit` | **提交一批修改并合稿**：`{base_draft_id?, editor?, submit_key?, changes[]}` |
| POST | `/projects/{pid}/cutlists/{cid}/sign` | **制作人签发当前稿**：`{issue_no?, note?}`；同编号同稿返回原回执 |
| GET | `/projects/{pid}/cutlists/{cid}/issues` | 该剪辑单历史签发记录 |
| GET | `/projects/{pid}/issues/{no}` | 查签发回执（含当时冻结稿快照） |
| GET | `/projects/{pid}/issues/{no}/release` · `/issues/{no}/release` | **播出方凭编号领取**（项目内/仅编号两种入口；实时弃用闸门） |

错误统一为 `{"error", "message", ...}`；冲突为 `409` 且带 `conflicts` 明细。
剪辑单相关错误码：`source_outside_phrase` / `invalid_*`（422）、`recording_not_found` /
`cutlist_not_found` / `draft_not_found` / `issue_not_found`（404）、
`overlapping_changes` / `range_outside_segment` / `wrong_phrase_recording` /
`swap_range_not_covered` / `delete_exclusive`（422）、
`track_overlap`（409，带成片冲突位置）、`merge_conflict`（409，带出发稿片段与拍段）、
`empty_cutlist` / `issue_recordings_deprecated` / `issue_number_reused` /
`issue_number_taken` / `release_blocked`（409）。

## 关键语义

**求解与多解取舍**（相同输入必有相同输出）：句间约束都是 `t_b - t_a = k`，
用带权并查集分组；组内基准被已录句钉死，否则取各句允许集平移后的交集，按
① 保留最多未变的已批准句 → ② 移调绝对值之和最小 → ③ 按句 ID 序字典序最小
（同组全体随基准同步平移，等价于取最小基准）选解。

**冲突报告**（不弃用已录可用句前提下无完整解时给出具体冲突）：
- `recording_mismatch`：同约束组内多条实录推出不同基准（列出各句实录值与所要求基准）；
- `domain_violation`：实录固定的移调使某句无可允许值（列出被迫取值、允许集、造成它的实录）；
- `domain_empty`：约束组内允许集交集为空（列出在哪个句、之前候选基准）；
- `constraint_conflict`：约束链自相矛盾（要求差 k 半音但已推出差 m）。

**节拍版本复用**：发布新版时，已录句仅当其起止拍不变、且涉及的跨句延音接口
（延音链的接缝拍 = a 句结束拍 × b 句开始拍）也不变时才复用到新版（原移调原样保留）；
否则留在旧版可查（`reasons: beats_changed / sustain_interface_changed / phrase_removed`），
新版该句视为未录。弃用按同一段实录（含各版复用副本）级联。

**幂等回执**：`receipt_key` 项目内唯一；重复登记返回首次回执（HTTP 200 + `duplicate: true`），
不产生新记录、不进全序日志；`GET /receipts/{key}` 随时可查。

**并发全序**：所有请求在全局锁内处理，写操作再包 `BEGIN IMMEDIATE` 事务；
每次发布/批准/实录/弃用/替补追加 `ops` 行并取连续 `seq`——并发审批与实录只按
这一完整顺序生效（`test_concurrent_total_order` 用 12 线程并发验证 seq 连续无重号、
重复回执不进日志）。

## 剪辑单：合稿与成片签发

只处理剪辑单（区间与编号），不读写音频；实录仍来自上文的 `recordings` 台账，
弃用仍走 `POST /projects/{pid}/recordings/{id}/deprecate`（按同一段实录根记录级联
各节拍版复用副本）。所有新表在同一个 SQLite 库中，随 `choir_server.py` 启动自动建表。

### 片段与区间

初稿 `segments[]` 按数组顺序编号（`seg_no` 从 1 起），每段：

```json
{"track": "soprano", "recording_id": 7, "src_start": 12, "src_end": 15, "out_start": 40}
```

- `track`：声轨名（1..64 字符）；`recording_id`：`recordings.id`。
- 源拍 `[src_start, src_end)`：整数、**含起不含止**，必须落在该实录登记节拍版本里
  所属句的原节拍区间 `[phrase.start, phrase.end)` 内。
- 成片起拍 `out_start`：非负整数；成片占用与源等长区间
  `[out_start, out_start + (src_end-src_start))`，无需也不接受单独的成片止拍。
- 同一实录可被多个片段独立引用（源区间也可重复）；**同一声轨的成片区间不得重叠**，
  不同声轨允许同拍。重叠判定为半开区间相交，首尾相接合法。
- 草稿可以引用已弃用实录（供剪辑员定位、换掉）；只有签发/领取时才做弃用闸门。
- 全部运算只按区间端点进行，长静音、长片段不逐拍展开。

### 提交改动（submit）

```json
{
  "base_draft_id": 12,            // 出发稿；省略=当前稿
  "editor": "剪辑员甲",           // 可选，记入 ops 日志
  "submit_key": "edit-A-001",     // 可选幂等键（剪辑单内唯一；重放返回原回执 duplicate:true）
  "changes": [
    {"seg_no": 3, "src_start": 12, "src_end": 15, "delete": true},
    {"seg_no": 2, "src_start": 0, "src_end": 4, "out_start": 20},
    {"seg_no": 1, "src_start": 4, "src_end": 8, "recording_id": 9},
    {"seg_no": 1, "src_start": 8, "src_end": 12, "out_start": 60, "recording_id": 10}
  ]
}
```

每条改动按**出发稿的片段编号 + 该稿源拍段**定位，范围必须是该片段源区间的子区间；
同一次提交中对同一片段的多个范围两两不得重叠（相邻可）。每个范围三选一/二组合：

- `delete: true`：删除该区间（不能与移动/换录同用），删除后留下空档；
- `out_start`：把该区间移到指定非负整数成片起拍（区间长度不变）；
- `recording_id`：换录音，必须是**同项目、同一句**的实录，且其原句拍区间
  **覆盖**本次取用拍段 `[src_start, src_end)`；移动与换录可同时给出。

局部修改按改动端点把片段切开：未被改动的段外内容按原线性映射**保持绝对成片位置**
（如原段源 `[10,20)` 在成片 `[0,10)`，改 `[12,15)` 移到 50，则头 `[10,12)` 仍在
成片 `[0,2)`、尾 `[15,20)` 仍在 `[5,10)`）。每次成功提交都生成一份**完整新稿**
（新 `revision` 与 `draft_id`，片段重新编号，谱系列记录切分来源），历史稿全部可查。

### 合稿（旧稿提交与当前稿合并）

`base_draft_id` 等于当前稿时直接应用；否则按三方合稿处理：D0=出发稿、C=当前稿
（含另一位剪辑员已提交的改动，沿片段谱系投影回 D0 坐标）、B=本批改动作用于 D0。

对 D0 每个片段，用双方所有区间端点切出最细源拍原子，逐原子比较**双方最后保留的内容**
（删除即“无内容”），按两个独立维度合并：

- **删除/存在**：双方都删 → 无；一方删、另一方保留或修改 → `merge_conflict`
  （`kind=delete_vs_modify`，带 `base_seg_no` 与 `source_range`）。
- **成片起拍**：仅一方移动 → 取该方；双方移到相同值 → 采纳一次；双方移到不同值 →
  `move_conflict`（带双方 `out_start`）。
- **实录**：仅一方换 → 取该方；双方换到同一录音（按 `root_id` 判定，节拍改版复用的
  不同 `recording_id` 视为同一录音）→ 采纳一次；换到不同录音 → `recording_conflict`。
- 移动与换录是不同维度，可分别取自双方——**一位剪辑员挪过的位置直接用上另一位选中的
  替换实录**（响应 `merge_report.composed_cross_dimension` 列出这种跨方组合）。

任何合稿冲突或合出稿件的同轨重叠（`track_overlap`，`conflicts[].position=[film_start,
film_end]` 与涉及片段）都返回 `409` 且**不写入任何新稿**（事务回滚，当前稿与稿次不变）。
成功响应含 `mode`（`apply`/`merge`）、新 `draft` 与 `merge_report`（各裁决计数与跨维组合）。

### 签发与领取

- `POST .../sign` 只签发**当前稿**。准入条件：至少一个保留片段；无同轨重叠；
  每个片段所用实录当前均未弃用（按同根身份检查，级联弃用的复用副本也算）。
  不满足分别返回 `empty_cutlist` / `track_overlap` / `issue_recordings_deprecated`
  （后者带 `affected_segments`）。
- 请求可带 `issue_no`（签发编号，1..128 字符）；不带则服务端生成 `ISS-<hex>`。
  **编号固定对应签发时那一稿**（`cut_issues.draft_id` + 内容哈希 + 冻结稿快照回执），
  之后的编辑只产生新稿，不改变它。
- 同一 `issue_no` 重送且当前稿仍是被签的那稿 → 返回首次回执（HTTP 200 +
  `duplicate:true`，不新增记录/日志）；同编号对另一稿签发 → `409 issue_number_reused`
  （带绑定稿与当前稿的 draft_id/revision）。编号与其他剪辑单/项目冲突 →
  `409 issue_number_taken`。
- 历史签发记录：`GET .../cutlists/{cid}/issues` 列表、`GET .../issues/{no}` 原始回执。
- 播出方领取：`GET /issues/{issue_no}/release`（或项目内
  `GET /projects/{pid}/issues/{no}/release`）返回冻结剪辑单。领取瞬间实时复核所有所用
  实录：若任一（含节拍改版复用的同根副本）已被弃用，**整份拒绝** `409 release_blocked`
  并列出 `affected_segments`（片段编号、声轨、具体实录号、根录音号、源/成片区间、弃用
  原因）；全部有效才返回 `status:"releasable"` 与片段清单。

### 并发、全序与重启

所有 HTTP 请求仍在全局 `LOCK` 内处理，写操作走 `BEGIN IMMEDIATE` 事务并向 `ops`
追加连续 `seq`（新 kind：`cutlist_create` / `cut_submit` / `cut_sign`）。两位剪辑员
同时从同一出发稿提交时，锁把两次办理排成完整全序：先到者直接成稿，后到者自动走合稿；
合稿冲突与重叠均原子失败。`test_cutlist.py` 用 8 线程验证互不相交改动全部合并、
同段异值移动恰有一个成功一个 409、同编号并发签发只落一条记录；`RestartPersistenceTest`
验证关闭服务、重开同一 SQLite 文件后稿次/签发/领取完整且可继续办理。

## 小样例

`python3 demo.py` 演示：发布 v1（s1→s2 延音、s1 与 a1 同唱音程 -3）→ 两声部分区批准
→ 实录 s1（含重复回执）→ 录错 a1 报冲突、弃用重录 → 场记把 s2 改到 5..9 拍发 v2
（s1 实录因延音接口改变弃复用、a1 复用）→ 替补音域 [1,2] 冲突 409 / [0,1] 可行
→ v2 补录 s1 → 交付 `ready: true`。

`python3 demo_cutlist.py` 演示剪辑单全流程（自起服务、临时库、21 步自检）：
v1/v2/v3 节拍稿与实录（含同句替补、跨版复用同根）→ 初稿 3 片段 → 剪辑员甲移动切分
→ 剪辑员乙同稿换替补实录、三方合稿兼得“新位置 + 替换实录” → 移动冲突 409 与同轨重叠
409（均不落稿）→ 签发 `CUT-ISSUE-001`、同号重送返回原回执 → 领取成功 → 新稿后同号
换签拒绝、新号签发 → 弃用替补实录（级联复用副本）→ 凭旧编号领取整份拒绝并指出受影响
片段 → 历史签发回执仍可查。对应断言见 `test_cutlist.py`（15 个用例）。

最小手工复跑（服务常驻时另开终端）：

```bash
python3 choir_server.py --port 8000 --db choir.db
curl -s -X POST localhost:8000/projects -H 'Content-Type: application/json' \
  -d '{"project_id":"p"}'
# 先按上文 /rules 与 /recordings 准备好实录（假设 recording_id=1 为 s1 的 0..8 句）
curl -s -X POST localhost:8000/projects/p/cutlists -H 'Content-Type: application/json' -d '{
  "cutlist_id":"cl1",
  "segments":[{"track":"soprano","recording_id":1,"src_start":0,"src_end":8,"out_start":0}]}'
curl -s -X POST localhost:8000/projects/p/cutlists/cl1/submit \
  -H 'Content-Type: application/json' \
  -d '{"base_draft_id":1,"changes":[{"seg_no":1,"src_start":0,"src_end":4,"out_start":12}]}'
curl -s -X POST localhost:8000/projects/p/cutlists/cl1/sign \
  -H 'Content-Type: application/json' -d '{"issue_no":"ISS-1"}'
curl -s localhost:8000/issues/ISS-1/release
```
