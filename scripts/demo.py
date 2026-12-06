#!/usr/bin/env python3
"""可复跑示例：旧门牌被复用 + 已领件遇到入口分拆。

只依赖 Python 标准库，通过 HTTP 调用正在运行的后端。

用法：
    python scripts/demo.py --base-url http://127.0.0.1:8011            # 跑完整办理剧本
    python scripts/demo.py --base-url http://127.0.0.1:8011 --verify    # 重启后核对落库状态

配合 scripts/run_demo.sh 可一键完成「建库 -> 启动 -> 剧本 -> 重启 -> 核对」。
所有门牌、件号、入口编号、人员均为虚构。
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
            print("     实际返回：", json.dumps(detail, ensure_ascii=False)[:800])


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print("▶ " + title)
    print("=" * 78)


class Api:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any], Any]:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                payload = json.loads(raw) if raw else {}
                return resp.status, payload, resp.headers
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return e.code, payload, e.headers

    def post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any], Any]:
        return self.call("POST", path, body)

    def get(self, path: str) -> tuple[int, dict[str, Any], Any]:
        return self.call("GET", path)

    def detail(self, resp: dict[str, Any]) -> dict[str, Any]:
        return resp.get("detail", resp)


# 虚构门牌表内容 ---------------------------------------------------------------

V1_ENTRIES = [
    {"entrance_id": "E-QW-03", "house_number": "青梧巷3号"},
    {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
    {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
    {"entrance_id": "E-QW-19", "house_number": "青梧巷19号"},
]

V2_ENTRIES = [
    {"entrance_id": "E-QW-03N", "house_number": "青梧巷3号附2号"},  # 原3号入口迁新门
    {"entrance_id": "E-QW-07A", "house_number": "青梧巷7号"},      # 分拆主门
    {"entrance_id": "E-QW-07B", "house_number": "青梧巷7号附1号"},  # 分拆副门
    {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},       # 不变
    {"entrance_id": "E-QW-21", "house_number": "青梧巷3号"},        # 旧门牌 3 号被复用至此
]

V2_REMOVALS = [
    {"entrance_id": "E-QW-03", "successor_ids": ["E-QW-03N"]},     # 迁移
    {"entrance_id": "E-QW-07", "successor_ids": ["E-QW-07A", "E-QW-07B"]},  # 一拆二
    {"entrance_id": "E-QW-19", "successor_ids": []},                # 撤除无接替（缺口）
]


def run_scenario(api: Api) -> int:
    # 0. 健康检查 -------------------------------------------------------------
    banner("0. 后端健康检查")
    st, h, _ = api.get("/health")
    check(st == 200 and h.get("status") == "ok", "GET /health 正常", h)
    print(f"   数据库：{h.get('db')}；现行版：v{h.get('current_version')}")

    # 1. 柜台发布首版门牌表 v1 ------------------------------------------------
    banner("1. 柜台发布成批门牌表 v1（基于操作员看到的空现行版 base_version=0）")
    st, r, _ = api.post("/api/versions", {
        "operation_id": "DEMO-OP-PUB-V1",
        "operator": "counter-林（柜台小林）",
        "base_version": 0,
        "note": "虚构街区：青梧巷首期门牌表",
        "entries": V1_ENTRIES,
        "removals": [],
    })
    check(st == 200 and r.get("current_version") == 1, "v1 发布成功", r)
    seq_v1 = r.get("seq")
    print(f"   受理序号 seq={seq_v1}；v1 入口："
          + "，".join(f"{e['entrance_id']}={e['house_number']}" for e in V1_ENTRIES))

    # 2. 基于错误现行版的发布被拒，现行表照旧 ----------------------------------
    banner("2. 交错防护：用过期 base_version=0 发布 v2 草稿 -> 409，整张现行表仍是 v1")
    st, r, _ = api.post("/api/versions", {
        "operation_id": "DEMO-OP-PUB-STALE",
        "operator": "counter-王",
        "base_version": 0,  # 操作员以为还没有版本
        "note": "过期草稿",
        "entries": [{"entrance_id": "E-STALE", "house_number": "巷子尽头1号"}],
    })
    check(st == 409 and api.detail(r).get("code") == "base_version_mismatch",
          "过期基线发布被拒绝", r)
    st, cur, _ = api.get("/api/versions/current")
    check(st == 200 and cur["version_num"] == 1 and len(cur["entries"]) == 4,
          "现行表仍为 v1 的 4 个入口", cur)

    # 3. 入柜：旧门牌件 PKG-DEMO-001（复用故事主角） ---------------------------
    banner("3. 入柜 PKG-DEMO-001：纸单门牌「青梧巷3号」，不注版本 -> 查入柜时已发布的各版")
    st, r, _ = api.post("/api/packages", {
        "operation_id": "DEMO-OP-IN-001",
        "package_no": "PKG-DEMO-001",
        "paper_number": "青梧巷3号",
        "operator": "代收点-柜台",
    })
    check(st == 200, "PKG-DEMO-001 入柜成功", r)
    p1 = r["package"]
    in001_seq = r.get("seq")
    check(p1["status"] == "claimable", "自动判定唯一去处、可领", p1["resolution"])
    check(p1["origins"] == [{"entrance_id": "E-QW-03", "found_versions": [1]}],
          "冻结本次查到的原入口 E-QW-03（v1）", p1["origins"])

    # 幂等：同一写操作编号原样重送 -> 首次结果；改内容 -> 拒绝
    banner("3b. 写操作编号幂等：原样重送返回首次结果，改内容被拒")
    body_in001 = {
        "operation_id": "DEMO-OP-IN-001",
        "package_no": "PKG-DEMO-001",
        "paper_number": "青梧巷3号",
        "operator": "代收点-柜台",
    }
    st, r2, hdr = api.post("/api/packages", body_in001)
    check(st == 200 and hdr.get("X-Idempotent-Replay") == "true"
          and r2.get("seq") == in001_seq,
          f"同编号原样重放返回首次成功结果（seq 仍为 {in001_seq}）",
          {"status": st, "replay": hdr.get("X-Idempotent-Replay"),
           "replay_seq": r2.get("seq"), "first_seq": in001_seq})
    tampered = dict(body_in001, paper_number="青梧巷3号（涂改）")
    st, r3, _ = api.post("/api/packages", tampered)
    check(st == 409 and api.detail(r3).get("code") == "operation_id_content_mismatch",
          "同编号改内容被拒绝", r3)

    # 4. 入柜 PKG-DEMO-002（分拆故事主角）并由阿岭领走 -----------------------
    banner("4. 入柜 PKG-DEMO-002：纸单「青梧巷7号」；阿岭领件，领件单绑定 E-QW-07")
    st, r, _ = api.post("/api/packages", {
        "operation_id": "DEMO-OP-IN-002",
        "package_no": "PKG-DEMO-002",
        "paper_number": "青梧巷7号",
    })
    check(st == 200 and r["package"]["status"] == "claimable", "PKG-DEMO-002 入柜可领", r)

    st, r, _ = api.post("/api/packages/PKG-DEMO-002/claim", {
        "operation_id": "DEMO-OP-CLM-002-OLD",
        "courier_id": "COUR-LING",
        "courier_name": "阿岭（送件员）",
    })
    check(st == 200, "阿岭领取 PKG-DEMO-002", r)
    old_claim = r["claim"]
    old_no = old_claim["claim_no"]
    check(old_claim["entrance_id"] == "E-QW-07"
          and old_claim["house_number_at_claim"] == "青梧巷7号"
          and old_claim["claim_version"] == 1,
          "领件单记录领取时实体入口 E-QW-07、门牌与 v1 版本", old_claim)
    print(f"   旧领件单号：{old_no}（阿岭，E-QW-07 / 青梧巷7号 @v1）")

    # 其余在柜/在手/缺口件，用于重启后总览核对
    banner("4b. 另外登记 PKG-DEMO-003（19号将成死路）、004（11号不变，阿岭在手）、"
           "005（注明 v1 查无 99 号）")
    st, r, _ = api.post("/api/packages", {
        "operation_id": "DEMO-OP-IN-003", "package_no": "PKG-DEMO-003",
        "paper_number": "青梧巷19号"})
    check(st == 200, "PKG-DEMO-003 入柜（初判 E-QW-19 可领）", r)
    st, r, _ = api.post("/api/packages", {
        "operation_id": "DEMO-OP-IN-004", "package_no": "PKG-DEMO-004",
        "paper_number": "青梧巷11号"})
    check(st == 200, "PKG-DEMO-004 入柜", r)
    st, r, _ = api.post("/api/packages/PKG-DEMO-004/claim", {
        "operation_id": "DEMO-OP-CLM-004", "courier_id": "COUR-LING",
        "courier_name": "阿岭（送件员）"})
    check(st == 200 and r["claim"]["entrance_id"] == "E-QW-11",
          "PKG-DEMO-004 由阿岭领走（E-QW-11，v1）", r)
    held_004_no = r["claim"]["claim_no"]
    st, r, _ = api.post("/api/packages", {
        "operation_id": "DEMO-OP-IN-005", "package_no": "PKG-DEMO-005",
        "paper_number": "青梧巷99号", "version": 1})
    check(st == 200 and r["package"]["status"] == "awaiting_confirmation",
          "PKG-DEMO-005 注明 v1 但查无此门牌 -> 标缺少去处", r["package"]["resolution"])

    # 5. 发布 v2：旧号复用 + 迁移 + 分拆 + 无接替撤除 --------------------------
    banner("5. 柜台基于现行 v1 发布 v2 成批门牌表（一次事务，失败全滚）")
    st, r, _ = api.post("/api/versions", {
        "operation_id": "DEMO-OP-PUB-V2",
        "operator": "counter-林（柜台小林）",
        "base_version": 1,
        "note": "冬季换牌：3号旧牌复用至 E-QW-21；原3号迁 E-QW-03N；7号拆 A/B；19号撤除无接替",
        "entries": V2_ENTRIES,
        "removals": V2_REMOVALS,
    })
    check(st == 200 and r.get("current_version") == 2, "v2 发布成功", r)
    print(f"   受理序号 seq={r.get('seq')}；发布后在柜件状态重算：{r.get('package_status_recompute')}")
    v2 = r["version"]
    print("   v2 门牌表（门牌 -> 入口）：")
    for e in v2["entries"]:
        print(f"     {e['house_number']:<12} -> {e['entrance_id']}")
    print("   v2 撤除与接替：")
    for rm in v2["removals"]:
        succ = "、".join(rm["successor_ids"]) or "（零个接替）"
        print(f"     {rm['entrance_id']} -> {succ}")

    # 6. 故事 A：旧门牌复用，PKG-DEMO-001 仍沿旧入口 lineage 找到 E-QW-03N -----
    banner("6. 【故事一】旧门牌「青梧巷3号」已被 E-QW-21 复用；PKG-DEMO-001 不受新同号影响")
    st, v2map, _ = api.get("/api/versions/2")
    reused = {e["house_number"]: e["entrance_id"] for e in v2map["entries"]}
    check(reused.get("青梧巷3号") == "E-QW-21",
          "现行 v2 中「青梧巷3号」确实挂在另一处 E-QW-21（旧门牌复用）", reused)
    st, p1b, _ = api.get("/api/packages/PKG-DEMO-001")
    dests = p1b["resolution"]["destinations"]
    check(p1b["origins"] == [{"entrance_id": "E-QW-03", "found_versions": [1]}],
          "PKG-DEMO-001 的候选仍是入柜时保存的 E-QW-03（后续新同号 E-QW-21 未加入）",
          p1b["origins"])
    check([d["entrance_id"] for d in dests] == ["E-QW-03N"],
          "沿历次接替 E-QW-03 -> E-QW-03N 汇聚到唯一在用入口", dests)
    check(p1b["status"] == "claimable", "PKG-DEMO-001 保持可领（去处 E-QW-03N / 青梧巷3号附2号）",
          p1b["resolution"])
    print("   对照：若只查现行表，纸单「青梧巷3号」会被误送到复用处 E-QW-21；")
    print("         本系统按入柜冻结的原入口与接替链，正确送到 E-QW-03N。")

    # PKG-001 领取并在新入口签收（迁移链完整闭环）
    st, r, _ = api.post("/api/packages/PKG-DEMO-001/claim", {
        "operation_id": "DEMO-OP-CLM-001", "courier_id": "COUR-HE",
        "courier_name": "阿禾（送件员）"})
    check(st == 200 and r["claim"]["entrance_id"] == "E-QW-03N"
          and r["claim"]["house_number_at_claim"] == "青梧巷3号附2号"
          and r["claim"]["claim_version"] == 2,
          "PKG-DEMO-001 按新去处 E-QW-03N 领取（记录 v2 门牌）", r.get("claim"))
    no_001 = r["claim"]["claim_no"]
    st, r, _ = api.post(f"/api/claims/{no_001}/sign", {
        "operation_id": "DEMO-OP-SIGN-001", "scanned_entrance_id": "E-QW-03N"})
    check(st == 200 and r["claim"]["status"] == "signed"
          and r["claim"]["sign_version"] == 2
          and r["claim"]["sign_house_number"] == "青梧巷3号附2号",
          "在 E-QW-03N 扫码签收，签收记录锁定 v2 与当时门牌", r.get("claim"))

    # PKG-003 发布后变为缺口待确认
    st, p3, _ = api.get("/api/packages/PKG-DEMO-003")
    check(p3["status"] == "awaiting_confirmation"
          and p3["resolution"]["gaps"][0]["kind"] == "dead_end_removed"
          and p3["resolution"]["gaps"][0]["entrance_id"] == "E-QW-19",
          "PKG-DEMO-003 路径止于无接替的撤除入口 E-QW-19 -> 标出缺少去处",
          p3["resolution"]["gaps"])

    # PKG-006：v2 后入柜的 11 号件，唯一去处 E-QW-11，保持在柜可领
    st, r, _ = api.post("/api/packages", {
        "operation_id": "DEMO-OP-IN-006", "package_no": "PKG-DEMO-006",
        "paper_number": "青梧巷11号"})
    check(st == 200 and r["package"]["status"] == "claimable"
          and [d["entrance_id"] for d in r["package"]["resolution"]["destinations"]] == ["E-QW-11"],
          "PKG-DEMO-006（换版后入柜）唯一去处 E-QW-11，在柜可领", r.get("package", {}).get("resolution"))

    # 7. 故事二：已领件 PKG-DEMO-002 遇到分拆 -----------------------------------
    banner("7. 【故事二】阿岭手中的 PKG-DEMO-002 遇到 E-QW-07 一拆二；旧单不能在别处签收")
    st, r, _ = api.post(f"/api/claims/{old_no}/sign", {
        "operation_id": "DEMO-OP-SIGN-002-OLD-SCAN", "scanned_entrance_id": "E-QW-07"})
    d = api.detail(r)
    check(st == 409 and d.get("code") == "sign_destination_changed",
          "旧单扫旧入口码 E-QW-07：该入口已撤除且路径分出两处 -> 拒签", d)
    print("   系统给出的当前去处：",
          [x["entrance_id"] for x in d.get("resolution", {}).get("destinations", [])])

    st, r, _ = api.post(f"/api/claims/{old_no}/sign", {
        "operation_id": "DEMO-OP-SIGN-002-NEW-SCAN", "scanned_entrance_id": "E-QW-07A"})
    d = api.detail(r)
    check(st == 409 and d.get("code") == "scan_entrance_mismatch",
          "旧单扫分拆后的新入口 E-QW-07A：扫码入口≠领件入口 -> 拒签（旧单不能拿去别处）", d)

    st, r, _ = api.post("/api/packages/PKG-DEMO-002/claim", {
        "operation_id": "DEMO-OP-CLM-002-DIRECT", "courier_id": "COUR-HE",
        "courier_name": "阿禾（送件员）"})
    d = api.detail(r)
    check(st == 409 and d.get("code") == "package_already_claimed",
          "旧单仍有效时柜台不能把手中这件直接派给第二人", d)

    banner("7b. 先按原领件单登记实物退回（旧单失效，件回到柜台并按新链重算）")
    st, r, _ = api.post(f"/api/claims/{old_no}/return", {
        "operation_id": "DEMO-OP-RET-002",
        "reason": "E-QW-07 分拆为 A/B，原领件单无法签收；阿岭将实物交回柜台"})
    check(st == 200 and r["claim"]["status"] == "returned", "原领件单登记退回成功", r.get("claim"))
    p2 = r["package"]
    check(p2["status"] == "awaiting_confirmation"
          and sorted(x["entrance_id"] for x in p2["resolution"]["destinations"])
          == ["E-QW-07A", "E-QW-07B"],
          "退回后从原领入口 E-QW-07 追查，汇聚为两个候选 E-QW-07A/E-QW-07B",
          p2["resolution"])

    banner("7c. 柜员独立确认：候选完整但多于一个，只能在候选中选；先试候选外被拒，再选 E-QW-07A")
    st, r, _ = api.post("/api/packages/PKG-DEMO-002/confirm", {
        "operation_id": "DEMO-OP-CONF-002-BAD", "entrance_id": "E-QW-11",
        "note": "试图指定候选之外的 E-QW-11"})
    d = api.detail(r)
    check(st == 409 and d.get("code") == "outside_candidates",
          "候选完整仅多个时，指定候选外入口被拒绝", d)
    st, r, _ = api.post("/api/packages/PKG-DEMO-002/confirm", {
        "operation_id": "DEMO-OP-CONF-002-A", "entrance_id": "E-QW-07A",
        "note": "现场核对纸单「青梧巷7号」为主门 E-QW-07A；「7号附1号」为分拆副门 E-QW-07B"})
    check(st == 200 and r["package"]["status"] == "claimable"
          and r["package"]["anchor_entrance_id"] == "E-QW-07A",
          "柜员凭独立确认在候选中指定 E-QW-07A 并留说明", r.get("package"))

    banner("7d. 按新的去处重新领取给阿禾，新单扫码 E-QW-07A 签收")
    st, r, _ = api.post("/api/packages/PKG-DEMO-002/claim", {
        "operation_id": "DEMO-OP-CLM-002-NEW", "courier_id": "COUR-HE",
        "courier_name": "阿禾（送件员）"})
    check(st == 200 and r["claim"]["entrance_id"] == "E-QW-07A"
          and r["claim"]["claim_version"] == 2,
          "新领件单绑定确认入口 E-QW-07A @v2", r.get("claim"))
    new_no = r["claim"]["claim_no"]
    check(new_no != old_no, "生成了新的领件单号（原单已退回）", {"old": old_no, "new": new_no})

    st, r, _ = api.post(f"/api/claims/{new_no}/sign", {
        "operation_id": "DEMO-OP-SIGN-002-NEW", "scanned_entrance_id": "E-QW-07A"})
    check(st == 200, "新单在 E-QW-07A 签收成功", r)
    signed = r["claim"]
    check(signed["status"] == "signed" and signed["sign_version"] == 2
          and signed["sign_house_number"] == "青梧巷7号",
          "签收记录锁定实体入口 E-QW-07A、现行版本 v2、门牌「青梧巷7号」", signed)

    banner("7e. 签收后记录不可变：回查 PKG-DEMO-002 的两张领件单")
    st, p2final, _ = api.get("/api/packages/PKG-DEMO-002")
    check(p2final["status"] == "signed", "件状态为已签收", p2final["status"])
    by_no = {c["claim_no"]: c for c in p2final["claims"]}
    old_c = by_no[old_no]
    new_c = by_no[new_no]
    check(old_c["status"] == "returned" and old_c["courier_id"] == "COUR-LING"
          and old_c["entrance_id"] == "E-QW-07" and old_c["claim_version"] == 1,
          "旧单保留原领件信息（阿岭 / E-QW-07 / 青梧巷7号 @v1 / 已退回）", old_c)
    check(new_c["status"] == "signed" and new_c["courier_id"] == "COUR-HE"
          and new_c["sign_version"] == 2 and new_c["sign_house_number"] == "青梧巷7号",
          "新单保留原领信息与签收时版本/门牌，后续换号不改记录", new_c)

    # 8. 总览 ----------------------------------------------------------------
    banner("8. GET /api/overview：哪些在柜、在谁手上、缺什么确认、已在哪签收")
    st, ov, _ = api.get("/api/overview")
    check(st == 200, "总览可查询", ov)
    print("   计数：", json.dumps(ov["counts"], ensure_ascii=False))
    print("   在手：", [(h["package_no"], h["courier_id"], h["entrance_id"]) for h in ov["in_hand"]])
    print("   待确认：", [p["package_no"] for p in ov["awaiting_confirmation"]])
    print("   已签收：", [p["package_no"] for p in ov["signed"]])

    banner(f"剧本结束：{PASS} 项断言通过，{FAIL} 项失败")
    return 1 if FAIL else 0


def run_verify(api: Api) -> int:
    """后端重启后（同一 SQLite 文件）核对持久化与最终状态。"""
    global PASS, FAIL
    banner("重启后核对（verify）：后端已用同一 DELIVERY_DB 重新启动")
    st, h, _ = api.get("/health")
    check(st == 200 and h["current_version"] == 2, "重启后仍能读到现行版 v2", h)

    st, ov, _ = api.get("/api/overview")
    counts = ov["counts"]
    check(counts.get("total") == 6, f"共 6 件（实际 {counts.get('total')}）", counts)
    check(counts.get("signed") == 2, "2 件已签收：PKG-DEMO-001 / 002", counts)
    check(counts.get("claimed") == 1, "1 件在送件员手上：PKG-DEMO-004", counts)
    check(counts.get("awaiting_confirmation") == 2, "2 件待确认：PKG-DEMO-003 / 005", counts)
    check(counts.get("claimable") == 1, "1 件在柜可领：PKG-DEMO-006", counts)

    st, p1, _ = api.get("/api/packages/PKG-DEMO-001")
    check(p1["status"] == "signed"
          and p1["claims"][-1]["sign_version"] == 2
          and p1["claims"][-1]["sign_house_number"] == "青梧巷3号附2号"
          and p1["claims"][-1]["entrance_id"] == "E-QW-03N",
          "PKG-DEMO-001 签收记录在重启后完整保留（E-QW-03N @v2）", p1.get("claims"))

    st, p2, _ = api.get("/api/packages/PKG-DEMO-002")
    check(p2["status"] == "signed" and len(p2["claims"]) == 2,
          "PKG-DEMO-002 保留旧退回单与新签收单两张领件记录",
          [{"no": c["claim_no"], "status": c["status"]} for c in p2["claims"]])
    old = next(c for c in p2["claims"] if c["status"] == "returned")
    new = next(c for c in p2["claims"] if c["status"] == "signed")
    check(old["courier_id"] == "COUR-LING" and old["entrance_id"] == "E-QW-07"
          and old["claim_version"] == 1, "旧单：阿岭 / E-QW-07 / @v1 / returned", old)
    check(new["courier_id"] == "COUR-HE" and new["entrance_id"] == "E-QW-07A"
          and new["sign_version"] == 2 and new["sign_house_number"] == "青梧巷7号",
          "新单：阿禾 / E-QW-07A / 签收 @v2 / 青梧巷7号", new)

    st, p4, _ = api.get("/api/packages/PKG-DEMO-004")
    check(p4["status"] == "claimed" and p4["claims"][0]["status"] == "active"
          and p4["claims"][0]["courier_id"] == "COUR-LING"
          and p4["claims"][0]["entrance_id"] == "E-QW-11",
          "PKG-DEMO-004 仍在阿岭手上、有效领件单与 E-QW-11 可查", p4.get("claims"))

    st, p3, _ = api.get("/api/packages/PKG-DEMO-003")
    check(p3["status"] == "awaiting_confirmation"
          and p3["resolution"]["gaps"][0]["kind"] == "dead_end_removed",
          "PKG-DEMO-003 仍标记缺少去处（E-QW-19 无接替）", p3["resolution"])

    st, p5, _ = api.get("/api/packages/PKG-DEMO-005")
    check(p5["status"] == "awaiting_confirmation"
          and p5["resolution"]["gaps"][0]["kind"] == "original_not_found",
          "PKG-DEMO-005 仍标记原入口未找到", p5["resolution"])

    st, p6, _ = api.get("/api/packages/PKG-DEMO-006")
    check(p6["status"] == "claimable"
          and [d["entrance_id"] for d in p6["resolution"]["destinations"]] == ["E-QW-11"],
          "PKG-DEMO-006 仍在柜可领、唯一去处 E-QW-11", p6["resolution"])

    st, ev, _ = api.get("/api/events?limit=200")
    seqs = [e["seq"] for e in ev["events"]]
    check(seqs == sorted(seqs) and len(seqs) >= 15,
          f"受理顺序事件完整且 seq 单调（{len(seqs)} 条）", {"first": seqs[:3], "last": seqs[-3:]})

    banner(f"重启核对结束：{PASS} 项断言通过，{FAIL} 项失败")
    return 1 if FAIL else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="街道门牌送件后端可复跑示例")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--verify", action="store_true", help="重启后只做持久化核对")
    args = parser.parse_args()
    api = Api(args.base_url)
    try:
        return run_verify(api) if args.verify else run_scenario(api)
    except urllib.error.URLError as e:
        print(f"\n无法连接后端 {args.base_url}：{e}\n请先启动："
              "DELIVERY_DB=data/delivery.db python -m uvicorn app.main:app --port 8000")
        return 2


if __name__ == "__main__":
    sys.exit(main())
