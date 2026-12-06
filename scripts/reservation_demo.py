#!/usr/bin/env python3
"""预约承诺与派件安排 · 可复跑剧本（纯标准库 HTTP 客户端）。

演示题目要求的两个核心故事：

  故事 A（换人才能接下第二张预约）：
      服务日 2026-12-06，R1（青梧巷A号，窗口 10:00–10:40）单独承诺时，
      计划把它排在阿岭 10:00；随后 R2（青梧巷B号，窄窗口 10:00–10:20）
      也要预约。两人同员串联在路程与窗口下不可行，系统重新求解后把
      **已承诺的 R1 改派阿禾 10:00**、R2 由阿岭 10:00 办理，两张承诺同时成立。

  故事 B（单件看似可行、实则挤掉其他承诺的领件被拒）：
      服务日 2026-12-07，Q1/A、Q2/B、Q3/C 三张预约，可行计划为
      阿岭做 Q1@10:00，阿禾先做 Q2@10:00 再到 C 入口做 Q3@10:25。
      送件员尝试把 Q3 固定给阿岭 10:20——该钉选对 Q3 单件完全合规
      （在其窗口内、赶得到），但会把 Q1/Q2 挤到同一人且时间不成立；
      预约领件接口返回 409 scheduled_claim_displaces_commitments，
      不发领件单、不改任何状态。改用计划中的阿禾 10:25 钉选则成功，
      随后按原扫码规则签收，十分钟占用保留在当日派程中。

  附加场景 C（门牌版联动）：
      服务日 2026-12-08 的 D 入口预约在 v2 门牌表中被一拆二，
      未领走的预约被自动取消承诺并释放占用，回执说明原因。

用法：
    python scripts/reservation_demo.py --base-url http://127.0.0.1:8015
    python scripts/reservation_demo.py --base-url http://127.0.0.1:8015 --verify

配合 scripts/run_reservation_demo.sh 可一键「重置库 → 启动 → 剧本 → 重启 → 核对」。
所有门牌、件号、入口、人员均为虚构。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from typing import Any

PASS = 0
FAIL = 0


def check(cond: bool, label: str, detail: Any = None) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {label}")
    else:
        FAIL += 1
        print(f"  ❌ {label}")
        if detail is not None:
            print("     实际返回：", json.dumps(detail, ensure_ascii=False)[:1200])


def banner(title: str) -> None:
    print("\n" + "=" * 84)
    print("▶ " + title)
    print("=" * 84)


def section(title: str) -> None:
    print("\n" + "-" * 84)
    print("· " + title)
    print("-" * 84)


class Api:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body: dict[str, Any] | None = None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {}), resp.headers
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return e.code, payload, e.headers

    def post(self, path: str, body: dict[str, Any]):
        return self.call("POST", path, body)

    def get(self, path: str):
        return self.call("GET", path)

    @staticmethod
    def detail(resp: dict[str, Any]) -> dict[str, Any]:
        return resp.get("detail", resp)


# 虚构数据 -------------------------------------------------------------------

DATE_A = "2026-12-06"   # 故事 A
DATE_B = "2026-12-07"   # 故事 B
DATE_C = "2026-12-08"   # 门牌联动
CTR = "CTR-MAIN"
EA, EB, EC, ED = "E-A", "E-B", "E-C", "E-D"

ENTRIES_V1 = [
    {"entrance_id": EA, "house_number": "青梧巷预约A号"},
    {"entrance_id": EB, "house_number": "青梧巷预约B号"},
    {"entrance_id": EC, "house_number": "青梧巷预约C号"},
    {"entrance_id": ED, "house_number": "青梧巷预约D号"},
]

COURIERS = [
    {"courier_id": "C-LING", "courier_name": "阿岭", "start_min": 540, "end_min": 720,
     "depart_counter_id": CTR, "return_counter_id": CTR},
    {"courier_id": "C-HE", "courier_name": "阿禾", "start_min": 540, "end_min": 720,
     "depart_counter_id": CTR, "return_counter_id": CTR},
]

# 已用求解器验证的有向路程矩阵（分钟）。A->柜台略短于柜台->A，演示往返可不同。
TRAVELS = [
    {"from_node": CTR, "to_node": EA, "minutes": 15},
    {"from_node": EA, "to_node": CTR, "minutes": 12},
    {"from_node": CTR, "to_node": EB, "minutes": 40},
    {"from_node": EB, "to_node": CTR, "minutes": 40},
    {"from_node": CTR, "to_node": EC, "minutes": 55},
    {"from_node": EC, "to_node": CTR, "minutes": 55},
    {"from_node": CTR, "to_node": ED, "minutes": 20},
    {"from_node": ED, "to_node": CTR, "minutes": 18},
    {"from_node": EA, "to_node": EB, "minutes": 25},
    {"from_node": EB, "to_node": EA, "minutes": 25},
    {"from_node": EB, "to_node": EC, "minutes": 15},
    {"from_node": EC, "to_node": EB, "minutes": 15},
    {"from_node": EA, "to_node": EC, "minutes": 40},
    {"from_node": EC, "to_node": EA, "minutes": 40},
    {"from_node": EA, "to_node": ED, "minutes": 18},
    {"from_node": ED, "to_node": EA, "minutes": 18},
    {"from_node": EB, "to_node": ED, "minutes": 22},
    {"from_node": ED, "to_node": EB, "minutes": 22},
    {"from_node": EC, "to_node": ED, "minutes": 12},
    {"from_node": ED, "to_node": EC, "minutes": 12},
]


def stop_of(plan: dict[str, Any], rno: str):
    for route in plan.get("routes", []):
        for st in route["stops"]:
            if st["reservation_no"] == rno:
                return route["courier_id"], route["courier_name"], st
    return None


def print_plan(api: Api, date: str, title: str) -> dict[str, Any]:
    st, body, _ = api.get(f"/api/service-days/{date}/plan")
    assert st == 200, (st, body)
    plan = body["plan"]
    print(f"\n  📋 {title}（{date}，feasible={plan['feasible']}）")
    for route in plan["routes"]:
        if not route["stops"]:
            continue
        print(f"    送件员 {route['courier_name']}（{route['courier_id']}） "
              f"出勤 {route['shift_start_clock']}–{route['shift_end_clock']}，"
              f"出发/返回柜台 {route['depart_counter_id']}")
        for i, stp in enumerate(route["stops"], 1):
            tag = "固定" if stp["fixed"] else "可重排"
            print(
                f"      {i}. {stp['reservation_no']} {stp['package_no']} @ {stp['entrance_id']}"
                f"  [{tag}] 上门 {stp['visit_start_clock']}–{stp['visit_end_clock']}"
                f"（窗口 {stp['window_start_clock']}–{stp['window_end_clock']}）"
                f"  腿程 {stp['leg_travel_min']}分(自{stp['prev_node']})"
                f"  到达 {stp['arrival_clock']} 等待 {stp['wait_min']}分"
            )
        print(f"      → 返回 {route['return_counter_id']} 到达 "
              f"{route['return_arrival_clock']}（余量 {route['back_slack_min']} 分）")
    return plan


def setup_world(api: Api) -> None:
    banner("0. 健康检查与门牌首版")
    st, h, _ = api.get("/health")
    check(st == 200 and h.get("status") == "ok", "GET /health 正常", h)
    print(f"   数据库：{h.get('db')}；现行门牌版 v{h.get('current_version')}")

    st, r, _ = api.post("/api/versions", {
        "operation_id": "RSV-DEMO-PUB-V1", "operator": "counter-林（柜台小林）",
        "base_version": 0, "note": "预约剧本首版：A/B/C/D 四个实体入口",
        "entries": ENTRIES_V1,
    })
    check(st == 200 and r.get("current_version") == 1, "发布门牌表 v1（A/B/C/D）", api.detail(r))

    for date, op in [(DATE_A, "RSV-DEMO-CFG-A"), (DATE_B, "RSV-DEMO-CFG-B"),
                     (DATE_C, "RSV-DEMO-CFG-C")]:
        st, r, _ = api.post(f"/api/service-days/{date}/config", {
            "operation_id": op, "operator": "counter-林",
            "couriers": COURIERS, "travels": TRAVELS,
        })
        check(st == 200 and not r["config"]["config_frozen"],
              f"登记 {date} 出勤日程（2 人）与 {len(TRAVELS)} 条有向路程", api.detail(r))


def story_a(api: Api) -> None:
    banner("故事 A：已承诺的 R1 需要换人，才能同时接下 R2")
    for pkg, paper, op in [
        ("PKG-RA", "青梧巷预约A号", "RSV-DEMO-IN-RA"),
        ("PKG-RB", "青梧巷预约B号", "RSV-DEMO-IN-RB"),
    ]:
        st, r, _ = api.post("/api/packages", {
            "operation_id": op, "package_no": pkg, "paper_number": paper})
        check(st == 200 and r["package"]["status"] == "claimable",
              f"入柜 {pkg}（{paper}）且唯一可送达", api.detail(r))

    section("A1. 受理 R1：窗口 10:00–10:40（600–640）")
    st, r, _ = api.post("/api/reservations", {
        "operation_id": "RSV-DEMO-R1", "operator": "counter-林",
        "package_no": "PKG-RA", "service_date": DATE_A,
        "window_start_min": 600, "window_end_min": 640,
    })
    check(st == 200, "R1 预约承诺成立", api.detail(r))
    r1 = r["reservation"]["reservation_no"]
    check(r["reservation"]["status"] == "booked", "R1 状态 booked（未领走、可重排）")
    plan1 = r["plan"]
    hit1 = stop_of(plan1, r1)
    check(hit1 is not None, "响应带回可行派程")
    r1_init_courier, r1_init_name, st1 = hit1
    check((r1_init_courier, st1["visit_start_min"]) == ("C-LING", 600),
          f"R1 单独时的首选计划：{r1_init_name} {st1['visit_start_clock']} 上门",
          {"courier": r1_init_courier, "start": st1["visit_start_min"]})
    print_plan(api, DATE_A, "R1 承诺后的初始计划")

    section("A2. 受理 R2：窄窗口 10:00–10:20（600–620），入口 E-B")
    st, r, _ = api.post("/api/reservations", {
        "operation_id": "RSV-DEMO-R2", "operator": "counter-林",
        "package_no": "PKG-RB", "service_date": DATE_A,
        "window_start_min": 600, "window_end_min": 620,
    })
    check(st == 200, "R2 预约承诺成立（系统重排后两张同时可行）", api.detail(r))
    r2 = r["reservation"]["reservation_no"]
    check(r["config_frozen"] is True, "当日首张预约已受理：日程与路程配置已冻结")

    plan2 = print_plan(api, DATE_A, "R2 加入后的联合计划（R1 已被重新分配）")
    h1 = stop_of(plan2, r1)
    h2 = stop_of(plan2, r2)
    check(h1 is not None and h2 is not None, "联合计划同时包含 R1 与 R2")
    r1_new_courier, r1_new_name, st1b = h1
    r2_courier, r2_name, st2 = h2
    check(r1_new_courier != r1_init_courier or st1b["visit_start_min"] != st1["visit_start_min"],
          f"已承诺的 R1 被调整：{r1_init_name}@{st1['visit_start_clock']} → "
          f"{r1_new_name}@{st1b['visit_start_clock']}（换人/换时刻）")
    check(r1_new_courier == "C-HE" and st1b["visit_start_min"] == 600,
          "R1 改派阿禾（C-HE）10:00", {"got": (r1_new_courier, st1b["visit_start_min"])})
    check(r2_courier == "C-LING" and st2["visit_start_min"] == 600,
          "R2 由阿岭（C-LING）10:00 办理", {"got": (r2_courier, st2["visit_start_min"])})
    check(plan2["feasible"], "联合计划 feasible=true：两人都能在出勤结束前返回柜台")

    section("A3. 预约件不能走旧领件入口")
    st, r, _ = api.post("/api/packages/PKG-RB/claim", {
        "operation_id": "RSV-DEMO-OLD-CLAIM", "courier_id": "C-LING", "courier_name": "阿岭"})
    check(st == 409 and api.detail(r)["code"] == "package_has_reservation_use_scheduled_claim",
          "旧领件入口领取预约件被拒并指向预约领件接口", api.detail(r))
    return r1, r2


def story_b(api: Api) -> dict[str, str]:
    banner("故事 B：看似符合单件、实际挤掉其他承诺的领件被拒绝")
    for pkg, paper, op in [
        ("PKG-Q1", "青梧巷预约A号", "RSV-DEMO-IN-Q1"),
        ("PKG-Q2", "青梧巷预约B号", "RSV-DEMO-IN-Q2"),
        ("PKG-Q3", "青梧巷预约C号", "RSV-DEMO-IN-Q3"),
    ]:
        st, r, _ = api.post("/api/packages", {
            "operation_id": op, "package_no": pkg, "paper_number": paper})
        check(st == 200, f"入柜 {pkg}", api.detail(r))

    qnos: dict[str, str] = {}
    for pkg, op in [("PKG-Q1", "RSV-DEMO-Q1"), ("PKG-Q2", "RSV-DEMO-Q2"),
                    ("PKG-Q3", "RSV-DEMO-Q3")]:
        st, r, _ = api.post("/api/reservations", {
            "operation_id": op, "operator": "counter-林", "package_no": pkg,
            "service_date": DATE_B, "window_start_min": 600, "window_end_min": 640})
        check(st == 200, f"{pkg} 预约承诺成立", api.detail(r))
        qnos[pkg] = r["reservation"]["reservation_no"]

    base = print_plan(api, DATE_B, "三张预约的可行计划")
    q3_plan = stop_of(base, qnos["PKG-Q3"])
    check(q3_plan is not None, "计划给出 Q3 的合规送件员与起始分钟", qnos)
    good_courier, good_name, good_stop = q3_plan
    print(f"\n  ℹ️  计划中 Q3（E-C）的合规钉选是：{good_name}（{good_courier}）"
          f" {good_stop['visit_start_clock']}")

    section("B1. 坏钉选：把 Q3 固定给阿岭 10:20（620）")
    print("     单件核对：Q3 窗口 10:00–10:40，10:20 开始、10:30 结束完整落在窗内；")
    print("     阿岭 09:00 出勤，柜台→E-C 路程 55 分，09:55 即到达，单件完全合规。")
    st, r, _ = api.post(f"/api/reservations/{qnos['PKG-Q3']}/claim", {
        "operation_id": "RSV-DEMO-RCLM-BAD", "courier_id": "C-LING",
        "courier_name": "阿岭", "start_min": 620})
    check(st == 409, "坏钉选被拒绝（HTTP 409）", {"status": st})
    d = api.detail(r)
    check(d["code"] == "scheduled_claim_displaces_commitments",
          "错误码 scheduled_claim_displaces_commitments", d)
    check("current_plan" in d, "错误体带回当前可行计划供改选", None)
    print(f"     拒绝原因：{d.get('message')}")
    print("     挤掉机制：Q3 固定在阿岭 10:20–10:30（E-C）后，")
    print("       · 此前若先办 Q2(E-B)：Q2 10:10 结束 + E-B→E-C 15 分 => 10:25 才到，赶不上 10:20；")
    print("       · 此后再办 Q2/Q1：E-C→E-B 15 分 => 10:45 后才开始，超出 10:40 窗口；")
    print("       · 于是 Q1(A)、Q2(B) 只能压给阿禾一人，而 A→B 串联使第二件 10:35 才开始，")
    print("         超出两件共同的窗口上界 10:40（起始须 ≤10:30）。")

    st, g, _ = api.get(f"/api/reservations/{qnos['PKG-Q3']}")
    check(st == 200 and g["status"] == "booked" and g.get("claim_no") is None,
          "拒绝后 Q3 仍是 booked、无领件单、固定事实未写入", g)
    st, p, _ = api.get("/api/packages/PKG-Q3")
    check(p["status"] == "claimable" and not [c for c in p["claims"] if c["status"] == "active"],
          "PKG-Q3 仍在柜且无有效领件单", {"status": p["status"]})

    section("B2. 合规钉选：按计划把 Q3 固定给阿禾 10:25（625）")
    st, r, _ = api.post(f"/api/reservations/{qnos['PKG-Q3']}/claim", {
        "operation_id": "RSV-DEMO-RCLM-GOOD", "courier_id": good_courier,
        "courier_name": good_name, "start_min": good_stop["visit_start_min"]})
    check(st == 200, f"合规领件成功（{good_name} {good_stop['visit_start_clock']}）", api.detail(r))
    claim_no = r["claim"]["claim_no"]
    fixed_cid = r["reservation"]["fixed_courier_id"]
    fixed_start = r["reservation"]["fixed_start_min"]
    check(r["reservation"]["status"] == "fixed", "预约转为 fixed 并关联领件单")
    check(r["claim"]["entrance_id"] == EC, f"领件单入口固定为预约路线入口 {EC}")
    check(r["plan"]["feasible"], "固定后剩余全部有效预约仍可一起履行")
    print(f"     领件单号：{claim_no}")

    section("B3. 沿用原扫码签收规则签收 Q3（零代收），占用十分钟保留")
    st, r, _ = api.post(f"/api/claims/{claim_no}/sign", {
        "operation_id": "RSV-DEMO-SIGN-Q3", "scanned_entrance_id": EC})
    check(st == 200 and r["claim"]["status"] == "signed", "扫 E-C 签收成功", api.detail(r))
    check(r["reservation"]["status"] == "signed", "预约转为 signed")
    plan_after = print_plan(api, DATE_B, "签收后的当日派程（Q3 十分钟占用仍在）")
    hq3 = stop_of(plan_after, qnos["PKG-Q3"])
    check(hq3 is not None and hq3[0] == fixed_cid
          and hq3[2]["fixed"] and hq3[2]["visit_start_min"] == fixed_start,
          f"Q3 仍以固定占用（{fixed_cid} {hq3[2]['visit_start_clock']}–"
          f"{hq3[2]['visit_end_clock']}）出现在派程中，供其他预约排程")

    section("B4. 柜员取消尚未领走的 Q1，释放其占用")
    st, r, _ = api.post(f"/api/reservations/{qnos['PKG-Q1']}/cancel", {
        "operation_id": "RSV-DEMO-CANCEL-Q1", "reason": "居民临时改期，柜员取消"})
    check(st == 200 and r["reservation"]["status"] == "cancelled"
          and r["reservation"]["cancel_kind"] == "clerk", "Q1 柜员取消成功", api.detail(r))
    st, p, _ = api.get(f"/api/service-days/{DATE_B}/plan")
    plan_c = p["plan"]
    check(stop_of(plan_c, qnos["PKG-Q1"]) is None, "取消后计划不再包含 Q1")
    check(stop_of(plan_c, qnos["PKG-Q2"]) is not None, "Q2 等其他预约不受影响")
    return qnos


def story_c(api: Api) -> None:
    banner("场景 C：门牌版发布后，入口失去唯一去处的未领预约被自动取消")
    st, r, _ = api.post("/api/packages", {
        "operation_id": "RSV-DEMO-IN-DP", "package_no": "PKG-DP",
        "paper_number": "青梧巷预约D号"})
    check(st == 200, "D 入口件入柜", api.detail(r))
    st, r, _ = api.post("/api/reservations", {
        "operation_id": "RSV-DEMO-RD", "operator": "counter-林",
        "package_no": "PKG-DP", "service_date": DATE_C,
        "window_start_min": 600, "window_end_min": 700})
    check(st == 200, "D 日预约承诺成立", api.detail(r))
    rd = r["reservation"]["reservation_no"]
    check(r["reservation"]["entrance_id"] == ED, "预约固定路线入口为 E-D")

    section("C1. 发布 v2：E-D 一拆二为 E-D1 / E-D2（其他入口身份不变）")
    st, r, _ = api.post("/api/versions", {
        "operation_id": "RSV-DEMO-PUB-V2", "operator": "counter-林", "base_version": 1,
        "note": "D 号入口一拆二",
        "entries": [
            {"entrance_id": EA, "house_number": "青梧巷预约A号"},
            {"entrance_id": EB, "house_number": "青梧巷预约B号"},
            {"entrance_id": EC, "house_number": "青梧巷预约C号"},
            {"entrance_id": "E-D1", "house_number": "青梧巷预约D号"},
            {"entrance_id": "E-D2", "house_number": "青梧巷预约D附1号"},
        ],
        "removals": [{"entrance_id": ED, "successor_ids": ["E-D1", "E-D2"]}],
    })
    check(st == 200, "v2 发布成功", api.detail(r))
    inv = {x["reservation_no"]: x for x in r.get("reservation_invalidations", [])}
    check(rd in inv and inv[rd]["action"] == "cancelled_commitment_released",
          "发布回执点名 RD：承诺取消、占用释放", r.get("reservation_invalidations"))

    st, g, _ = api.get(f"/api/reservations/{rd}")
    check(st == 200 and g["status"] == "cancelled"
          and g["cancel_kind"] == "address_changed",
          "RD 状态 cancelled / cancel_kind=address_changed", g)
    check("E-D" in (g.get("cancel_reason") or ""), "取消原因说明原入口失去唯一去处",
          g.get("cancel_reason"))
    st, p, _ = api.get("/api/packages/PKG-DP")
    check(p["status"] == "awaiting_confirmation",
          "件按新链路重算为待确认（两个候选入口），等待柜员确认")
    # 其他日期、其他入口身份未变的预约不受本次发布影响。
    st, a, _ = api.get(f"/api/reservations?service_date={DATE_A}")
    check(all(x["status"] == "booked" for x in a["reservations"]),
          "D1 的 R1/R2 入口身份未变，预约继续有效")


def verify(api: Api) -> int:
    banner("重启后持久化核对（--verify）")
    failures = 0
    global PASS, FAIL

    def expect(cond: bool, label: str, detail: Any = None) -> None:
        nonlocal failures
        global PASS, FAIL
        if cond:
            PASS += 1
            print(f"  ✅ {label}")
        else:
            FAIL += 1
            failures += 1
            print(f"  ❌ {label}")
            if detail is not None:
                print("     ", json.dumps(detail, ensure_ascii=False)[:800])

    st, h, _ = api.get("/health")
    expect(st == 200, "后端重启后健康检查正常", h)

    st, a, _ = api.get(f"/api/reservations?service_date={DATE_A}")
    rsv_a = {x["package_no"]: x for x in a["reservations"]}
    expect(st == 200 and len(rsv_a) == 2, f"{DATE_A} 两张预约均在库", a)
    expect(rsv_a["PKG-RA"]["status"] == "booked", "R1(PKG-RA) 仍为 booked（未领走）")
    expect(rsv_a["PKG-RB"]["status"] == "booked", "R2(PKG-RB) 仍为 booked")
    st, p, _ = api.get(f"/api/service-days/{DATE_A}/plan")
    plan_a = p["plan"]
    r1 = rsv_a["PKG-RA"]["reservation_no"]
    h1 = stop_of(plan_a, r1)
    expect(plan_a["feasible"] and h1 is not None
           and h1[0] == "C-HE" and h1[2]["visit_start_min"] == 600,
          "重启后 D1 计划仍可行且 R1 保持改派阿禾 10:00", plan_a)

    st, b, _ = api.get(f"/api/reservations?service_date={DATE_B}")
    rsv_b = {x["package_no"]: x for x in b["reservations"]}
    expect(rsv_b["PKG-Q3"]["status"] == "signed", "Q3 预约为 signed")
    q3_fixed_cid = rsv_b["PKG-Q3"]["fixed_courier_id"]
    q3_fixed_start = rsv_b["PKG-Q3"]["fixed_start_min"]
    expect(q3_fixed_cid == "C-HE" and q3_fixed_start == 625,
           "Q3 固定安排（阿禾/10:25）持久保留",
           {"courier": q3_fixed_cid, "start": q3_fixed_start})
    claim_no = rsv_b["PKG-Q3"]["claim_no"]
    st, cl, _ = api.get(f"/api/claims/{claim_no}")
    expect(st == 200 and cl["status"] == "signed" and cl["entrance_id"] == EC,
          "Q3 领件单重启后仍为 signed 且入口 E-C", cl)
    expect(rsv_b["PKG-Q1"]["status"] == "cancelled"
           and rsv_b["PKG-Q1"]["cancel_kind"] == "clerk", "Q1 柜员取消状态持久")
    st, p, _ = api.get(f"/api/service-days/{DATE_B}/plan")
    hq3v = stop_of(p["plan"], rsv_b["PKG-Q3"]["reservation_no"])
    expect(p["plan"]["feasible"] and hq3v is not None
           and hq3v[0] == q3_fixed_cid and hq3v[2]["visit_start_min"] == q3_fixed_start
           and hq3v[2]["fixed"],
          "D2 重启后计划仍可行，且 Q3 签收占用与持久固定安排一致", p["plan"])

    st, c, _ = api.get(f"/api/reservations?service_date={DATE_C}")
    rsv_c = c["reservations"]
    expect(len(rsv_c) == 1 and rsv_c[0]["status"] == "cancelled"
           and rsv_c[0]["cancel_kind"] == "address_changed",
          "D3 门牌联动取消状态持久", rsv_c)

    for d in (DATE_A, DATE_B, DATE_C):
        st, cfg, _ = api.get(f"/api/service-days/{d}")
        expect(cfg["config_frozen"] is True, f"{d} 配置冻结标志持久")

    st, ev, _ = api.get("/api/events?limit=200")
    ops = [e["op_type"] for e in ev["events"]]
    for op in ("save_service_config", "create_reservation", "claim_reservation",
               "cancel_reservation", "publish_version", "sign_claim"):
        expect(op in ops, f"event_log 含受理操作 {op}")
    print(f"\n  重启核对失败数：{failures}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8015")
    parser.add_argument("--verify", action="store_true", help="重启后只做持久化核对")
    args = parser.parse_args()
    api = Api(args.base_url)

    if args.verify:
        failures = verify(api)
        print(f"\n{'🎉 重启核对全部通过' if failures == 0 else '⚠️ 存在核对失败'}；"
              f"PASS={PASS} FAIL={FAIL}")
        return 0 if failures == 0 else 1

    setup_world(api)
    story_a(api)
    story_b(api)
    story_c(api)
    banner(f"剧本完成：PASS={PASS} FAIL={FAIL}")
    if FAIL:
        print("⚠️ 有断言失败，请检查上方 ❌ 项与后端日志。", file=sys.stderr)
        return 1
    print("🎉 预约承诺与派件安排剧本全部通过。")
    print("   可继续用 curl 访问", args.base_url + "/docs 或查询 /api/service-days/2026-12-06/plan")
    return 0


if __name__ == "__main__":
    sys.exit(main())
