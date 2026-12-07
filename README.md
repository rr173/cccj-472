# 合唱团分声部试录合成后端

本地 HTTP 后端（Python 标准库 + SQLite，无第三方依赖，不做音频处理）。
输入分句音高（允许移调数）与起止拍，管理「发布规则 → 分区批准 → 登记实录 →
后续替补 → 交付」全流程；句间延音/同唱音程约束在全曲范围内保持一致。

## 运行

```bash
python3 choir_server.py --port 8000 --db choir.db
python3 demo.py          # 小样例（自起服务，走完整业务流）
python3 test_choir.py    # 测试（求解取舍 / 版本复用 / 冲突 / 幂等 / 并发全序）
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

错误统一为 `{"error", "message", ...}`；冲突为 `409` 且带 `conflicts` 明细。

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

## 小样例

`python3 demo.py` 演示：发布 v1（s1→s2 延音、s1 与 a1 同唱音程 -3）→ 两声部分区批准
→ 实录 s1（含重复回执）→ 录错 a1 报冲突、弃用重录 → 场记把 s2 改到 5..9 拍发 v2
（s1 实录因延音接口改变弃复用、a1 复用）→ 替补音域 [1,2] 冲突 409 / [0,1] 可行
→ v2 补录 s1 → 交付 `ready: true`。
