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
- 代收点承接**货到付款（代收现金）件**：入柜登记固定代收额（整数分，省略为零），
  代收签收须填报**等额实收**并指定领件员本人当前的**未结班次**，成功即生成
  记下件号/领件单/收款送件员/发生班次/金额的**代收凭据**；
- 柜台按送件员办**代收现金交班结账**：一笔缴款可部分付款、可一笔付多件、
  可核销旧班留下的欠款；记错的缴款可在该送件员任一未结班次**全笔冲正一次**
  （允许冲正前班缴款），按原明细恢复各件欠款；交班单封存后始终显示当时的账，
  现账则逐件标注当前欠款与冲正发生班次，可带欠交班、下一班接着追缴；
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
│   ├── cod.py             # 代收现金：班次/凭据/缴款/冲正、流水账本与交班单
│   ├── schemas.py         # Pydantic 请求模型（所有写请求必带 operation_id）
│   └── serializers.py     # 行 -> API 字典（附带实时 resolution / 签收可签性）
├── scripts/
│   ├── demo.py            # 可复跑剧本（纯标准库 HTTP 客户端）+ --verify 重启核对
│   ├── cod_demo.py        # 代收交班剧本：跨件缴款在下一班被冲正 + 重启核对
│   ├── run_demo.sh        # 一键：重置库 → 启动 → 剧本 → 重启 → 持久化核对
│   ├── run_cod_demo.sh    # 代收交班一键剧本（独立库 data/cod_demo.db）
│   └── concurrency_check.py  # 争领竞争 / 同编号并发幂等 / 发布×签收 / 代收缴款×封账交错
├── tests/
│   ├── test_flow.py       # 9 组 unittest，门牌/领退/签收核心规则（TestClient + 临时库）
│   └── test_cod_flow.py   # 13 组 unittest，代收签收/缴款/冲正/封账/交班单规则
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
**代收现金部分**另验证：6 线程并发缴款受「不得超缴」约束、成功笔数与逐件
余额严格对应；同编号并发缴款只核销一次；5 轮「封账 × 代收签收」交错的
回执只有两种可解释结局（封账先提交→签收 `shift_not_open`，签收先提交→
封账 `shift_bill_changed_recheck_required`）。

代收现金交班结账一键示例（独立库 `data/cod_demo.db`，含重启核对）：

```bash
bash scripts/run_cod_demo.sh
# 或指定端口/解释器：
PORT=8014 PYTHON=/path/to/venv/bin/python bash scripts/run_cod_demo.sh
```

剧本（**65 项断言** + 重启后 **8 项**）演示：固定代收额入柜与零元件、
代收签收的等额实收/本人班次校验、签收失败与退回不产生代收、部分付款与
一笔付多件、封账乐观核对（改动后须重新核对），以及重点故事——
**SHF-1 的一笔跨件缴款 4000 分在 SHF-2 被全笔冲正**：两班交班单各自记下
接手欠款、本班代收/缴款/冲正与交出欠款，封存旧单始终保留被冲正的原缴款，
现账则按原明细恢复逐件欠款并标注冲正发生班次。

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
| POST | `/api/packages` | 入柜核牌（可带 `cod_amount_cents` 固定代收额，省略为零） |
| GET | `/api/packages?status=&courier_id=` | 件列表（可按状态/送件员过滤） |
| GET | `/api/packages/{package_no}` | 件详情：原入口、实时去处、确认、全部领件单与代收凭据 |
| POST | `/api/packages/{package_no}/confirm` | 柜员独立确认指定在用入口（必填说明） |
| POST | `/api/packages/{package_no}/claim` | 领件（一件同时仅一张有效领件单） |
| GET | `/api/claims/{claim_no}` | 领件单详情 + 当前 `signable_now` 判定 |
| POST | `/api/claims/{claim_no}/sign` | 送件员扫码签收（代收件须带等额实收与本人未结班次） |
| POST | `/api/claims/{claim_no}/return` | 按原领件单登记实物退回 |
| GET | `/api/cod/overview` | 代收总览：未结/已封班次、各送件员凭据数与当前欠款 |
| GET | `/api/cod/shifts?status=&courier_id=` | 班次列表（轻量摘要） |
| GET | `/api/cod/shifts/open` | 当前全部未结班次 |
| GET | `/api/cod/shifts/{shift_id}` | 班次账单：未结班实时构建、已封班返回冻结交班单 |
| POST | `/api/cod/shifts` | 送件员开未结班次（同一送件员同时仅一个） |
| POST | `/api/cod/shifts/{shift_id}/seal` | 凭刚核对的账单校验值封账（交班单封存） |
| POST | `/api/cod/payments` | 登记一笔实收缴款并指明核销哪些凭据、各付多少 |
| POST | `/api/cod/reversals` | 在未结班次凭原缴款编号全笔冲正一次（可冲正前班缴款） |
| GET | `/api/cod/couriers/{courier_id}/account` | 现账：逐凭据当前欠款 + 每笔核销的冲正发生班次 |
| GET | `/api/cod/vouchers?courier_id=&outstanding_only=` | 代收凭据列表 |
| GET | `/api/cod/vouchers/{voucher_no}` | 单张代收凭据（含当前欠款） |
| GET | `/api/cod/payments/{payment_no}` | 单笔缴款明细（含是否已被冲正） |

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
  "version": 1,
  "cod_amount_cents": 3500
}
```

- 带 `version`：**只查该版**的门牌表（版本不存在 → 404）；
- 不带 `version`：查入柜时已发布的**各版**，把纸单门牌命中的入口按
  `(入口, 查到的版本)` 保存到 `package_origins`；
- 之后新版中出现的同号门牌**不会**加入这件的候选；
- 可选 `cod_amount_cents`：固定代收额（整数分，只登记实收现金口径），
  省略为零；代收功能上线前的旧件入库时也按零办理（见第 5 节）。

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
- 三个门牌条件通过后，代收件还要通过第 5.2 节的现金校验（等额实收 +
  本人当前未结班次）；现金校验失败时签收整体失败，不产生代收凭据。

---

## 5. 代收现金（货到付款）交班结账

### 5.1 数据口径与账本模型

- 只登记**实收现金**，所有金额都是**整数分**（如 3500 表示 35.00 元），
  不引入小数与四舍五入。
- 入柜时可登记 `cod_amount_cents` 固定代收额；**省略为零，代收功能上线前的
  旧件也按零办理**（启动时自动给旧库补列，默认 0）。
- 代收件的领退、核验签收仍完全沿用第 4 节规则；代收逻辑只在签收成功的
  同一事务内追加。
- 每张代收凭据在 `cod_ledger` 流水账本上维护逐件余额：

  | 事件 | 时机 | 流水 delta |
  |---|---|---|
  | `voucher` | 一次有效的代收签收 | `+代收额`（欠款产生） |
  | `payment` | 缴款核销某凭据 | `-本次核销额` |
  | `reversal` | 缴款被全笔冲正 | `+按原明细恢复额` |
  | `shift_boundary` | 开班（零增量） | `0`，标定接手时刻 |

  因而 **凭据当前欠款 = 该凭据全部流水之和**，恒满足 `0 ≤ 欠款 ≤ 代收额`；
  某班次的**接手欠款** = 开班边界之前各凭据的欠款，**交出欠款** = 封账时刻
  各凭据的当前欠款。

### 5.2 代收签收规则

`POST /api/claims/{claim_no}/sign` 在原三条件（领件单有效、扫码入口=领件
入口、该入口仍是唯一可送达去处）之外，增加现金校验：

- 件的代收额 **> 0** 时，请求必须带：
  - `cash_collected_cents`：实收现金，**必须等于**该件固定代收额
    （不等 → 422 `cod_cash_amount_mismatch`；缺实收或缺班次
    → 422 `cod_cash_or_shift_missing`）；
  - `shift_id`：领件员本人**当前的未结班次**（不存在 → 404
    `shift_not_found`；已封账 → 409 `shift_not_open`；属于别的送件员
    → 409 `shift_courier_mismatch`）。
- 一次有效签收在同一事务内生成一张代收凭据，记下**件号、领件单、收款
  送件员、发生班次、金额**，响应字段为 `cod_voucher`。
- **签收失败或实物退回不产生代收**；零元件（代收额 0）照常签收，
  不得带现金或班次（422 `zero_cod_takes_no_cash`），也不产生凭据。

### 5.3 班次、缴款与冲正

- `POST /api/cod/shifts` 开班：同一送件员同一时刻只能有一个未结班次
  （重复 → 409 `shift_already_open`）；不同送件员可各自同时开班。
- `POST /api/cod/payments` 登记一笔**实际缴款**：
  - `total_cents` 填实收总额，`items[]` 指明核销该送件员**哪些代收凭据、
    各付多少**；可以部分付款，也可以一笔付多件，**包括旧班留下的欠款**；
  - 每条分配金额必须为正（模型层 `gt=0`）、同一笔内凭据不重复
    （422 `duplicate_voucher_in_payment`）、明细总和必须等于实收
    （422 `payment_total_mismatch`）、任一凭据不能超缴
    （422 `voucher_overpayment`，错误体带回该凭据当前欠款）；
  - 只能核销本送件员的凭据（409 `voucher_courier_mismatch`），
    已封班次不能再缴款（409 `shift_not_open`）。
- `POST /api/cod/reversals` 冲正：在该送件员的**任一未结班次**凭**原缴款
  编号**全笔冲正一次并注明原因；**可冲正前班的缴款**。冲正按原明细恢复
  各件欠款（一笔 reversal 流水对应原缴款的每条 item），每笔缴款至多冲正
  一次（409 `payment_already_reversed`）。**实物签收与代收凭据继续有效**。

### 5.4 封账与交班单

- 未结班次的账单由 `GET /api/cod/shifts/{shift_id}` 实时构建，含：
  接手逐件欠款 `inherited_items`、本班代收 `shift_vouchers`、
  本班缴款 `payments`（内嵌每条 item 与后续冲正信息）、本班冲正
  `reversals`（含恢复明细与原因）、交出逐件欠款 `outgoing_items`，
  以及汇总 `totals` 与账单校验值 `bill_checksum`。
- 封账 `POST /api/cod/shifts/{shift_id}/seal` 必须携带柜员**刚核对过的**
  `expected_bill_checksum`。封账事务内重新构建账单：期间若该班新增代收、
  缴款或冲正，校验值必然变化 → 409 `shift_bill_changed_recheck_required`，
  错误体直接带回 `latest_bill` 供重新核对；一致则封账并把账单整体冻结为
  JSON 快照。
- **交班单封存后始终显示当时的账**：即使其中某笔缴款后来在更晚的班次被
  冲正，封存单里的原缴款、交出欠款都不变（快照中的缴款 `reversal` 为空）。
- 现账 `GET /api/cod/couriers/{courier_id}/account` 不看快照、只看流水：
  逐张凭据给出 `outstanding_cents`（现在还欠多少）、`applied_cents`、
  每笔核销应用及其 `reversal.reversal_shift_id`（冲正发生在哪班）。
- 可以**带欠交班**：封账不要求欠款为零，下一班账单的 `inherited_items`
  自动接住上一班交出的逐件欠款；同一送件员的**首班没有接手欠款**。

### 5.5 报文示例（虚构数据，金额单位：分）

```bash
B=http://127.0.0.1:8000

# 1) 入柜一件代收件，固定代收额 3500 分
curl -s -X POST $B/api/packages -H 'Content-Type: application/json' -d '{
  "operation_id":"OP-COD-IN-A","package_no":"PKG-COD-A",
  "paper_number":"青梧巷7号","cod_amount_cents":3500}'

# 2) 阿岭开班
SHF=$(curl -s -X POST $B/api/cod/shifts -H 'Content-Type: application/json' -d '{
  "operation_id":"OP-SHF-1","courier_id":"COUR-LING","courier_name":"阿岭"}' \
  | python3 -c "import json,sys;print(json.load(sys.stdin)['shift']['shift_id'])")

# 3) 领取后等额实收签收（产生代收凭据 VCH-...）
curl -s -X POST $B/api/claims/$CLM/sign -H 'Content-Type: application/json' -d "{
  \"operation_id\":\"OP-SIGN-A\",\"scanned_entrance_id\":\"E-QW-07\",
  \"cash_collected_cents\":3500,\"shift_id\":\"$SHF\"}"

# 4) 一笔跨件缴款 4000 分：A 核销 2500、B 核销 1000、C 核销 500
curl -s -X POST $B/api/cod/payments -H 'Content-Type: application/json' -d "{
  \"operation_id\":\"OP-PAY-X\",\"shift_id\":\"$SHF\",\"total_cents\":4000,
  \"items\":[{\"voucher_no\":\"$VA\",\"amount_cents\":2500},
            {\"voucher_no\":\"$VB\",\"amount_cents\":1000},
            {\"voucher_no\":\"$VC\",\"amount_cents\":500}]}"

# 5) 取最新账单校验值并封账
CHK=$(curl -s $B/api/cod/shifts/$SHF \
  | python3 -c "import json,sys;print(json.load(sys.stdin)['bill']['bill_checksum'])")
curl -s -X POST $B/api/cod/shifts/$SHF/seal -H 'Content-Type: application/json' -d "{
  \"operation_id\":\"OP-SEAL-1\",\"expected_bill_checksum\":\"$CHK\"}"

# 6) 下一班冲正上一班那笔缴款（按原明细恢复 A/B/C 的欠款）
curl -s -X POST $B/api/cod/reversals -H 'Content-Type: application/json' -d "{
  \"operation_id\":\"OP-REV-X\",\"shift_id\":\"$SHF2\",\"payment_no\":\"$PAY\",
  \"reason\":\"交班后发现记错缴款柜，全笔冲正\"}"
```

### 5.6 交错受理与幂等

开班、代收签收、缴款、冲正、封账全部走与门牌业务相同的 `BEGIN IMMEDIATE`
写事务与 `operation_id` 机制：同编号原样重送返回首次结果（含首次的 `seq`、
班次号/凭据号/缴款号），改内容 → 409 `operation_id_content_mismatch`。
因此签收、缴款、冲正与封账任意交错时，每张回执都能按 `event_log.seq` 的
唯一受理顺序解释；`scripts/concurrency_check.py` 的 [D] 段对此做了并发实测。

---

## 6. 并发、顺序与持久化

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

## 7. 已验证的检查清单

- `python -m unittest discover -s tests`：22 组用例全部通过——门牌侧 9 组
  （版内双射、基线冲突、整批回滚、撤除编号不可复用、接替入口有效性、
  旧号复用候选冻结、分拆全流程、死路/缺原入口、候选外确认拒绝、合并旧单
  拦截、换号交换身份连续签收、幂等重放/篡改拒绝、重启持久化），代收侧 13 组
  （零元件免班次、等额实收与本人班次校验、失败签收/退回无凭据、已封班次
  拒签、单送件员单未结班、部分/跨件缴款与超缴/总额/重复凭据拦截、跨送件员
  拒付、同班/跨班冲正恢复欠款且快照不变、封账校验值乐观核对、交班单会计
  恒等式、代收写操作幂等）。
- `bash scripts/run_demo.sh`：门牌剧本 40 项 + 重启核对 15 项断言全部通过。
- `bash scripts/run_cod_demo.sh`：代收交班剧本 66 项 + 重启核对 8 项断言
  全部通过，含「跨件缴款在下一班被冲正」时两班交班单与逐件余额的记账对照。
- `python scripts/concurrency_check.py`：争领唯一赢家、同编号幂等、
  10 轮门牌交错可解释，以及代收并发缴款超缴拦截、同编号并发只核销一次、
  5 轮封账×签收交错两种结局均可解释。
