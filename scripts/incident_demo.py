#!/usr/bin/env python3
"""面单水损事故 · 临签换正式件号 · 可复跑剧本（纯标准库 HTTP 客户端）。

核心故事（题目要求的必演点）
----------------------------
代收点 5 件包裹面单进水，正式入柜记录为 PKG-INC-A..E，实物只能贴
LT-W-01..05 五张临签。柜员按残存线索登记的初始候选矩阵是：

    LT-W-01 -> [A, B]
    LT-W-02 -> [A, B, C]   ← 表面有 3 个候选的「问题临签」
    LT-W-03 -> [A, B, D]
    LT-W-04 -> [B, D]
    LT-W-05 -> [E]

组内实物与入柜记录确为同一批、每个正式件号必须恰用一次。由于 PKG-INC-C
只出现在 LT-W-02 的候选里（若 LT-W-02 不配 C，C 永远无法被覆盖），
**所有完整一一对应都把 LT-W-02 ↔ PKG-INC-C 配成同一对**：查询接口里
LT-W-02 的原始候选有 3 个，``possible_package_nos`` 却只有 ``[PKG-INC-C]``。

剧本依次演示：
  1. 开案：整组立即扣留、取消 A/B 原有未领取预约并释放运力；柜内 O1 照常领签；
  2. 两次错误换签被拒（一个配对不属于任何完整对应；一个能出现在某些对应但
     并非所有对应一致）；
  3. 唯一强配对 LT-W-02→C 换签成功，C 解扣并按原规则领取、扫码签收恢复派送；
     其余 A/B/D/E 仍被扣留（领取/新建预约均 409）；
  4. 扣留期间确认 E 的拆分去处、发布 v3 门牌；
  5. 成批更正：破坏完整对应的整批更正被拒且原清单不变；合法更正把 LT-W-04
     钉到 D，换 D 并恢复派送；A/B 仍有歧义、强换被拒；
  6. 8 线程并发换同一张临签，恰好 1 个成功；
  7. ``--verify``（重启同一库后）核对持久化状态，继续更正消解 A/B 歧义、
     换完剩余临签、办结案件并恢复 A/B 派送；E 留柜，用**新案件**登记
     同一个已解扣的 E 再次发生的事故（含第二次强制判定）。

用法：
    python scripts/incident_demo.py --base-url http://127.0.0.1:8017
    python scripts/incident_demo.py --base-url http://127.0.0.1:8017 --verify

配合 scripts/run_incident_demo.sh 可一键「重置库 → 启动 → 剧本 → 重启 → 核对」。
所有事故编号、临签、门牌、件号、人员均为虚构。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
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
            print("     实际返回：", json.dumps(detail, ensure_ascii=False)[:1400])


def banner(title: str) -> None:
    print("\n" + "=" * 88)
    print("▶ " + title)
    print("=" * 88)


def section(title: str) -> None:
    print("\n" + "-" * 88)
    print("· " + title)
    print("-" * 88)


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
    def code(resp: dict[str, Any]) -> str | None:
        return resp.get("detail", resp).get("code")

    @staticmethod
    def detail(resp: dict[str, Any]) -> dict[str, Any]:
        return resp.get("detail", resp)


# 虚构数据 -------------------------------------------------------------------

CASE_NO = "AC-WATER-20261206-01"
CASE2_NO = "AC-WATER-20261207-02"
CASE_CONC = "AC-WATER-CONC-01"
DATE_RSV = "2026-12-10"
CTR = "CTR-MAIN"

PKG_A, PKG_B, PKG_C, PKG_D, PKG_E = (
    "PKG-INC-A", "PKG-INC-B", "PKG-INC-C", "PKG-INC-D", "PKG-INC-E",
)
PKG_O1, PKG_O2 = "PKG-INC-O1", "PKG-INC-O2"

ENTRIES_V1 = [
    {"entrance_id": "E-WA", "house_number": "青梧巷11号"},
    {"entrance_id": "E-WB", "house_number": "青梧巷12号"},
    {"entrance_id": "E-WC", "house_number": "青梧巷13号"},
    {"entrance_id": "E-WD", "house_number": "青梧巷14号"},
    {"entrance_id": "E-WE", "house_number": "青梧巷16号"},
    {"entrance_id": "E-O1", "house_number": "青梧巷15号"},
    {"entrance_id": "E-O2", "house_number": "青梧巷17号"},
]
ENTRIES_V2 = [
    {"entrance_id": "E-WA", "house_number": "青梧巷11号"},
    {"entrance_id": "E-WB", "house_number": "青梧巷12号"},
    {"entrance_id": "E-WC", "house_number": "青梧巷13号"},
    {"entrance_id": "E-WD", "house_number": "青梧巷14号"},
    {"entrance_id": "E-WE1", "house_number": "青梧巷16号"},
    {"entrance_id": "E-WE2", "house_number": "青梧巷16号附1号"},
    {"entrance_id": "E-O1", "house_number": "青梧巷15号"},
    {"entrance_id": "E-O2", "house_number": "青梧巷17号"},
]
REMOVALS_V2 = [{"entrance_id": "E-WE", "successor_ids": ["E-WE1", "E-WE2"]}]
# v3：扣留期间的纯换号（E-WA 门牌文字调整，入口身份不变）。
ENTRIES_V3 = [dict(e) for e in ENTRIES_V2]
for _e in ENTRIES_V3:
    if _e["entrance_id"] == "E-WA":
        _e["house_number"] = "青梧巷11号附1号"

PAPERS = {
    PKG_A: "青梧巷11号", PKG_B: "青梧巷12号", PKG_C: "青梧巷13号",
    PKG_D: "青梧巷14号", PKG_E: "青梧巷16号",
    PKG_O1: "青梧巷15号", PKG_O2: "青梧巷17号",
}

COURIERS = [
    {"courier_id": "C-LING", "courier_name": "阿岭", "start_min": 540, "end_min": 720,
     "depart_counter_id": CTR, "return_counter_id": CTR},
    {"courier_id": "C-HE", "courier_name": "阿禾", "start_min": 540, "end_min": 720,
     "depart_counter_id": CTR, "return_counter_id": CTR},
]
TRAVELS = [
    {"from_node": CTR, "to_node": "E-WA", "minutes": 15},
    {"from_node": "E-WA", "to_node": CTR, "minutes": 12},
    {"from_node": CTR, "to_node": "E-WB", "minutes": 15},
    {"from_node": "E-WB", "to_node": CTR, "minutes": 12},
    {"from_node": "E-WA", "to_node": "E-WB", "minutes": 5},
    {"from_node": "E-WB", "to_node": "E-WA", "minutes": 5},
]

# 初始候选矩阵（题目必演的组合结构）。
CORE_PACKAGES = [PKG_A, PKG_B, PKG_C, PKG_D, PKG_E]
CORE_TAGS = [
    {"tag_no": "LT-W-01", "candidate_package_nos": [PKG_A, PKG_B],
     "clue": "残签边缘可见 11/12 号段墨迹"},
    {"tag_no": "LT-W-02", "candidate_package_nos": [PKG_A, PKG_B, PKG_C],
     "clue": "水损最重：残片同时露出 11、12、13 三个号段"},
    {"tag_no": "LT-W-03", "candidate_package_nos": [PKG_A, PKG_B, PKG_D],
     "clue": "残签上有代收标签残角与 14 无关的号段"},
    {"tag_no": "LT-W-04", "candidate_package_nos": [PKG_B, PKG_D],
     "clue": "残签可见两位数字，疑似 12 或 14"},
    {"tag_no": "LT-W-05", "candidate_package_nos": [PKG_E],
     "clue": "残存门牌『青梧巷16号』字迹尚可辨认"},
]


def tag_of(detail: dict[str, Any], tag_no: str) -> dict[str, Any]:
    return next(t for t in detail["tags"] if t["tag_no"] == tag_no)


def get_case(api: Api, case_no: str = CASE_NO) -> dict[str, Any]:
    st, body, _ = api.get(f"/api/incidents/{case_no}")
    assert st == 200, (st, body)
    return body


def claim_sign(api: Api, package_no: str, entrance_id: str, op_prefix: str,
               courier: tuple[str, str] = ("C-LING", "阿岭")) -> dict[str, Any]:
    st, r, _ = api.post(f"/api/packages/{package_no}/claim", {
        "operation_id": f"{op_prefix}-CLAIM", "courier_id": courier[0],
        "courier_name": courier[1]})
    assert st == 200, (st, r)
    claim_no = r["claim"]["claim_no"]
    st, s, _ = api.post(f"/api/claims/{claim_no}/sign", {
        "operation_id": f"{op_prefix}-SIGN", "scanned_entrance_id": entrance_id})
    assert st == 200, (st, s)
    return s


# ---------------------------------------------------------------------------
# 第一阶段：建世界 + 主故事（结束时案件未办结，留给重启核对）
# ---------------------------------------------------------------------------

def setup_world(api: Api) -> dict[str, str]:
    banner("0. 建世界：门牌两版、7 件入柜、服务日预约配置")
    st, h, _ = api.get("/health")
    check(st == 200 and h.get("status") == "ok", "GET /health 正常", h)
    print(f"   数据库：{h.get('db')}；现行门牌版 v{h.get('current_version')}")

    st, r, _ = api.post("/api/versions", {
        "operation_id": "INC-DEMO-PUB-V1", "operator": "counter-林", "base_version": 0,
        "note": "水损剧本首版门牌", "entries": ENTRIES_V1})
    check(st == 200 and r.get("current_version") == 1, "发布门牌 v1（7 个入口）", api.code(r))

    for i, (no, paper) in enumerate(PAPERS.items()):
        st, r, _ = api.post("/api/packages", {
            "operation_id": f"INC-DEMO-IN-{i+1:02d}", "package_no": no, "paper_number": paper})
        check(st == 200 and r["package"]["status"] == "claimable",
              f"入柜 {no}（纸单 {paper}）", api.code(r))

    # v2：E-WE（青梧巷16号）一拆二，使 PKG-INC-E 变为待确认，供扣留期间确认故事。
    st, r, _ = api.post("/api/versions", {
        "operation_id": "INC-DEMO-PUB-V2", "operator": "counter-林", "base_version": 1,
        "note": "青梧巷16号一拆二", "entries": ENTRIES_V2, "removals": REMOVALS_V2})
    check(st == 200 and r.get("current_version") == 2, "发布门牌 v2：E-WE 拆为 E-WE1/E-WE2",
          api.code(r))
    st, pe, _ = api.get(f"/api/packages/{PKG_E}")
    check(pe["status"] == "awaiting_confirmation",
          f"{PKG_E} 沿拆分链路重算为待确认（两个去处）", pe["resolution"]["destinations"])

    st, r, _ = api.post(f"/api/service-days/{DATE_RSV}/config", {
        "operation_id": "INC-DEMO-CFG", "operator": "counter-林",
        "couriers": COURIERS, "travels": TRAVELS})
    check(st == 200, f"登记 {DATE_RSV} 两人出勤与 {len(TRAVELS)} 条路程", api.code(r))

    # 开案前 A、B 各有一张未领取预约（用于演示开案取消并释放运力）。
    rsv_nos: dict[str, str] = {}
    for pkg, op in [(PKG_A, "INC-DEMO-RSV-A"), (PKG_B, "INC-DEMO-RSV-B")]:
        st, r, _ = api.post("/api/reservations", {
            "operation_id": op, "operator": "counter-林", "package_no": pkg,
            "service_date": DATE_RSV, "window_start_min": 600, "window_end_min": 640})
        check(st == 200, f"开案前 {pkg} 已有未领取预约", api.code(r))
        rsv_nos[pkg] = r["reservation"]["reservation_no"]
    st, plan_before, _ = api.get(f"/api/service-days/{DATE_RSV}/plan")
    stops_before = [stp["reservation_no"] for route in plan_before["plan"]["routes"]
                    for stp in route["stops"]]
    check(set(stops_before) == set(rsv_nos.values()), "开案前当日计划含 A/B 两张承诺", stops_before)

    # 柜内其他件 O1 照常领取、扫码签收，证明案件不影响组外件。
    s = claim_sign(api, PKG_O1, "E-O1", "INC-DEMO-O1", ("C-LING", "阿岭"))
    check(s["claim"]["status"] == "signed", "组外件 PKG-INC-O1 在事故期间照常领取并签收",
          s["claim"])
    return rsv_nos


def open_case_story(api: Api, rsv_nos: dict[str, str]) -> None:
    banner("1. 开案 AC-WATER-20261206-01：登记事故编号 / 件号全集 / 5 张临签 / 候选")
    print("   组合矩阵（行=临签，列=正式件号；✓=残存线索候选）：")
    grid = {
        "LT-W-01": [PKG_A, PKG_B],
        "LT-W-02": [PKG_A, PKG_B, PKG_C],
        "LT-W-03": [PKG_A, PKG_B, PKG_D],
        "LT-W-04": [PKG_B, PKG_D],
        "LT-W-05": [PKG_E],
    }
    print("            " + " ".join(p.split("-")[2] for p in CORE_PACKAGES))
    for t, cands in grid.items():
        marks = "   ".join("✓" if p in cands else "·" for p in CORE_PACKAGES)
        print(f"      {t}   {marks}")

    st, r, _ = api.post("/api/incidents", {
        "operation_id": "INC-DEMO-CASE-OPEN", "incident_no": CASE_NO,
        "operator": "counter-林（柜台小林）",
        "note": "代收点面单进水事故：5 件面单损毁，实物留柜贴临签核对",
        "package_nos": CORE_PACKAGES, "tags": CORE_TAGS})
    check(st == 200, "开案成功（候选图存在完整一一对应）", api.detail(r) if st != 200 else None)
    inc = r["incident"]
    check(inc["status"] == "active" and inc["group_size"] == 5, "案件 active、组大小 5")
    check(inc["matching"]["complete_one_to_one"] is True, "开案即满足完整一一对应")

    cancelled = {x["reservation_no"]: x for x in r.get("cancelled_reservations", [])}
    check(set(cancelled) == set(rsv_nos.values()),
          "开案事务取消 A/B 原有的两张未领取预约", list(cancelled))
    for pkg, rno in rsv_nos.items():
        x = cancelled[rno]
        check(x["cancel_kind"] == "case_detention"
              and x["cancel_reason_code"] == "water_label_incident_hold"
              and CASE_NO in x["cancel_reason"],
              f"预约 {rno}（{pkg}）按事故扣留口径取消并记明原因", x)
        st, rr, _ = api.get(f"/api/reservations/{rno}")
        check(rr["status"] == "cancelled" and rr["cancel_kind"] == "case_detention",
              f"GET 预约 {rno} 持久为 cancelled/case_detention")
    st, plan_after, _ = api.get(f"/api/service-days/{DATE_RSV}/plan")
    stops_after = [stp["reservation_no"] for route in plan_after["plan"]["routes"]
                   for stp in route["stops"]]
    check(stops_after == [], "取消后当日派程不再含 A/B：运力立即释放", stops_after)

    st, r, _ = api.post(f"/api/reservations/{rsv_nos[PKG_A]}/claim", {
        "operation_id": "INC-DEMO-RSV-A-CLAIM-BLOCK", "courier_id": "C-LING",
        "courier_name": "阿岭", "start_min": 600})
    check(st == 409 and api.code(r) == "reservation_cancelled",
          "被开案取消的旧预约再固定领件 → 409 reservation_cancelled（旧预约不恢复）",
          api.detail(r))

    detail = get_case(api)
    t2 = tag_of(detail, "LT-W-02")
    section("1.1 关键查询：LT-W-02 表面 3 个候选，整组约束下只能换回 C")
    print(f"     原始候选清单 candidate_package_nos = {t2['candidate_package_nos']}")
    print(f"     完整对应可出现的 possible_package_nos = {t2['possible_package_nos']}")
    print("     推理：PKG-INC-C 只出现在 LT-W-02 的候选中；组内每件必须恰用一次，")
    print("           若 LT-W-02 改配 A 或 B，C 便没有任何临签可配 → 不存在完整对应。")
    check(t2["candidate_package_nos"] == [PKG_A, PKG_B, PKG_C], "LT-W-02 原始候选确为 3 个")
    check(t2["possible_package_nos"] == [PKG_C],
          "查询口径只列出能出现在至少一种完整对应中的件号：LT-W-02 → 仅 C", t2)
    check(t2["forced_package_no"] == PKG_C, "LT-W-02 被整组唯一强制到 PKG-INC-C")
    check(tag_of(detail, "LT-W-01")["possible_package_nos"] == [PKG_A, PKG_B],
          "LT-W-01 的 A/B 在两种完整对应中都可能（暂不强制）")
    check(tag_of(detail, "LT-W-04")["possible_package_nos"] == [PKG_B, PKG_D],
          "LT-W-04 仍有 B/D 两种可能")

    st, pcc, _ = api.get(f"/api/packages/{PKG_C}")
    check(pcc["incident_detention"] and pcc["incident_detention"]["incident_no"] == CASE_NO,
          "按件查 PKG-INC-C：当前被本案扣留", pcc.get("incident_detention"))
    st, det, _ = api.get(f"/api/packages/{PKG_A}/detention")
    check(det["detained"] and det["current_detention"]["incident_no"] == CASE_NO,
          "GET /api/packages/PKG-INC-A/detention 显示扣留与对应案件", det)
    st, lst, _ = api.get(f"/api/incidents?package_no={PKG_C}")
    check([x["incident_no"] for x in lst["incidents"]] == [CASE_NO],
          "GET /api/incidents?package_no=... 可按件反查案件")


def hold_gates_and_wrong_swaps(api: Api) -> None:
    banner("2. 扣留闸门与两次被拒的换签")
    st, r, _ = api.post(f"/api/packages/{PKG_A}/claim", {
        "operation_id": "INC-DEMO-CLAIM-A-BLOCK", "courier_id": "C-LING",
        "courier_name": "阿岭"})
    check(st == 409 and api.code(r) == "package_detained_by_incident",
          "被扣留的 A 走旧领件入口 → 409 package_detained_by_incident", api.detail(r))

    st, r, _ = api.post("/api/reservations", {
        "operation_id": "INC-DEMO-RSV-C-NEW", "package_no": PKG_C,
        "service_date": DATE_RSV, "window_start_min": 600, "window_end_min": 640})
    check(st == 409 and api.code(r) == "package_detained_by_incident",
          "被扣留的 C 新建上门预约 → 409 package_detained_by_incident", api.detail(r))

    section("2.1 错误换签一：LT-W-02 → A（A 虽在原始候选里，但不属于任何完整对应）")
    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/swaps", {
        "operation_id": "INC-DEMO-SWAP-T2-A", "tag_no": "LT-W-02", "package_no": PKG_A})
    check(st == 409 and api.code(r) == "swap_pair_not_in_complete_matching",
          "LT-W-02→A 被拒", api.detail(r))
    check(r["detail"].get("possible_package_nos") == [PKG_C],
          "错误回执带回该临签真正可行的件号 [C]", r["detail"])

    section("2.2 错误换签二：LT-W-01 → A（A 出现在某些完整对应，但并非所有对应一致）")
    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/swaps", {
        "operation_id": "INC-DEMO-SWAP-T1-A", "tag_no": "LT-W-01", "package_no": PKG_A})
    check(st == 409 and api.code(r) == "swap_pair_not_unanimous",
          "LT-W-01→A 因整组仍有多种对应而被拒", api.detail(r))
    check(r["detail"].get("possible_package_nos") == [PKG_A, PKG_B],
          "回执列出 LT-W-01 的全部可能伙伴 [A,B]", r["detail"])

    detail = get_case(api)
    check(detail["swaps"] == [] and tag_of(detail, "LT-W-02")["state"] == "open",
          "两次拒绝均未写入任何换签，临签仍为 open")


def recover_c_and_during_hold_ops(api: Api) -> None:
    banner("3. 强配对换签 LT-W-02 → PKG-INC-C：C 先恢复派送")
    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/swaps", {
        "operation_id": "INC-DEMO-SWAP-T2-C", "tag_no": "LT-W-02", "package_no": PKG_C,
        "note": "结合整组一一对应，C 是 LT-W-02 的唯一可能件号"})
    check(st == 200, "LT-W-02→C 换签登记成功", api.detail(r) if st != 200 else None)
    check(r["released_package_no"] == PKG_C and r["case_completed"] is False,
          "响应指明解除 C 的扣留，案件尚未办结")
    detail = get_case(api)
    check([(s["tag_no"], s["package_no"]) for s in detail["swaps"]]
          == [("LT-W-02", PKG_C)], "案件已完成换签记录恰好 1 条")
    t2 = tag_of(detail, "LT-W-02")
    check(t2["state"] == "swapped" and t2["swapped_package_no"] == PKG_C,
          "LT-W-02 置 swapped 并记下正式件号（位置永久占用）")
    pc = next(p for p in detail["packages"] if p["package_no"] == PKG_C)
    check(pc["hold_state"] == "released" and pc["swapped_tag_no"] == "LT-W-02",
          "PKG-INC-C 组内位置 released、扣留解除")
    st, det, _ = api.get(f"/api/packages/{PKG_C}/detention")
    check(det["detained"] is False and det["current_detention"] is None,
          "按件查 C：当前已无扣留")

    s = claim_sign(api, PKG_C, "E-WC", "INC-DEMO-C", ("C-HE", "阿禾"))
    check(s["claim"]["status"] == "signed" and s["claim"]["entrance_id"] == "E-WC",
          "C 解扣后按届时去处（E-WC 青梧巷13号）领取并扫码签收 → 先恢复派送", s["claim"])
    st, pc2, _ = api.get(f"/api/packages/{PKG_C}")
    check(pc2["status"] == "signed", "PKG-INC-C 终态 signed（原入柜/领退/签收口径不变）")

    section("3.1 其余未换件继续留柜")
    for pkg, op in [(PKG_A, "INC-DEMO-CLAIM-A3"), (PKG_E, "INC-DEMO-CLAIM-E3")]:
        st, r, _ = api.post(f"/api/packages/{pkg}/claim", {
            "operation_id": op, "courier_id": "C-LING", "courier_name": "阿岭"})
        check(st == 409 and api.code(r) == "package_detained_by_incident",
              f"未换件 {pkg} 仍被扣留，领取被拒", api.detail(r))

    section("3.2 扣留期间照常办理去处确认：E（E-WE 一拆二）确认主门 E-WE1")
    st, r, _ = api.post(f"/api/packages/{PKG_E}/confirm", {
        "operation_id": "INC-DEMO-CONF-E", "entrance_id": "E-WE1",
        "note": "水损扣留期间据残存门牌与 v2 拆分记录确认：16号主门为 E-WE1"})
    check(st == 200 and r["package"]["status"] == "claimable",
          "E 的去处确认成功并转为 claimable", api.detail(r))
    st, r, _ = api.post(f"/api/packages/{PKG_E}/claim", {
        "operation_id": "INC-DEMO-CLAIM-E4", "courier_id": "C-LING", "courier_name": "阿岭"})
    check(st == 409 and api.code(r) == "package_detained_by_incident",
          "去处虽已确认，E 未换签仍不能领取（去处确认不解除扣留）")

    section("3.3 扣留期间照常发布门牌 v3（E-WA 纯换号）")
    st, r, _ = api.post("/api/versions", {
        "operation_id": "INC-DEMO-PUB-V3", "operator": "counter-林", "base_version": 2,
        "note": "扣留核对期间例行换牌：11号门牌文字调整为附1号",
        "entries": ENTRIES_V3, "removals": []})
    check(st == 200 and r.get("current_version") == 3, "门牌 v3 发布成功", api.code(r))
    detail = get_case(api)
    check(detail["status"] == "active" and detail["matching"]["complete_one_to_one"],
          "发布门牌后案件仍 active、完整对应仍成立")
    held = {p["package_no"]: p["hold_state"] for p in detail["packages"]}
    check(held[PKG_A] == "detained" and held[PKG_E] == "detained"
          and held[PKG_C] == "released", "门牌发布不改变任何扣留/解扣状态", held)


def correction_story(api: Api) -> None:
    banner("4. 成批更正候选清单：不可行整批回滚；合法更正把 LT-W-04 钉到 D")
    section("4.1 破坏完整一一对应的更正被拒，原清单与版本留痕不变")
    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/candidate-corrections", {
        "operation_id": "INC-DEMO-CORR-BAD", "operator": "counter-林",
        "corrections": [
            {"tag_no": "LT-W-01", "candidate_package_nos": [PKG_A],
             "reason": "错误线索：误以为两张残签都只对应 A"},
            {"tag_no": "LT-W-03", "candidate_package_nos": [PKG_A],
             "reason": "错误线索：同样只认 A"},
        ]})
    check(st == 409 and api.code(r) == "candidate_correction_no_complete_matching",
          "更正后无完整对应 → 409 整批不生效", api.detail(r))
    detail = get_case(api)
    t1 = tag_of(detail, "LT-W-01")
    check(t1["candidate_package_nos"] == [PKG_A, PKG_B], "LT-W-01 候选清单保持更正前内容")
    check(len(t1["revisions"]) == 1 and t1["revisions"][0]["revision"] == 0,
          "LT-W-01 仍只有开案 revision 0 一条版本")

    section("4.2 合法成批更正：LT-W-04 收窄为 [D]；LT-W-03 去掉 D")
    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/candidate-corrections", {
        "operation_id": "INC-DEMO-CORR-OK1", "operator": "counter-林",
        "corrections": [
            {"tag_no": "LT-W-04", "candidate_package_nos": [PKG_D],
             "reason": "残签烘干后显出『14』片段，与 PKG-INC-D 入柜纸单青梧巷14号吻合"},
            {"tag_no": "LT-W-03", "candidate_package_nos": [PKG_A, PKG_B],
             "reason": "残签代收标签残角与 14 号件不符，排除 D"},
        ]})
    check(st == 200, "成批更正生效（更正后仍有完整对应）", api.detail(r) if st != 200 else None)
    check(r["possible_after"]["LT-W-04"] == [PKG_D], "更正后 LT-W-04 的可行伙伴唯一为 D",
          r.get("possible_after"))
    detail = get_case(api)
    t4 = tag_of(detail, "LT-W-04")
    check(t4["candidate_package_nos"] == [PKG_D] and t4["forced_package_no"] == PKG_D,
          "案件查询中 LT-W-04 已被强制到 D")
    check(len(t4["revisions"]) == 2 and t4["revisions"][1]["revision"] == 1
          and "14" in t4["revisions"][1]["reason"],
          "候选版本留痕追加 revision 1 并记明线索/原因", t4["revisions"])

    section("4.3 换 LT-W-04→D 并恢复 D 的派送；A/B 歧义仍在")
    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/swaps", {
        "operation_id": "INC-DEMO-SWAP-T4-D", "tag_no": "LT-W-04", "package_no": PKG_D})
    check(st == 200, "LT-W-04→D 换签成功", api.detail(r) if st != 200 else None)
    s = claim_sign(api, PKG_D, "E-WD", "INC-DEMO-D", ("C-LING", "阿岭"))
    check(s["claim"]["status"] == "signed", "D 解扣后领取并扫码签收", s["claim"])

    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/swaps", {
        "operation_id": "INC-DEMO-SWAP-T1-A2", "tag_no": "LT-W-01", "package_no": PKG_A})
    check(st == 409 and api.code(r) == "swap_pair_not_unanimous",
          "LT-W-01 在 A/B 间仍有两种完整对应，强换 A 继续被拒", api.detail(r))

    detail = get_case(api)
    check(detail["status"] == "active" and len(detail["swaps"]) == 2,
          "第一阶段结束：案件未办结，已换 2/5（C、D）")
    open_tags = {t["tag_no"]: t["candidate_package_nos"]
                 for t in detail["tags"] if t["state"] == "open"}
    check(open_tags == {
        "LT-W-01": [PKG_A, PKG_B],
        "LT-W-03": [PKG_A, PKG_B],
        "LT-W-05": [PKG_E],
    }, "未换临签 LT-W-01/03/05 与候选状态符合剧本预期", open_tags)
    held = {p["package_no"]: p["hold_state"] for p in detail["packages"]}
    check(held[PKG_A] == "detained" and held[PKG_B] == "detained"
          and held[PKG_E] == "detained", "A/B/E 三件仍须留柜")


def concurrency_beat(api: Api) -> None:
    banner("5. 并发实测：8 线程同时换同一张临签，恰好 1 个成功")
    # O2 是组外空闲件，用一个单件新案件做并发换签靶子（成功即办结解扣，
    # 不影响第二阶段 verify 中把 O2 用于新事故案件）。
    st, r, _ = api.post("/api/incidents", {
        "operation_id": "INC-DEMO-CONC-OPEN", "incident_no": CASE_CONC,
        "operator": "counter-林", "note": "并发换签靶子案件",
        "package_nos": [PKG_O2],
        "tags": [{"tag_no": "LT-CONC-01", "candidate_package_nos": [PKG_O2]}]})
    check(st == 200, "并发靶子案件开案（O2 单件）", api.detail(r))
    results: list[tuple[int, str | None]] = []
    lock = threading.Lock()

    def do_swap(i: int) -> None:
        st, rr, _ = api.post(f"/api/incidents/{CASE_CONC}/swaps", {
            "operation_id": f"INC-DEMO-CONC-SWAP-{i}",
            "tag_no": "LT-CONC-01", "package_no": PKG_O2})
        with lock:
            results.append((st, api.code(rr) if st != 200 else None))

    threads = [threading.Thread(target=do_swap, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wins = [x for x in results if x[0] == 200]
    locked = [x for x in results if x[1] == "tag_already_swapped"]
    check(len(wins) == 1, f"8 个并发换签恰好 1 个成功（实际 {len(wins)}）", results)
    check(len(locked) == 7, "其余 7 个收到 tag_already_swapped", results)
    detail = get_case(api, CASE_CONC)
    check(detail["status"] == "completed" and len(detail["swaps"]) == 1,
          "靶子案件办结且只有一条换签记录")
    st, det, _ = api.get(f"/api/packages/{PKG_O2}/detention")
    check(det["detained"] is False, "并发赢家换签后 O2 已解扣")


# ---------------------------------------------------------------------------
# 第二阶段：重启后 --verify
# ---------------------------------------------------------------------------

def verify(api: Api) -> int:
    banner("重启后持久化核对 + 接着办完未换完的案件（--verify）")
    failures = 0

    def expect(cond: bool, label: str, detail: Any = None) -> None:
        global PASS, FAIL
        if cond:
            PASS += 1
            print(f"  ✅ {label}")
        else:
            FAIL += 1
            failures += 1
            print(f"  ❌ {label}")
            if detail is not None:
                print("     ", json.dumps(detail, ensure_ascii=False)[:1000])

    st, h, _ = api.get("/health")
    expect(st == 200 and h.get("status") == "ok", "后端重启后健康检查正常", h)
    print(f"   数据库（同一文件）：{h.get('db')}；现行门牌版 v{h.get('current_version')}")
    expect(h.get("current_version") == 3, "门牌 v3（扣留期间发布）持久")

    detail = get_case(api)
    expect(detail["status"] == "active", "主案件重启后仍为 active（未换完，可接着办）")
    expect([(s["tag_no"], s["package_no"]) for s in detail["swaps"]]
           == [("LT-W-02", PKG_C), ("LT-W-04", PKG_D)],
           "两条已完成换签（LT-W-02→C、LT-W-04→D）与受理序号持久保留",
           detail["swaps"])
    expect(tag_of(detail, "LT-W-02")["state"] == "swapped"
           and tag_of(detail, "LT-W-04")["state"] == "swapped", "已换临签状态持久")
    t4 = tag_of(detail, "LT-W-04")
    expect(t4["candidate_package_nos"] == [PKG_D] and len(t4["revisions"]) == 2,
           "LT-W-04 的更正候选与 revision 历史持久")
    expect(tag_of(detail, "LT-W-01")["candidate_package_nos"] == [PKG_A, PKG_B],
           "被拒的坏更正没有落库：LT-W-01 仍是 [A,B]")
    expect(tag_of(detail, "LT-W-03")["candidate_package_nos"] == [PKG_A, PKG_B],
           "LT-W-03 的合法更正 [A,B] 持久")

    for pkg, ent in [(PKG_C, "E-WC"), (PKG_D, "E-WD"), (PKG_O1, "E-O1")]:
        st, p, _ = api.get(f"/api/packages/{pkg}")
        expect(p["status"] == "signed", f"{pkg} 重启后仍为 signed（恢复派送的事实不丢）",
               p["status"])

    st, ev, _ = api.get("/api/events?limit=300")
    ops = [e["op_type"] for e in ev["events"]]
    for op in ("open_incident", "correct_incident_candidates", "swap_incident_tag",
               "publish_version", "create_reservation", "sign_claim"):
        expect(op in ops, f"event_log 含受理操作 {op}")
    seqs = [e["seq"] for e in ev["events"]]
    expect(seqs == sorted(seqs) and len(set(seqs)) == len(seqs), "event_log seq 单调唯一")

    section("V1. 续办：LT-W-05 → E（E 已在扣留期间确认 E-WE1），E 留柜供新事故")
    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/swaps", {
        "operation_id": "INC-VERIFY-SWAP-T5-E", "tag_no": "LT-W-05", "package_no": PKG_E})
    expect(st == 200, "重启后 LT-W-05→E 换签成功（编号接续、可接着办）",
           api.detail(r) if st != 200 else None)
    st, det, _ = api.get(f"/api/packages/{PKG_E}/detention")
    expect(det["detained"] is False, "E 解除扣留（仍在柜、未领取）")
    st, pe, _ = api.get(f"/api/packages/{PKG_E}")
    expect(pe["status"] == "claimable" and pe["anchor_entrance_id"] == "E-WE1",
           "E 保持扣留期间确认的去处 E-WE1、状态 claimable（不自动领取）")

    section("V2. 最后一批线索消解 A/B 歧义，换完 LT-W-01 / LT-W-03，案件办结")
    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/candidate-corrections", {
        "operation_id": "INC-VERIFY-CORR-T1", "operator": "counter-林",
        "corrections": [{"tag_no": "LT-W-01", "candidate_package_nos": [PKG_B],
                         "reason": "重启后复核水损残签：烘干后显出门牌12号片段，"
                                   "唯一对应 PKG-INC-B（青梧巷12号/E-WB）"}]})
    expect(st == 200, "LT-W-01 更正为 [B] 生效", api.detail(r) if st != 200 else None)
    expect(r.get("possible_after", {}).get("LT-W-01") == [PKG_B]
           and r.get("possible_after", {}).get("LT-W-03") == [PKG_A],
           "更正后整组唯一：LT-W-01→B、LT-W-03→A", r.get("possible_after"))

    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/swaps", {
        "operation_id": "INC-VERIFY-SWAP-T1-B", "tag_no": "LT-W-01", "package_no": PKG_B})
    expect(st == 200, "LT-W-01→B 换签成功", api.detail(r) if st != 200 else None)
    st, r, _ = api.post(f"/api/incidents/{CASE_NO}/swaps", {
        "operation_id": "INC-VERIFY-SWAP-T3-A", "tag_no": "LT-W-03", "package_no": PKG_A})
    expect(st == 200 and r["case_completed"] is True,
           "LT-W-03→A 换签后 5/5 完成，主案件办结", api.detail(r) if st != 200 else None)
    detail = get_case(api)
    expect(detail["status"] == "completed" and detail["completed_at"] is not None
           and len(detail["swaps"]) == 5, "案件状态 completed、5 条换签齐全",
           {"status": detail["status"], "swaps": len(detail["swaps"])})
    expect(all(p["hold_state"] == "released" for p in detail["packages"]),
           "组内 5 件全部解除扣留")

    section("V3. A/B 按届时去处恢复派送（A 经历 v3 纯换号，扫 E-WA 仍可签收）")
    s_b = claim_sign(api, PKG_B, "E-WB", "INC-VERIFY-B", ("C-LING", "阿岭"))
    expect(s_b["claim"]["status"] == "signed", "B 领取（E-WB/青梧巷12号）并签收", s_b["claim"])
    st, r_claim, _ = api.post(f"/api/packages/{PKG_A}/claim", {
        "operation_id": "INC-VERIFY-A-CLAIM", "courier_id": "C-LING", "courier_name": "阿岭"})
    expect(st == 200, "A 换签解扣后领取成功", api.detail(r_claim))
    expect(r_claim["claim"]["entrance_id"] == "E-WA"
           and r_claim["claim"]["house_number_at_claim"] == "青梧巷11号附1号",
           "A 绑定 E-WA 且记下 v3 新门牌文字（入口身份不变）", r_claim["claim"])
    claim_no_a = r_claim["claim"]["claim_no"]
    st, s_a, _ = api.post(f"/api/claims/{claim_no_a}/sign", {
        "operation_id": "INC-VERIFY-A-SIGN", "scanned_entrance_id": "E-WA"})
    expect(st == 200 and s_a["claim"]["status"] == "signed"
           and s_a["claim"]["sign_house_number"] == "青梧巷11号附1号",
           "A 扫 E-WA 签收成功（纯换号不影响签收三条件）", api.detail(s_a) if st != 200 else s_a["claim"])

    section("V4. 同一已解扣的 E 再次发生事故：用新案件 AC-WATER-20261207-02 登记")
    st, pe, _ = api.get(f"/api/packages/{PKG_E}")
    expect(pe["status"] == "claimable", "E 仍在柜可领（上一案办结后未被领走），可再入新案",
           pe["status"])
    st, r, _ = api.post("/api/incidents", {
        "operation_id": "INC-VERIFY-CASE2-OPEN", "incident_no": CASE2_NO,
        "operator": "counter-林",
        "note": "E 件再次发生面单水损（第二次事故），与 O2 同组",
        "package_nos": [PKG_E, PKG_O2],
        "tags": [
            {"tag_no": "LT-W2-01", "candidate_package_nos": [PKG_E, PKG_O2],
             "clue": "新临签：残片同时像 E 与 O2 的号段"},
            {"tag_no": "LT-W2-02", "candidate_package_nos": [PKG_O2],
             "clue": "新临签：17号片段唯一指向 O2"},
        ]})
    expect(st == 200, "新案件开案成功（同一已解扣件可再登记）", api.detail(r) if st != 200 else None)
    st, det, _ = api.get(f"/api/packages/{PKG_E}/detention")
    expect(det["detained"] and det["current_detention"]["incident_no"] == CASE2_NO,
           "E 当前被新案件扣留", det)
    expect([m["incident_no"] for m in det["incident_memberships"]]
           == [CASE_NO, CASE2_NO], "E 的案件参与历史含两次事故（旧换签记录不可改写）",
           det["incident_memberships"])
    d2 = get_case(api, CASE2_NO)
    expect(tag_of(d2, "LT-W2-01")["possible_package_nos"] == [PKG_E]
           and tag_of(d2, "LT-W2-02")["possible_package_nos"] == [PKG_O2],
           "新案件同样演示整组强制：LT-W2-01 多候选却唯一对应 E", d2["tags"])

    st, r, _ = api.post(f"/api/incidents/{CASE2_NO}/swaps", {
        "operation_id": "INC-VERIFY-C2-WRONG", "tag_no": "LT-W2-01", "package_no": PKG_O2})
    expect(st == 409 and api.code(r) == "swap_pair_not_in_complete_matching",
           "新案件中 LT-W2-01→O2 不属于任何完整对应，被拒", api.detail(r))
    st, r, _ = api.post(f"/api/incidents/{CASE2_NO}/swaps", {
        "operation_id": "INC-VERIFY-C2-T2", "tag_no": "LT-W2-02", "package_no": PKG_O2})
    expect(st == 200, "LT-W2-02→O2 换签成功", api.detail(r) if st != 200 else None)
    st, r, _ = api.post(f"/api/incidents/{CASE2_NO}/swaps", {
        "operation_id": "INC-VERIFY-C2-T1", "tag_no": "LT-W2-01", "package_no": PKG_E})
    expect(st == 200 and r["case_completed"] is True,
           "LT-W2-01→E 换签成功，新案件办结", api.detail(r) if st != 200 else None)
    st, det, _ = api.get(f"/api/packages/{PKG_E}/detention")
    expect(det["detained"] is False, "E 再次解扣；两次事故的换签历史都完整保留")

    banner(f"重启核对结束：失败 {failures} 项（累计 PASS={PASS} FAIL={FAIL}）")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8017")
    parser.add_argument("--verify", action="store_true", help="重启后只做持久化核对与续办")
    args = parser.parse_args()
    api = Api(args.base_url)

    if args.verify:
        failures = verify(api)
        print(f"\n{'🎉 重启核对与续办全部通过' if failures == 0 else '⚠️ 存在核对失败'}；"
              f"PASS={PASS} FAIL={FAIL}")
        return 0 if failures == 0 else 1

    rsv_nos = setup_world(api)
    open_case_story(api, rsv_nos)
    hold_gates_and_wrong_swaps(api)
    recover_c_and_during_hold_ops(api)
    correction_story(api)
    concurrency_beat(api)
    banner(f"第一阶段剧本完成：PASS={PASS} FAIL={FAIL}")
    if FAIL:
        print("⚠️ 有断言失败，请检查上方 ❌ 项与后端日志。", file=sys.stderr)
        return 1
    print("🎉 水损案件剧本第一阶段全部通过：LT-W-02 多候选被整组唯一强制到 C，")
    print("   C/D 已恢复派送，A/B/E 仍留柜；案件 AC-WATER-20261206-01 尚有 3 张临签未换，")
    print("   可重启后端后运行 `python scripts/incident_demo.py --verify` 接着办完。")
    print("   交互文档：", args.base_url + "/docs（标签 incidents）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
