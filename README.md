# 街道换门牌 · 本地送件后端（Python + FastAPI + SQLite）

街道换门牌后，代收点仍会收到写着**旧门牌**的件：旧号码可能已挂到另一处入口，
原来的收件入口也可能拆成两个。本后端让柜台能够：

- 发布**成批生效、带版本、可基于现行版做乐观校验**的门牌表；
- 入柜时按纸单门牌核出**原实体入口**并冻结候选，沿历次「撤除→接替」关系
  追踪当前去处，自动判断可领 / 多去处 / 缺去处；
- 柜员对多候选或链路缺口做**留痕确认**（候选完整时只能在候选中选）；
- 领件单绑定一名送件员与领取时入口/门牌/版本；签收时严格校验
  **单子有效、扫码入口=领件入口、该入口仍是唯一可送达去处**；
- 入口分拆/合并/撤除后，旧单不能异地签收、不能直接派第二人，
  必须**先按原单登记实物退回，再按新去处重新领取**；
- 所有写操作支持 `operation_id` 幂等重放；并发受理按 SQLite 写事务排成
  可解释的顺序；重启后全部状态可查。

> 文中门牌（如「青梧巷 3 号」）、入口编号（如 `E-QW-07A`）、件号
> （如 `PKG-DEMO-002`）、送件员（阿岭/阿禾）均为**虚构数据**。

---

## 1. 目录结构

```
/workspace
├── app/
│   ├── main.py            # FastAPI 路由；写事务、幂等重放、受理序号 seq
│   ├── db.py              # SQLite schema、每请求连接、初始化（DELIVERY_DB 切换库）
│   ├── domain.py          # 版本校验、接替图追踪、去处判定、发布后在柜件重算
│   ├── schemas.py         # Pydantic 请求模型（所有写请求必带 operation_id）
│   └── serializers.py     # 行 -> API 字典（附带实时 resolution / 签收可签性）
├── scripts/
│   ├── demo.py            # 可复跑剧本（纯标准库 HTTP 客户端）+ --verify 重启核对
│   ├── run_demo.sh        # 一键：重置库 → 启动 → 剧本 → 重启 → 持久化核对
│   └── concurrency_check.py  # 争领竞争 / 同编号并发幂等 / 发布×签收交错
├── tests/
│   └── test_flow.py       # 9 组 unittest，覆盖全部核心规则（TestClient + 临时库）
├── requirements.txt       # fastapi / uvicorn / pydantic
├── requirements-dev.txt    # 测试用 httpx（FastAPI TestClient 依赖）
└── README.md
```

运行期数据库默认在 `data/delivery.db`（可用环境变量 `DELIVERY_DB` 覆盖）。

---

## 2. 安装与启动

要求 Python 3.11+。

```bash
cd /workspace
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install -r requirements-dev.txt   # 仅跑测试需要

# 启动（本地回环）
DELIVERY_DB=data/delivery.db python -m uvicorn app.main:app \
    --host 127.0.0.1 --port 8000
# 或：DELIVERY_DB=data/delivery.db python -m app.main
```

启动后：

- 交互式文档：<http://127.0.0.1:8000/docs>
- 健康检查：`curl -s http://127.0.0.1:8000/health`
- 总览（在柜/在手/待确认/已签收）：`curl -s http://127.0.0.1:8000/api/overview`

---

## 3. 一键可复跑示例（推荐先看这个）

```bash
bash scripts/run_demo.sh
# 若依赖装在某个虚拟环境里：
PYTHON=/path/to/venv/bin/python PORT=8011 bash scripts/run_demo.sh
```

脚本会：

1. 清空并重建 `data/demo.db`，在 `127.0.0.1:8011` 启动后端；
2. 运行 `scripts/demo.py` 完整剧本（**40 项断言**），覆盖：
   - 首版发布、过期基线发布被拒且现行表照旧；
   - 幂等重放 / 同编号改内容被拒；
   - **故事一：旧门牌「青梧巷3号」被 `E-QW-21` 复用**，而先入柜的
     `PKG-DEMO-001` 仍沿冻结的原入口 `E-QW-03 → E-QW-03N` 送到正确新门；
   - 无接替撤除（`E-QW-19`）与注明旧版本查无门牌（`PKG-DEMO-005`）两类缺口；
   - **故事二：已被阿岭领走的 `PKG-DEMO-002` 遇到 `E-QW-07` 一拆二**：
     旧单扫旧码 `sign_destination_changed`、扫新码 `scan_entrance_mismatch`、
     直接派第二人 `package_already_claimed`；随后**原单实物退回 →
     候选外确认被拒 → 候选中确认 `E-QW-07A` → 阿禾重领 → 扫码签收 @v2**；
   - 签收记录保留旧领件单（阿岭 / `E-QW-07` / @v1 / 退回）与新签收单
     （阿禾 / `E-QW-07A` / @v2 / 青梧巷7号）；
3. 杀掉后端，用**同一个 SQLite 文件**重启；
4. 运行 `python scripts/demo.py --verify`（**15 项断言**）核对重启后
   6 件的全部状态与受理事件序列。

单独运行剧本（后端已在任意地址启动时）：

```bash
python scripts/demo.py --base-url http://127.0.0.1:8000
python scripts/demo.py --base-url http://127.0.0.1:8000 --verify
```

并发与受理顺序检查（自动起停独立临时库后端）：

```bash
python scripts/concurrency_check.py --port 8012
```

实测结果：12 线程争领同一件 → 恰好 1 成功、11 个 `package_already_claimed`；
8 线程用同一 `operation_id` 并发领件 → 全部返回首次的同一 `seq` 与领件单；
10 轮「分拆发布 × 旧单签收」交错 → 4 轮签收先提交（成功且 `sign_version`
为旧版）、6 轮发布先提交（签收 409），所有回执都能对应唯一受理顺序。

规则回归测试：

```bash
python -m unittest discover -s tests -v
```

---

## 4. HTTP 调用说明

- 所有写接口（`POST`）的 JSON 体都必须包含客户端生成的 **`operation_id`**
  （写操作编号，建议形如 `OP-PUB-20261206-01`）。
- 同一 `operation_id` + **完全相同的请求内容**重送：返回首次成功结果，
  响应头 `X-Idempotent-Replay: true`、`X-Accept-Seq: <序号>`；
  同一编号但内容不同：`409 operation_id_content_mismatch`。
- 每个成功写操作在同一事务内写入 `event_log`，响应体顶层 `seq` 是全局
  受理顺序号；`GET /api/events` 可按序查看。
- 错误响应统一为 `{"detail": {"code": "...", "message": "...", ...}}`。

### 4.1 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查、当前版本、数据库路径 |
| GET | `/api/overview` | 计数 + 在柜件 / 在手件（含送件员）/ 待确认 / 已签收 |
| GET | `/api/events?limit=100` | 成功受理事件（`seq` 单调） |
| GET | `/api/versions` | 全部版本（含每版 entries 与 removals） |
| GET | `/api/versions/current` | 现行版 |
| GET | `/api/versions/{n}` | 指定旧版（旧版永久可查） |
| POST | `/api/versions` | 发布一版成批门牌表（事务） |
| POST | `/api/packages` | 入柜核牌 |
| GET | `/api/packages?status=&courier_id=` | 件列表（可按状态/送件员过滤） |
| GET | `/api/packages/{package_no}` | 件详情：原入口、实时去处、确认与全部领件单 |
| POST | `/api/packages/{package_no}/confirm` | 柜员独立确认指定在用入口（必填说明） |
| POST | `/api/packages/{package_no}/claim` | 领件（一件同时仅一张有效领件单） |
| GET | `/api/claims/{claim_no}` | 领件单详情 + 当前 `signable_now` 判定 |
| POST | `/api/claims/{claim_no}/sign` | 送件员扫码签收 |
| POST | `/api/claims/{claim_no}/return` | 按原领件单登记实物退回 |

件状态机：

```
                         入柜
          ┌───────────────┴────────────────┐
 唯一在用去处且无缺口                  多去处 / 有缺口
          │                                │
          ▼                                ▼
     claimable（在柜可领）◄──柜员确认── awaiting_confirmation
          │                                ▲
          │ 领取（绑定入口/门牌/版本）       │ 退回后按新链重算
          ▼                                │
       claimed（在送件员手上，有效领件单）──┘
          │ 签收三条件全部满足
          ▼
       signed（终态；签收记录不可变）
```

### 4.2 发布批次报文

`POST /api/versions`

```json
{
  "operation_id": "OP-PUB-V2",
  "operator": "counter-林",
  "base_version": 1,
  "note": "冬季换牌：7号拆 A/B；3号旧牌复用",
  "entries": [
    {"entrance_id": "E-A",   "house_number": "青梧巷3号"},
    {"entrance_id": "E-B1",  "house_number": "青梧巷7号"},
    {"entrance_id": "E-B2",  "house_number": "青梧巷7号附1号"}
  ],
  "removals": [
    {"entrance_id": "E-B", "successor_ids": ["E-B1", "E-B2"]}
  ]
}
```

规则（服务端在一个 `BEGIN IMMEDIATE` 事务内全部校验，任一失败整批回滚）：

1. `base_version` 必须等于操作员看到的现行版号（首版为 `0`），否则
   `409 base_version_mismatch`，现行表原样不动；
2. 每版 `entries` 内入口唯一、门牌唯一（版内双射）；
3. `entries` 是**本版完整在用表**：现行版中消失的入口必须出现在
   `removals`，否则 `422 unregistered_disappearance`；
4. `removals[].successor_ids` 可以是 **0 个**（撤除无接替 → 死路缺口）、
   **1 个**（迁移/换门）或**多个**（分拆）；多个旧入口可指向同一
   `successor`（合并）；接替入口必须在本版 `entries` 中；
5. 已撤除的入口编号（`entrances.retired_version`）永远不能再出现在
   `entries` 或再次登记撤除：`409 entrance_retired_reuse`；
6. 同一实体入口换号（含同一版内两个入口交换号码）只需在 `entries` 中
   保留同一 `entrance_id`、改 `house_number`，身份不变。

> **旧门牌可以被复用**：门牌是每版内的映射，跨版允许同一门牌指向不同入口
> （这正是要处理的场景）；被禁止再启用的是**撤除入口的实体编号**。

### 4.3 入柜核牌报文

```json
{
  "operation_id": "OP-IN-1",
  "package_no": "PKG-CURL-1",
  "paper_number": "青梧巷7号",
  "version": 1
}
```

- 带 `version`：**只查该版**的门牌表（版本不存在 → 404）；
- 不带 `version`：查入柜时已发布的**各版**，把纸单门牌命中的入口按
  `(入口, 查到的版本)` 保存到 `package_origins`；
- 之后新版中出现的同号门牌**不会**加入这件的候选。

响应里的 `package.resolution` 是实时追查结果：

```json
{
  "current_version": 2,
  "complete": false,
  "auto_claimable": false,
  "destinations": [
    {"entrance_id": "E-B1", "house_number": "青梧巷7号"},
    {"entrance_id": "E-B2", "house_number": "青梧巷7号附1号"}
  ],
  "gaps": [],
  "roots": ["E-B"]
}
```

`gaps[].kind` 为 `original_not_found`（查询范围内没找到原入口）或
`dead_end_removed`（路径终止于无接替的撤除入口，`path` 给出追踪路径）。

### 4.4 完整 curl 办理序列（分拆故事，已逐条实测）

```bash
B=http://127.0.0.1:8000

# 1) 首版门牌表
curl -s -X POST $B/api/versions -H 'Content-Type: application/json' -d '{
  "operation_id":"curl-pub-v1","operator":"clerk","base_version":0,
  "entries":[
    {"entrance_id":"E-A","house_number":"青梧巷3号"},
    {"entrance_id":"E-B","house_number":"青梧巷7号"}
  ]}'

# 2) 旧门牌件入柜（不注版本）
curl -s -X POST $B/api/packages -H 'Content-Type: application/json' -d '{
  "operation_id":"curl-in-1","package_no":"PKG-CURL-1","paper_number":"青梧巷7号"}'

# 3) 阿岭领取；从响应取 claim_no
curl -s -X POST $B/api/packages/PKG-CURL-1/claim -H 'Content-Type: application/json' -d '{
  "operation_id":"curl-claim-old","courier_id":"C-LING","courier_name":"阿岭"}'
CLAIM=<上一步响应里的 claim_no，例如 CLM-4BE5DD0FD7EA>

# 4) 发布 v2：E-B 一拆二（注意 entries 仍须版内双射且携带未撤除的 E-A）
curl -s -X POST $B/api/versions -H 'Content-Type: application/json' -d '{
  "operation_id":"curl-pub-v2","operator":"clerk","base_version":1,
  "entries":[
    {"entrance_id":"E-A","house_number":"青梧巷3号"},
    {"entrance_id":"E-B1","house_number":"青梧巷7号"},
    {"entrance_id":"E-B2","house_number":"青梧巷7号附1号"}
  ],
  "removals":[{"entrance_id":"E-B","successor_ids":["E-B1","E-B2"]}]
}'

# 5) 旧单扫旧入口码 -> 409 sign_destination_changed（resolution 给出两个新去处）
curl -s -i -X POST $B/api/claims/$CLAIM/sign -H 'Content-Type: application/json' \
  -d '{"operation_id":"curl-sign-old","scanned_entrance_id":"E-B"}'

# 6) 旧单扫分拆新门 E-B1 -> 409 scan_entrance_mismatch（旧单不能拿去别处）
curl -s -i -X POST $B/api/claims/$CLAIM/sign -H 'Content-Type: application/json' \
  -d '{"operation_id":"curl-sign-new","scanned_entrance_id":"E-B1"}'

# 7) 旧单仍有效时直接派第二人 -> 409 package_already_claimed
curl -s -i -X POST $B/api/packages/PKG-CURL-1/claim -H 'Content-Type: application/json' \
  -d '{"operation_id":"curl-claim-2nd","courier_id":"C-HE","courier_name":"阿禾"}'

# 8) 先按原领件单登记实物退回
curl -s -X POST $B/api/claims/$CLAIM/return -H 'Content-Type: application/json' \
  -d '{"operation_id":"curl-return","reason":"7号分拆，实物退回柜台"}'

# 9) 候选完整但有两个，指定候选外的 E-A -> 409 outside_candidates
curl -s -i -X POST $B/api/packages/PKG-CURL-1/confirm -H 'Content-Type: application/json' \
  -d '{"operation_id":"curl-conf-bad","entrance_id":"E-A","note":"想选候选外入口"}'

# 10) 柜员在候选中确认主门 E-B1 并留说明
curl -s -X POST $B/api/packages/PKG-CURL-1/confirm -H 'Content-Type: application/json' \
  -d '{"operation_id":"curl-conf-ok","entrance_id":"E-B1","note":"纸单7号对应主门E-B1"}'

# 11) 阿禾按新去处重新领取，再扫码签收（sign_version=2，门牌=青梧巷7号）
curl -s -X POST $B/api/packages/PKG-CURL-1/claim -H 'Content-Type: application/json' \
  -d '{"operation_id":"curl-claim-new","courier_id":"C-HE","courier_name":"阿禾"}'
NEW=<新响应里的 claim_no>
curl -s -X POST $B/api/claims/$NEW/sign -H 'Content-Type: application/json' \
  -d '{"operation_id":"curl-sign-ok","scanned_entrance_id":"E-B1"}'

# 12) 查最终状态与受理顺序
curl -s $B/api/packages/PKG-CURL-1 | python3 -m json.tool
curl -s $B/api/overview | python3 -m json.tool
curl -s "$B/api/events?limit=50" | python3 -m json.tool
```

**旧门牌复用**的正确批次形态见 `scripts/demo.py` 的 `V1_ENTRIES/V2_ENTRIES`：
旧入口 `E-QW-03` 撤除并接替到迁建后的 `E-QW-03N`（挂新号
「青梧巷3号附2号」），而旧号「青梧巷3号」在 v2 中改挂到另一处新入口
`E-QW-21`。入柜早于 v2 的 `PKG-DEMO-001` 候选冻结为 `E-QW-03`，
因此不会被复用处 `E-QW-21` 截走。

### 4.5 签收判定（服务端严格执行）

`POST /api/claims/{claim_no}/sign` 仅在以下条件**全部**满足时成功：

1. 领件单 `status=active`（未签收、未退回）；
2. `scanned_entrance_id == claims.entrance_id`（领取时确定的实体入口）；
3. 从该领件入口沿**当前全部**接替关系追踪：`complete=true` 且唯一终点
   就是该入口自身（即入口仍在用、没有被撤除/分拆/合并搬走）。

- 纯换号（入口 id 不变、门牌文字变化）：条件 3 仍成立，签收成功，
  `sign_version` 记为签收时现行版，`sign_house_number` 记该入口在该版的
  新门牌；`house_number_at_claim / claim_version` 保持领取时原值。
- 任一条件不满足返回 409 并带 `resolution` 与 `required_next_step`，
  引导走 `/return`。

---

## 5. 并发、顺序与持久化

- 每个写请求在独立连接上执行 `BEGIN IMMEDIATE`，先取得 SQLite 写锁再做
  幂等检查、业务校验与写入；`busy_timeout=30000` 等待锁释放。因此两人争领、
  发布与签收交错都有**唯一的提交顺序**，`event_log.seq` 与响应 `seq`
  就是该顺序的凭证；`scripts/concurrency_check.py` 可复现验证。
- 每个请求一个 SQLite 连接（`check_same_thread=False` 以兼容 FastAPI
  同步依赖与端点可能落在不同线程池线程；连接不跨请求共享，写串行由
  数据库锁保证）。
- 所有状态都在 SQLite 文件中，后端无内存态：重启后 `GET /api/overview`
  仍可回答「哪些件在柜（claimable/awaiting）、在谁手上（active claims +
  courier）、还缺什么确认（gaps/待确认）、已在哪签收（signed claims 的
  入口/版本/门牌）」。`scripts/run_demo.sh` 的第二、三阶段专门验证重启。
- 想使用独立库跑手工实验：`DELIVERY_DB=/tmp/my.db python -m uvicorn app.main:app --port 8000`。

---

## 6. 已验证的检查清单

- `python -m unittest discover -s tests`：9 组用例全部通过，覆盖版内双射、
  基线冲突、整批回滚、撤除编号不可复用、接替入口有效性、旧号复用候选冻结、
  分拆全流程、死路/缺原入口、候选外确认拒绝、合并旧单拦截、换号交换身份
  连续签收、幂等重放/篡改拒绝、重启持久化。
- `bash scripts/run_demo.sh`：剧本 40 项 + 重启核对 15 项断言全部通过。
- `python scripts/concurrency_check.py`：争领唯一赢家、同编号并发幂等、
  10 轮交错回执均可解释。
