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
- **预约承诺与派件安排**：按服务日登记每人一段出勤（起止分钟、出发/返回柜台）
  与入口/柜台间的有向整数分钟路程（往返可不同）；只为「唯一可送达、在柜、
  未签收」的件受理带居民时间窗的预约，受理时在同一事务内求解「当天全部已承诺
  件 + 新件」的可履行派程（10 分钟上门、同员不并行、可等待、出勤结束前返回），
  不能保证全部履行就拒绝新承诺且不动旧约；未领走的预约可换人/换时刻重排，
  领件时必须同时固定本人与具体上门分钟并再次通过全局复核才发领件单；
  签收保留所占用的十分钟与固定路线入口，退回即解除固定并取消预约，
  门牌版使入口失去唯一去处时自动取消未领预约、保留已领/已签收占用；
- **面单水损事故（临签换正式件号）**：开案登记事故编号、受影响正式件号全集、
  等量互不重复的临签与每张临签的残存线索候选；候选图连同已完成换签必须始终存在
  「每件恰用一次」的完整一一对应，否则开案/更正整批不生效；开案即扣留整组、
  停止领取与新建上门预约、取消组内原有未领取预约并释放运力（记明原因），柜内其他件照常；
  成批更正只允许针对未换临签且留痕；查询时每张未换临签只列出**能出现在至少一种完整
  对应中**的件号；换签实行「所有完整对应都配成同一对」的强判定，成功才登记实物换签
  并解除该件扣留，已换位置不可改写/重用；解扣件按届时去处与原领件规则继续（去处仍待
  确认则仍不能直接领），同一已解扣件可用新案件登记再次事故；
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
│   ├── scheduling.py      # 预约运力求解器：有向路程 + 10 分钟上门 + 固定任务回溯排程
│   ├── reservations.py    # 预约配置/受理/固定领件/取消、签收退回挂钩、门牌版联动
│   ├── incidents.py       # 水损案件：完美匹配引擎、开案/候选更正/强判定换签、扣留闸门与查询
│   ├── schemas.py         # Pydantic 请求模型（所有写请求必带 operation_id）
│   └── serializers.py     # 行 -> API 字典（附带实时 resolution / 签收可签性 / 案件扣留）
├── scripts/
│   ├── demo.py            # 可复跑剧本（纯标准库 HTTP 客户端）+ --verify 重启核对
│   ├── cod_demo.py        # 代收交班剧本：跨件缴款在下一班被冲正 + 重启核对
│   ├── reservation_demo.py# 预约剧本：换人接第二张 + 挤兑领件被拒 + 门牌联动 + --verify
│   ├── incident_demo.py   # 水损案件剧本：多候选被整组唯一强制换回 + 更正/并发 + --verify 续办
│   ├── run_demo.sh        # 一键：重置库 → 启动 → 剧本 → 重启 → 持久化核对
│   ├── run_cod_demo.sh    # 代收交班一键剧本（独立库 data/cod_demo.db）
│   ├── run_reservation_demo.sh  # 预约一键剧本（独立库 data/reservation_demo.db）
│   ├── run_incident_demo.sh     # 水损案件一键剧本（独立库 data/incident_demo.db，含重启续办）
│   └── concurrency_check.py  # 争领竞争 / 同编号并发幂等 / 发布×签收 / 代收缴款×封账 / 水损换签×开案交错
├── tests/
│   ├── test_flow.py       # 9 组 unittest，门牌/领退/签收核心规则（TestClient + 临时库）
│   ├── test_cod_flow.py   # 13 组 unittest，代收签收/缴款/冲正/封账/交班单规则
│   ├── test_reservation_flow.py  # 21 组 unittest，预约承诺/求解/固定领件/取消/门牌联动/并发
│   └── test_incident_flow.py    # 15 组 unittest，开案/匹配口径/更正/换签强判定/扣留闸门/重启/并发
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

预约承诺与派件安排一键示例（独立库 `data/reservation_demo.db`，端口 8015，
含重启核对；完整 HTTP 规则与 curl 见第 8 节）：

```bash
bash scripts/run_reservation_demo.sh
# 或指定端口/解释器：
PORT=8016 PYTHON=/path/to/venv/bin/python bash scripts/run_reservation_demo.sh
```

剧本（**50 项断言** + 重启后 **20 项**）用三个服务日演示题目要求的两个核心故事
与门牌联动：

- **故事 A（换人才能接第二张）**：`2026-12-06` 的 R1（E-A，窗口 10:00–10:40）
  单独承诺时计划为阿岭 10:00；窄窗口 R2（E-B，10:00–10:20）加入后，同一人串联
  在路程与窗口下不可行，求解器把**已承诺的 R1 改派阿禾 10:00**、R2 由阿岭 10:00
  办理，两张承诺同时成立；
- **故事 B（单件合规却挤掉其他承诺的领件被拒）**：`2026-12-07` 三张预约的
  可行计划为阿岭做 Q1@10:00、阿禾 Q2@10:00→Q3(E-C)@10:25；把 Q3 钉给阿岭
  10:20 对单件完全合规，但全局复核失败，接口返回 `409
  scheduled_claim_displaces_commitments` 且不发单、不改状态；改用计划中的
  阿禾 10:25 钉选则成功，扫码签收后 Q3 的十分钟固定占用仍保留在派程中；
- **场景 C（门牌版联动）**：`2026-12-08` 的 E-D 在 v2 一拆二，未领预约被自动
  取消（`cancel_kind=address_changed`）并释放，件转为待确认；其他日期身份未变
  的预约不受影响；
- 第三阶段用同一库重启并 `--verify` 核对全部状态、冻结标志、固定安排与事件序列。

单独运行剧本（后端已在任意地址启动时）：

```bash
python scripts/reservation_demo.py --base-url http://127.0.0.1:8015
python scripts/reservation_demo.py --base-url http://127.0.0.1:8015 --verify
```

面单水损事故（临签换正式件号）一键示例（独立库 `data/incident_demo.db`，端口 8017，
含重启核对与续办；完整 HTTP 规则与 curl 见第 9 节）：

```bash
bash scripts/run_incident_demo.sh
# 或指定端口/解释器：
PORT=8018 PYTHON=/path/to/venv/bin/python bash scripts/run_incident_demo.sh
```

剧本第一阶段（**74 项断言**）用 5 件/5 签的组合矩阵演示题目必演的核心故事：

- 开案 `AC-WATER-20261206-01` 登记 5 个正式件号与 `LT-W-01..05` 五张临签；
  开案事务取消 A/B 开案前的两张未领取预约（`cancel_kind=case_detention`）、
  派程清空释放运力；组外件 `PKG-INC-O1` 同期照常领取签收；
- **`LT-W-02` 原始候选有 `[A,B,C]` 三个，但 `PKG-INC-C` 只出现在它的候选里，
  组内每件必须恰用一次 → 所有完整对应都把 `LT-W-02↔C` 配成一对**；
  查询返回 `possible_package_nos=[PKG-INC-C]`、`forced_package_no=PKG-INC-C`；
- 两次错误换签分别收到 `swap_pair_not_in_complete_matching`（T2→A）与
  `swap_pair_not_unanimous`（T1→A，A/B 仍有两种对应），均不落库；
  强配对 T2→C 成功后 C 解扣，按 E-WC 现有规则领取并扫码签收恢复派送；
  其余未换件（A/B/E）的领取被 `package_detained_by_incident` 拦截，
  对扣留件新建上门预约同样被拦，A/B/E 继续留柜；
- 扣留期间完成 E 的拆分去处确认（E-WE→E-WE1/E-WE2 中确认 E-WE1）与门牌 v3
  纯换号发布；破坏完整对应的成批更正被 `candidate_correction_no_complete_matching`
  整批回滚且原清单不变；合法更正把 LT-W-04 钉到 D 后换签、D 恢复派送；
- 8 线程并发换同一张临签恰好 1 成功、7 个 `tag_already_swapped`；
  第一阶段结束案件停在 2/5 已换。

第二、三阶段杀后端、用同一 SQLite 文件重启，`incident_demo.py --verify`
（**40 项断言**）核对换签/更正/事件序列持久后，续办 LT-W-05→E、
最后一批线索把 LT-W-01 钉到 B 并依次换完 T1/T3，案件办结，
A（绑定 v3 新门牌）/B 按原规则签收；再用**新案件**
`AC-WATER-20261207-02` 登记同一个已解扣且仍在柜的 E 的再次事故，
重演一次「多候选临签被整组唯一强制」并办结，E 的两次案件参与历史完整保留。

单独运行剧本（后端已在任意地址启动时）：

```bash
python scripts/incident_demo.py --base-url http://127.0.0.1:8017
python scripts/incident_demo.py --base-url http://127.0.0.1:8017 --verify
```

规则回归测试：

```bash
python -m unittest discover -s tests -v
# 仅水损案件模块：
python -m unittest tests.test_incident_flow -v
```

当前共 **58 组用例**全部通过：门牌侧 9 组、代收侧 13 组、预约侧 21 组、
水损案件侧 15 组（开案资格/整组扣留/完美匹配生效条件/查询可行边口径/
换签一致性强判定/更正原子性与位置锁定/取消预约释放运力/三类领件闸门/
扣留期间发布与确认/解扣后待确认仍不能领/同件新案件/幂等/重启续办/
3 组线程并发与匹配引擎单测）。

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
| GET | `/api/service-days` | 全部服务日配置摘要（出勤/路程/冻结/预约计数） |
| GET | `/api/service-days/{date}` | 某日配置（送件员出勤段、有向路程、冻结状态）+ 当前可行派程 |
| GET | `/api/service-days/{date}/plan` | 柜员查询具体可行派送计划：每人各件顺序与上门起止分钟 |
| POST | `/api/service-days/{date}/config` | 整批登记/替换当日出勤日程与有向路程（首张预约受理前可改，之后 409 冻结） |
| POST | `/api/reservations` | 受理预约承诺（同事务求解全部已承诺+新件；不能履行则 409 拒绝） |
| GET | `/api/reservations?service_date=&package_no=&status=` | 预约列表 |
| GET | `/api/reservations/{reservation_no}` | 预约详情（窗口、状态、固定人/时刻、领件单、审计留痕） |
| POST | `/api/reservations/{reservation_no}/cancel` | 柜员取消尚未领走（booked）的预约 |
| POST | `/api/reservations/{reservation_no}/claim` | 预约件固定领件：必带本人 courier_id 与具体 start_min，全局复核通过才发领件单 |
| GET | `/api/incidents` | 水损案件列表（可按 `package_no=`、`status=active\|completed` 过滤） |
| POST | `/api/incidents` | 开案：事故编号 + 件号全集 + 等量临签及候选；完整对应校验通过才整组扣留并取消旧预约 |
| GET | `/api/incidents/{incident_no}` | 案件详情：各临签当前候选、`possible_package_nos`/`forced_package_no`、更正版本、已完成换签、取消的预约与审计 |
| POST | `/api/incidents/{incident_no}/candidate-corrections` | 成批更正未换临签候选清单（每条带原因）；无完整对应则整批拒绝 |
| POST | `/api/incidents/{incident_no}/swaps` | 提交一张临签 + 拟换回件号；仅当所有完整对应一致配对才登记换签并解除该件扣留 |
| GET | `/api/packages/{package_no}/detention` | 按件查当前是否扣留、对应案件及全部案件组内位置历史 |

> 预约状态机与运力规则见第 8 节；水损案件的完整业务口径、匹配规则与 curl 序列见第 9 节。
> 预约件**不能**走 `POST /api/packages/{package_no}/claim`
> 旧入口（返回 `409 package_has_reservation_use_scheduled_claim`）；未预约件仍按原方式
> 领退签收，且不参与预约运力核算。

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

- `python -m unittest discover -s tests`：**58 组用例全部通过**——门牌侧 9 组
  （版内双射、基线冲突、整批回滚、撤除编号不可复用、接替入口有效性、
  旧号复用候选冻结、分拆全流程、死路/缺原入口、候选外确认拒绝、合并旧单
  拦截、换号交换身份连续签收、幂等重放/篡改拒绝、重启持久化），代收侧 13 组
  （零元件免班次、等额实收与本人班次校验、失败签收/退回无凭据、已封班次
  拒签、单送件员单未结班、部分/跨件缴款与超缴/总额/重复凭据拦截、跨送件员
  拒付、同班/跨班冲正恢复欠款且快照不变、封账校验值乐观核对、交班单会计
  恒等式、代收写操作幂等），预约侧 21 组（配置登记/冻结/校验、预约资格与
  重复拦截、缺路程拒绝、故事 A 换人重排、故事 B 坏钉选拒绝与合规钉选成功、
  旧领件入口拦截、窗口/出勤校验、柜员取消/退回释放/重约、签收保留占用、
  门牌分拆取消未领并保留在途与已签占用、纯换号有效、幂等重放、3 组并发
  竞争、求解器有向路程/等待/缺腿/固定保留单测），水损案件侧 15 组
  （开案扣留与可行边查询口径、开案各类校验整批回滚、签收/在途/他案扣留
  资格排除、开案取消 booked 预约释放运力并拦截三类领件、扣留期间发布门牌
  与去处确认、换签强一致判定与解扣恢复派送、更正原子性/已换签锁定/位置
  不可重用、换签后去处仍待确认不能直接领、同件新案件再事故、开案幂等重放、
  重启续办、同签并发唯一赢家、解扣后争领唯一赢家、开案×领件互斥结局、
  匹配引擎矩阵单测）。
- `bash scripts/run_demo.sh`：门牌剧本 40 项 + 重启核对 15 项断言全部通过。
- `bash scripts/run_cod_demo.sh`：代收交班剧本 66 项 + 重启核对 8 项断言
  全部通过，含「跨件缴款在下一班被冲正」时两班交班单与逐件余额的记账对照。
- `bash scripts/run_reservation_demo.sh`：预约剧本 50 项 + 重启核对 20 项
  断言全部通过，含「R1 换人接 R2」「挤掉其他承诺的领件被拒」「门牌分拆
  自动取消」与重启后固定安排/计划一致性。
- `bash scripts/run_incident_demo.sh`：水损案件剧本第一阶段 74 项 + 重启核对
  续办 40 项断言全部通过，含「LT-W-02 三候选被整组唯一强制到 C」「两次错误
  换签被拒」「坏更正整批回滚 / 好更正钉到 D」「C/D 先恢复派送、A/B/E 留柜」
  「8 线程并发换签唯一赢家」「重启后续办完案件」「同一 E 用新案件再次事故」。
- `python scripts/concurrency_check.py`：争领唯一赢家、同编号幂等、
  10 轮门牌交错可解释，以及代收并发缴款超缴拦截、同编号并发只核销一次、
  5 轮封账×签收交错两种结局均可解释；`[E]` 段另验证 8 线程并发换同一张
  临签恰好 1 个成功/7 个 `tag_already_swapped`，以及「开案扣留×领件」
  交错的两种互斥可解释结局且扣留状态与赢家一致。预约并发另由
  `tests/test_reservation_flow.py` 的 3 组线程用例覆盖（同件并发预约唯一
  受理、同预约并发固定领件唯一成功、运力竞争下两个新承诺恰好一成一拒）；
  水损并发另由 `tests/test_incident_flow.py` 的 3 组线程用例覆盖
  （同签并发换签唯一赢家、解扣后争领唯一赢家、开案×领件互斥结局）。

---

## 8. 预约承诺与派件安排（按服务日的运力核算）

### 8.1 业务口径与状态

柜台按**服务日**（`YYYY-MM-DD`，与系统时钟无关；日程只按约定分钟排）组织：

- 每个服务日登记可出勤送件员，每人**当天恰好一段**出勤：
  `start_min/end_min` 是当天从零点起的整数分钟（合法 `[0,1440]`，起点早于
  终点、不跨日），以及**出发柜台** `depart_counter_id` 与**返回柜台**
  `return_counter_id`（可以不同）。
- 登记节点之间的**有向**路程 `travels[]{from_node,to_node,minutes}`：节点是
  实体入口编号（与门牌表 `entrance_id` 同一套身份）或柜台地点编号；
  `minutes` 为非负整数分钟；`A→B` 与 `B→A` 分别登记、可以不等。
- 每次上门固定停留 **10 分钟**；一名送件员同一时刻只办一件；允许在途/门口
  等待（早到不违规）。
- 居民给的上门时间范围 `[window_start_min, window_end_min]` 内，10 分钟
  办理必须**完整落入**：实际起始分钟 `t` 满足
  `window_start ≤ t` 且 `t + 10 ≤ window_end`（故范围长度至少 10 分钟）。

预约记录（`reservations`）状态机：

```
                 POST /api/reservations（全局可行性求解通过）
  (无) ───────────────────────────────────────────────► booked（承诺成立，未领走）
                                                          │
            POST /reservations/{no}/claim（本人+start_min，再次全局复核通过）
                                                          ▼
                                                        fixed（已发领件单，人/时刻/入口硬固定）
                                          │                              │
                    原领件单 /sign 成功   │                              │ 原领件单 /return
                                          ▼                              ▼
                                       signed（终态；10 分钟占用与      cancelled(returned)
                                       固定入口永久保留在当日派程）      （固定解除、占用释放）
  booked ── 柜员 /cancel ──────────────────────────────► cancelled(clerk)
  booked ── 门牌版发布使原入口失去唯一去处 ────────────► cancelled(address_changed)
  fixed  ── 门牌版发布使原入口失去唯一去处：不改状态，address_status=lost，
             手中实物仍按原领件单签收三条件判定（通常需 /return），
             退回前固定十分钟时段继续保留、不得再承诺给别人
  signed ── 门牌版变化不释放占用（终态）
```

**承诺成立 = 当天所有有效预约（booked 柔性 + fixed/signed 硬固定）连同新件，
存在一套合规派程**：每人从自己的出发柜台在出勤起点出发，按路线顺序完成各件
（含 10 分钟停留与有向路程），并在 `end_min` 前回到返回柜台。求解器
（`app/scheduling.py`）对小规模实例做精确回溯：柔性任务先分配送件员，再枚举
每人任务顺序，按最早可行时刻增量校验；多种合规计划时任取一种（确定性优先按
窗口宽度、窗口起点、入口、件号排序）。

**冻结**：某服务日**首张预约成功受理**后，`service_days.config_frozen=1`，
当日出勤日程与路程整批调整接口返回 `409 service_config_frozen`（即使预约后来
全部取消也不解冻——冻结点是「首次受理」这一事实）。首张预约被拒绝则不冻结。

### 8.2 配置登记报文

`POST /api/service-days/{service_date}/config`（整批替换该日配置；写操作必带
`operation_id`，沿用幂等/哈希/`seq` 约定）：

```bash
B=http://127.0.0.1:8000
curl -s -X POST $B/api/service-days/2026-12-06/config \
  -H 'Content-Type: application/json' -d '{
  "operation_id": "OP-CFG-20261206",
  "operator": "counter-林",
  "couriers": [
    {"courier_id":"C-LING","courier_name":"阿岭","start_min":540,"end_min":720,
     "depart_counter_id":"CTR-MAIN","return_counter_id":"CTR-MAIN"},
    {"courier_id":"C-HE","courier_name":"阿禾","start_min":540,"end_min":720,
     "depart_counter_id":"CTR-MAIN","return_counter_id":"CTR-MAIN"}
  ],
  "travels": [
    {"from_node":"CTR-MAIN","to_node":"E-A","minutes":15},
    {"from_node":"E-A","to_node":"CTR-MAIN","minutes":12},
    {"from_node":"CTR-MAIN","to_node":"E-B","minutes":40},
    {"from_node":"E-B","to_node":"CTR-MAIN","minutes":40},
    {"from_node":"E-A","to_node":"E-B","minutes":25},
    {"from_node":"E-B","to_node":"E-A","minutes":25}
  ]
}' | python3 -m json.tool
```

校验失败码：`bad_service_date`(422)、`bad_attendance_window`(422)、
`duplicate_courier_schedule`(422)（同日每人仅一段）、`blank_config_field`(422)、
`duplicate_travel_leg`(422)、`self_travel_not_allowed`(422)、
`negative_travel`(422)。配置查询：`GET /api/service-days/2026-12-06`
（含配置、冻结信息、预约计数与当前计划）或 `GET /api/service-days`。

### 8.3 受理预约与查询可行计划

只有**当前沿既有门牌追踪唯一可送达、`packages.status=claimable`（在柜）且未
签收**的件可约；多去处/缺去处（`awaiting_confirmation`）、在途（`claimed`）、
已签收均拒绝。同件至多一张有效预约（booked/fixed/signed 任一存在即
`409 reservation_already_exists`；取消后可重新办理）。

```bash
# 居民接受 10:00–10:40（分钟 600–640）
curl -s -X POST $B/api/reservations -H 'Content-Type: application/json' -d '{
  "operation_id":"OP-RSV-RA",
  "operator":"counter-林",
  "package_no":"PKG-RA",
  "service_date":"2026-12-06",
  "window_start_min":600,
  "window_end_min":640
}' | python3 -m json.tool
```

成功响应含 `reservation`（`RSV-...`、`status=booked`、固定路线入口
`entrance_id=E-A`）与 `plan`（求解器给出的一种合规派程）。失败：

- `409 reservation_entrance_not_unique` /
  `reservation_package_awaiting_confirmation`：入口不唯一或缺链路；
- `409 package_signed` / `package_not_in_cabinet`：件不在可约状态；
- `409 service_schedule_missing`：当日未登记出勤员；
- `409 reservation_route_not_registered`：所需有向路程未登记（错误体带
  `missing_travel_pairs` / `unregistered_possible_legs`），该件当天不可约；
- `409 reservation_capacity_unavailable`：全部已承诺件连同新件无法一起履行
  （错误体带 `solver_reason` 与 `existing_plan`，旧预约与既有安排原样保留）。

柜员随时查询**具体可行派送计划**（每人顺序、每件上门起止分钟/时钟、到达、
等待、腿程、返回时刻与余量）：

```bash
curl -s $B/api/service-days/2026-12-06/plan | python3 -m json.tool
curl -s "$B/api/reservations?service_date=2026-12-06" | python3 -m json.tool
curl -s $B/api/reservations/RSV-XXXXXXXXXXXX | python3 -m json.tool
```

计划中每个 stop 的 `kind` 为 `flex`（未领走、可重排）或 `fixed`
（已固定/已签收保留）；`visit_start_min/visit_end_min` 即上门十分钟。

### 8.4 两个必演故事的 curl 骨架（完整可跑版见 scripts/reservation_demo.py）

**故事 A：一张已承诺预约换人，才能接下另一张。** 数据口径同 8.2（阿岭/阿禾
均 09:00–12:00；E-A 距柜台 15/12 分，E-B 距柜台 40 分，A↔B 25 分）：

```bash
# R1：E-A，窗口 600–640 -> 首计划 R1 = 阿岭 10:00
curl -s -X POST $B/api/reservations -H 'Content-Type: application/json' -d '{
  "operation_id":"OP-RSV-R1","package_no":"PKG-RA","service_date":"2026-12-06",
  "window_start_min":600,"window_end_min":640}'

# R2：E-B，窄窗口 600–620 -> 同一人串联时第二件最早 10:35 开始，
# 超出 R2 窗口（起始须 ≤10:10）；全局重排后：R1 改派阿禾 10:00，R2 阿岭 10:00
curl -s -X POST $B/api/reservations -H 'Content-Type: application/json' -d '{
  "operation_id":"OP-RSV-R2","package_no":"PKG-RB","service_date":"2026-12-06",
  "window_start_min":600,"window_end_min":620}'
curl -s $B/api/service-days/2026-12-06/plan | python3 -m json.tool
```

**故事 B：单件合规、却挤掉其他承诺的领件被拒。** 服务日 `2026-12-07` 有
Q1=E-A、Q2=E-B、Q3=E-C 三张窗口均为 600–640 的预约（路程矩阵见
`scripts/reservation_demo.py` 的 `TRAVELS`）；可行计划为阿岭 Q1@10:00、
阿禾 Q2@10:00 → Q3@10:25。

```bash
Q3=RSV-<PKG-Q3 的预约号，从 GET /api/reservations?service_date=2026-12-07 取>

# 坏钉选：Q3 固定给阿岭 10:20。单件看：窗口 10:00–10:40 容得下，
# 柜台->E-C 55 分、09:55 即到；但全局复核会把 Q1/Q2 挤爆 -> 409：
curl -s -i -X POST $B/api/reservations/$Q3/claim -H 'Content-Type: application/json' -d '{
  "operation_id":"OP-RCLM-BAD","courier_id":"C-LING","courier_name":"阿岭","start_min":620}'
# HTTP/1.1 409；detail.code = scheduled_claim_displaces_commitments
# detail.current_plan 给出当前可行计划与可改选的分钟。

# 合规钉选（取计划中 Q3 的 stop：阿禾 625）-> 200，返回 claim 与固定后计划：
curl -s -X POST $B/api/reservations/$Q3/claim -H 'Content-Type: application/json' -d '{
  "operation_id":"OP-RCLM-GOOD","courier_id":"C-HE","courier_name":"阿禾","start_min":625}'
CLAIM=<响应 claim.claim_no，形如 CLM-XXXXXXXXXXXX>

# 签收仍走原入口扫码与代收规则（零元件无需现金/班次）：
curl -s -X POST $B/api/claims/$CLAIM/sign -H 'Content-Type: application/json' -d '{
  "operation_id":"OP-SIGN-Q3","scanned_entrance_id":"E-C"}'
# 响应 reservation.status=signed；GET /api/service-days/2026-12-07/plan
# 中 Q3 仍是 kind=fixed、10:25–10:35 的占用。
```

固定领件的服务端校验顺序：预约存在且 `booked` → `start_min` 完整落在居民
窗口（否则 422 `fixed_start_outside_window`）→ 送件员当日有出勤段
（409 `courier_not_on_duty`）且时刻在其出勤区间（422
`fixed_start_outside_shift`）→ 件在柜且无有效领件单、预约入口当前仍是唯一
去处 → **把该件以 `(本人, start_min)` 作为硬固定任务加入，对当日全部有效
预约重新求解**；只有剩余集合仍可一起履行才在同一事务内创建 `claims` 领件单
（入口=预约固定路线入口，记录领取时门牌/版本）、置件 `claimed`、预约
`fixed` 并写审计；否则 409 `scheduled_claim_displaces_commitments` 且事务
回滚，不产生领件单、不改预约/件状态。

### 8.5 取消、退回与旧入口

- 柜员取消**尚未领走**的预约：`POST /api/reservations/{no}/cancel`
  （body 带 `operation_id`、可选 `reason`）→ `cancelled/clerk`，占用立即
  释放，计划重算；对已 `fixed` 的预约调用返回 409 `reservation_already_fixed`
  并引导走原领件单退回；重复取消 409 `reservation_already_cancelled`。
- 预约件领取后**实物退回**仍走既有
  `POST /api/claims/{claim_no}/return`（原因照填）。系统在同一事务内把关联
  预约置为 `cancelled/returned`、解除人/时刻固定、释放该十分钟；件按原领件
  入口重算去处并回到柜中（可能变为待确认）。居民若仍需上门须**重新办理
  预约**；退回后该件不再有有效预约，旧领件入口恢复可用。
- 已签收继续走 `POST /api/claims/{claim_no}/sign` 的原三条件与代收现金校验
  （第 4.5、5 节不变）；签收成功把预约置 `signed`，其固定十分钟与路线入口
  作为硬占用保留在当日计划中。代收预约件的签收同样必须带等额实收与本人未结
  班次，现金事实与预约/派程互不误改。
- 未预约件全程走旧 `/api/packages/{no}/claim` 等原流程，**不进入**预约运力
  核算；预约件走旧入口一律 409
  `package_has_reservation_use_scheduled_claim`。

### 8.6 门牌版发布联动

`POST /api/versions` 成功事务内，除既有在柜件重算外，还对所有
`booked/fixed` 预约逐条从其**固定路线入口**沿当前全部接替关系判定：

- 该入口仍是「唯一可送达终点且身份相同」（入口 id 不变；纯换门牌文字也算）：
  预约继续有效，发布回执 `reservation_invalidations=[]`；
- 失去条件且为 `booked`：预约置 `cancelled/address_changed`，原因写入
  `cancel_reason` 与 `reservation_audit`，未领占用立即释放；发布响应
  `reservation_invalidations[].action=cancelled_commitment_released`；
- 失去条件但为 `fixed`（实物在送件员手上、领件单仍 active）：预约状态保持
  `fixed`、`address_status=lost` 并留痕，原固定人/时刻/入口继续作为硬任务
  占据派程（`action=fixed_arrangement_retained_until_return`）；之后旧单签收
  仍按原规则收到 `sign_destination_changed`/`scan_entrance_mismatch`，
  退回时按 8.5 取消预约；
- `signed` 预约不重估、占用永不释放。

拒绝/取消/退回/发布联动都只改各自聚合：不会误改其他件的预约、领件单或
代收现金事实；所有新写操作与既有写操作共用 `write_ops` 幂等表、
`event_log.seq` 受理序号与 `BEGIN IMMEDIATE` 串行写事务。

### 8.7 并发与持久化

- 配置登记、预约受理、取消、固定领件全部经 `execute_write` 在
  `BEGIN IMMEDIATE` 事务内完成；求解读的是本事务内的最新已提交状态，写锁把
  并发受理排成唯一顺序，因此「并发预约与领取也要守住已受理承诺」由
  「串行提交 + 每次全量复核」保证。`tests/test_reservation_flow.py` 的线程
  用例实测：8 线程同件并发预约恰好 1 张成功、7 张
  `reservation_already_exists`；8 线程同预约并发固定领件恰好 1 张发单、
  7 张 `reservation_already_fixed`；两件运力竞争的并发新承诺恰好一成一拒。
- 全部状态在 SQLite（`service_days / service_courier_schedules /
  travel_times / reservations / reservation_audit`），后端无内存态；
  `scripts/run_reservation_demo.sh` 的重启核对验证同一库文件重启后预约状态、
  固定人/分钟、冻结标志与计划一致性。

---

## 9. 面单水损事故：临签换回正式件号（身份核对案件）

### 9.1 业务口径与组合判定

代收点一组包裹的纸单面单进水，实物与入柜记录（`packages` 正式件号）同批但
对应关系未知。柜员把实物留在柜内、每件贴一张临签，按残存线索登记每张临签
**可能对应**的正式件号；核清一张就把该临签换回正式件号并让该件恢复派送，
分不清的继续留柜。

形式化地，案件有两侧各 `n` 个点：临签集合 `T`（`incident_tags`）与正式
件号全集 `P`（`incident_packages`），候选清单是二分图边。组内每个件号
必须恰好用一次，因此任意时刻的状态必须能扩展成一个**完美匹配**；已完成的
换签是固定边，从残图中移除对应两侧后再求解。

三条判定口径（`app/incidents.py`，Kuhn 增广 + 强制边测试，组规模为小规模）：

1. **生效条件**：开案与每次成批更正后，「已换签固定对 + 未换临签当前候选」
   仍存在完美匹配，否则整批拒绝、不写任何状态
   （`409 incident_no_complete_matching` /
   `409 candidate_correction_no_complete_matching`）。
2. **查询口径**：每张未换临签的 `possible_package_nos` 只包含**能出现在至少
   一种完整对应中**的件号——对每条候选边强制配对后看剩余残图是否仍有完美
   匹配；仅仅出现在原始 `candidate_package_nos` 里不算数。若恰有一个，
   同时给出 `forced_package_no`。
3. **换签口径**：提交 `(tag, package)` 时，先算该临签在当前残图中的全部
   可行伙伴：伙伴集合恰为 `{package}`（即**所有**完整对应都配成同一对）才
   登记换签；`package` 不在可行集合 → `409 swap_pair_not_in_complete_matching`；
   有多个可行伙伴 → `409 swap_pair_not_unanimous`（错误体带回
   `possible_package_nos` 供柜员补线索）。

**扣留生命周期**：开案时组内每个 `incident_packages.hold_state='detained'`
（另有部分唯一索引保证同一件至多一个 active 扣留）；换签成功的那件置
`released` 并记下 `swapped_tag_no/swap_seq/swapped_at`，扣留闸门随即放行；
全部临签换完，`incidents.status=completed`。已换临签 `state=swapped`、
候选清单冻结；换签行有 `UNIQUE(incident_no,tag_no)` 与
`UNIQUE(incident_no,package_no)`，从数据层保证位置不可改写、不可重用。
同一正式件号在旧案解扣后可被新案件再次纳入（新 `incident_no`、新临签编号），
其 `incident_memberships` 保留全部案件历史。

**入案资格**（开案事务内逐条校验，失败整案回滚）：件存在；`packages.status`
为 `claimable` 或 `awaiting_confirmation`（仍在柜）；非 `signed`、无
`active` 领件单（实物不在送件员手上）；当前没有 `detained` 案件行。
请求侧还要求：件号全集不重复、临签编号批内不重复且全局不跨案复用、
`len(package_nos)==len(tags)`、每张临签候选非空且不重复、候选全部属于
本案件号全集。

### 9.2 与既有办理流程的联动

- **开案即取消旧预约**：事务内把组内全部 `booked` 预约置
  `cancelled / cancel_kind=case_detention /
  cancel_reason_code=water_label_incident_hold`，原因写明事故编号与受理
  序号并写 `reservation_audit`；这些预约本就是求解任务，取消后当日计划自动
  释放运力。`fixed/signed` 预约对应的件已不在柜，入案资格本身排除。
  **旧预约永不恢复**；居民仍需上门要重新预约。
- **三类派件入口加扣留闸门**（均在各自 `BEGIN IMMEDIATE` 事务内重读最新
  扣留状态）：旧领件 `POST /api/packages/{no}/claim`、新建预约
  `POST /api/reservations`、预约固定领件
  `POST /api/reservations/{no}/claim` 命中扣留一律
  `409 package_detained_by_incident`（错误体带 `incident_no`）；
  签收 `POST /api/claims/{no}/sign` 也有防御性闸门。
- **不拦截的办理**：`POST /api/versions` 门牌发布仍对在柜件重算去处
  （被扣留件照常重算）；`POST /api/packages/{no}/confirm` 去处确认在扣留
  期间照常受理并可把件从待确认转为可领——但确认只改去处，**不解扣**，
  未换签前领取仍被闸门拒绝。
- **换签后按届时规则继续**：换签不改 `packages.status/anchor_entrance_id`；
  解扣件走原 `GET /api/packages/{no}` 的实时 resolution：唯一去处则可经
  旧领件入口（或其预约，若之后重新预约）领取，签收三条件与代收现金规则
  完全不变；多去处/缺口仍需先确认。原入柜、领退、签收、代收现金记录的
  表与查询口径不变。
- **并发与持久化**：开案、更正、换签与领件全部复用 `execute_write` 的
  `operation_id` 幂等表、`event_log.seq` 与 `BEGIN IMMEDIATE` 串行写事务；
  换签/更正/开案在锁内重算匹配，因此并发交错只有唯一提交顺序，且任何成功
  派件对应的实物在提交当时必未被扣留。所有案件状态在
  `incidents / incident_packages / incident_tags /
  incident_candidate_revisions / incident_swaps / incident_audit` 六张表，
  后端无内存态；重启后可继续未办完的案件（一键脚本第三阶段即演示）。

### 9.3 开案报文

`POST /api/incidents`（写操作必带 `operation_id`，沿用幂等/哈希/`seq` 约定）：

```json
{
  "operation_id": "OP-CASE-WATER-20261206-01",
  "incident_no": "AC-WATER-20261206-01",
  "operator": "counter-林",
  "note": "代收点面单进水事故：5 件面单损毁，实物留柜贴临签核对",
  "package_nos": ["PKG-INC-A", "PKG-INC-B", "PKG-INC-C", "PKG-INC-D", "PKG-INC-E"],
  "tags": [
    {"tag_no": "LT-W-01", "candidate_package_nos": ["PKG-INC-A", "PKG-INC-B"],
     "clue": "残签边缘可见 11/12 号段墨迹"},
    {"tag_no": "LT-W-02", "candidate_package_nos": ["PKG-INC-A", "PKG-INC-B", "PKG-INC-C"],
     "clue": "水损最重：残片同时露出 11、12、13 三个号段"},
    {"tag_no": "LT-W-03", "candidate_package_nos": ["PKG-INC-A", "PKG-INC-B", "PKG-INC-D"],
     "clue": "残签上有代收标签残角"},
    {"tag_no": "LT-W-04", "candidate_package_nos": ["PKG-INC-B", "PKG-INC-D"],
     "clue": "残签可见两位数字，疑似 12 或 14"},
    {"tag_no": "LT-W-05", "candidate_package_nos": ["PKG-INC-E"],
     "clue": "残存门牌『青梧巷16号』字迹尚可辨认"}
  ]
}
```

成功响应含 `incident`（完整案件视图）与 `cancelled_reservations`
（本次取消的旧预约明细）。典型失败码：

| HTTP | code | 含义 |
|---|---|---|
| 404 | `package_not_found` | 件号不存在 |
| 409 | `incident_exists` | 事故编号已开案（换编号或用原 operation_id 重放） |
| 409 | `incident_tag_reused` | 临签编号已用于其他案件 |
| 409 | `package_signed_not_eligible` / `package_not_in_cabinet` / `package_has_active_claim` | 件已签收 / 在送件员手上 / 有有效领件单 |
| 409 | `package_detained_by_another_incident` | 件正被其他案件扣留（带 `existing_incident_no`） |
| 422 | `tag_package_count_mismatch` / `duplicate_case_package` / `duplicate_tag` / `duplicate_candidate_package` / `empty_candidate_list` | 数量不等或重复 |
| 422 | `candidate_not_in_case_package_set` | 候选件号不在本案全集 |
| 409 | `incident_no_complete_matching` | 候选图无完整一一对应，整案未写入（错误体带每张签的 `possible_package_nos`） |

### 9.4 查询：案件当前候选 / 可行边 / 已完成换签；按件查扣留

```bash
B=http://127.0.0.1:8017

# 案件详情（核心查询）：tags[].candidate_package_nos 是登记的原始清单，
# tags[].possible_package_nos 才是「能出现在至少一种完整对应中」的件号。
curl -s $B/api/incidents/AC-WATER-20261206-01 | python3 -m json.tool

# 案件列表 / 按件反查 / 按状态过滤
curl -s "$B/api/incidents?package_no=PKG-INC-C" | python3 -m json.tool
curl -s "$B/api/incidents?status=active" | python3 -m json.tool

# 按件查当前是否扣留、对应案件与全部案件组内位置历史
curl -s $B/api/packages/PKG-INC-C/detention | python3 -m json.tool
# 件详情里也内嵌 incident_detention（当前扣留摘要，null=未扣留）
curl -s $B/api/packages/PKG-INC-C | python3 -c "import json,sys;print(json.load(sys.stdin)['incident_detention'])"
```

案件视图关键字段：`status`（`active|completed`）、`matching`
（`complete_one_to_one / open_tag_count / detained_package_count /
swapped_count`）、`packages[]`（每件 `hold_state`、`swapped_tag_no`、
实时 `package_status`）、`tags[]`（`state`、原始候选、`possible_package_nos`、
`forced_package_no`、已换回件号、`revisions[]` 候选版本）、`swaps[]`
（含 `seq/operation_id/operator/at`）、`cancelled_reservations[]`、`audit[]`。

上例在开案后查询，`LT-W-02` 的视图为：

```json
{
  "tag_no": "LT-W-02",
  "state": "open",
  "candidate_package_nos": ["PKG-INC-A", "PKG-INC-B", "PKG-INC-C"],
  "possible_package_nos": ["PKG-INC-C"],
  "forced_package_no": "PKG-INC-C"
}
```

### 9.5 成批更正候选清单

`POST /api/incidents/{incident_no}/candidate-corrections` 整单替换每条
指定临签的候选清单；只允许针对 `state=open` 的临签，每条 `reason` 必填
（≥2 字，记明线索或更正原因），同一批内临签不得重复。服务端用更正后的
全量候选（未在本批出现的临签沿用当前清单）连同既有换签重算完美匹配：

```bash
curl -s -X POST $B/api/incidents/AC-WATER-20261206-01/candidate-corrections \
  -H 'Content-Type: application/json' -d '{
  "operation_id": "OP-CORR-1",
  "operator": "counter-林",
  "corrections": [
    {"tag_no": "LT-W-04", "candidate_package_nos": ["PKG-INC-D"],
     "reason": "残签烘干后显出『14』片段，与 PKG-INC-D 纸单青梧巷14号一致"},
    {"tag_no": "LT-W-03", "candidate_package_nos": ["PKG-INC-A", "PKG-INC-B"],
     "reason": "代收标签残角排除 D，只余 A/B 号段"}
  ]}' | python3 -m json.tool
```

失败码：`404 incident_tag_not_found`、`409
tag_already_swapped_candidates_locked`（已换签不可更正）、`409
correction_reuses_swapped_position`（新候选引用已被换签占据的件号位置）、
`422 duplicate_correction_tag / correction_reason_required /
candidate_not_in_case_package_set`、`409
candidate_correction_no_complete_matching`（整批回滚；错误体带
`proposed[].possible_package_nos`）。每次成功更正给该签追加一条
`incident_candidate_revisions`（revision 递增，`seq` 为受理序号），
响应带 `possible_after` 快照。

### 9.6 换签：唯一一致才登记，成功即解扣

```bash
# 错误示范 1：T2→A 虽在原始候选里，但没有任何完整对应支持 -> 409
curl -s -i -X POST $B/api/incidents/AC-WATER-20261206-01/swaps \
  -H 'Content-Type: application/json' -d '{
  "operation_id": "OP-SWAP-T2-A", "tag_no": "LT-W-02", "package_no": "PKG-INC-A"}'
# HTTP/1.1 409；detail.code = swap_pair_not_in_complete_matching
# detail.possible_package_nos = ["PKG-INC-C"]

# 错误示范 2：T1→A 能出现在某些完整对应，但 A/B 两种对应并存 -> 409
curl -s -i -X POST $B/api/incidents/AC-WATER-20261206-01/swaps \
  -H 'Content-Type: application/json' -d '{
  "operation_id": "OP-SWAP-T1-A", "tag_no": "LT-W-01", "package_no": "PKG-INC-A"}'
# 409 swap_pair_not_unanimous；detail.possible_package_nos = ["PKG-INC-A","PKG-INC-B"]

# 正确：所有完整对应都把 LT-W-02 与 PKG-INC-C 配成同一对 -> 200
curl -s -X POST $B/api/incidents/AC-WATER-20261206-01/swaps \
  -H 'Content-Type: application/json' -d '{
  "operation_id": "OP-SWAP-T2-C", "tag_no": "LT-W-02", "package_no": "PKG-INC-C",
  "note": "结合整组一一对应，C 是唯一可能件号"}' | python3 -m json.tool
```

成功响应含 `swap`（含全局受理 `seq`）、`released_package_no`、
`case_completed` 与最新 `incident` 视图；同一临签再换（新 `operation_id`）
返回 `409 tag_already_swapped`，同一件号位置再被其他临签使用返回
`409 package_position_already_swapped`；同一 `operation_id` 原样重放仍走
统一幂等通道返回首次结果（`X-Idempotent-Replay: true`）。

解扣后该件立即按现有规则办理（无需案件侧再改状态）：

```bash
# C 的去处 E-WC 唯一 -> 阿禾领取，再扫 E-WC 签收（零元件无需现金/班次）
curl -s -X POST $B/api/packages/PKG-INC-C/claim -H 'Content-Type: application/json' -d '{
  "operation_id": "OP-CLAIM-C", "courier_id": "C-HE", "courier_name": "阿禾"}'
CLM_C=<响应 claim.claim_no>
curl -s -X POST $B/api/claims/$CLM_C/sign -H 'Content-Type: application/json' -d '{
  "operation_id": "OP-SIGN-C", "scanned_entrance_id": "E-WC"}'
```

若解扣件的去处仍多候选/缺链路（例如本剧本的 E 曾被 E-WE 一拆二），
领取会按原规则收到 `409 not_claimable`，须先
`POST /api/packages/PKG-INC-E/confirm` 确认入口；若该件是代收件，签收仍
按第 5 节带等额实收与本人未结班次。

### 9.7 完整可复跑示例

```bash
# 一键（重置 data/incident_demo.db → 启动 8017 → 74 项剧本断言 →
#       重启同一库 → 40 项 --verify 续办与新案件核对）
bash scripts/run_incident_demo.sh

# 或先自行启动后端，再分两阶段运行：
DELIVERY_DB=data/incident_demo.db python -m uvicorn app.main:app --port 8017 &
python scripts/incident_demo.py --base-url http://127.0.0.1:8017
# 杀掉并重启同一数据库后：
python scripts/incident_demo.py --base-url http://127.0.0.1:8017 --verify

# 并发（自动起独立临时库后端，含 [E] 水损段落）：
python scripts/concurrency_check.py --port 8012

# 回归：
python -m unittest tests.test_incident_flow -v
```

剧本使用的组合矩阵刻意让头条临签 `LT-W-02` 表面有 3 个候选而被整组唯一
强制；运行输出会逐张打印候选矩阵、可行边推理、每次 409 回执与留柜件的
拦截结果，可直接对照本节规则。

