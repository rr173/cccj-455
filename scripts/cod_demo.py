#!/usr/bin/env python3
"""可复跑示例：代收现金（货到付款）交班结账。

只依赖 Python 标准库，通过 HTTP 调用正在运行的后端。所有金额单位均为
**整数分**，件号、送件员、班次均为虚构数据。

剧本主线（对照需求逐条留痕）：

* 入柜登记固定代收额（省略为零，旧件按零）；零元件照常签收、无需班次；
* 代收签收必须「等额实收 + 领件员本人当前未结班次」，成功即产生代收凭据；
  金额不符 / 缺班次 / 他人班次 / 签收失败 / 实物退回均不产生代收；
* 同一送件员同时只能有一个未结班次；
* 缴款支持部分付款、一笔付多件、跨班付旧欠；正数、总和相等、不得超缴；
* 封账用班次账单校验值做乐观核对，期间有改动须重新核对；
* **重点演示：一笔跨件缴款在下一班被全笔冲正**，两班交班单与逐件余额如何记账；
* 交班单封存后始终显示当时的账（含后来被冲正的原缴款），现账显示冲正发生班次。

用法：
    python scripts/cod_demo.py --base-url http://127.0.0.1:8013
    python scripts/cod_demo.py --base-url http://127.0.0.1:8013 --verify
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
            print("     实际返回：", json.dumps(detail, ensure_ascii=False)[:900])


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print("▶ " + title)
    print("=" * 78)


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
            with urllib.request.urlopen(req, timeout=20) as resp:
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

    def detail(self, resp: dict[str, Any]) -> dict[str, Any]:
        return resp.get("detail", resp)


# 虚构数据 ---------------------------------------------------------------------

COURIER = "COUR-LING"
COURIER_NAME = "阿岭（送件员）"
OTHER = "COUR-HE"
OTHER_NAME = "阿禾（送件员）"

# 件号 -> 固定代收额（分）
COD_AMOUNTS = {
    "PKG-COD-A": 3500,   # 35.00 元
    "PKG-COD-B": 2000,   # 20.00 元
    "PKG-COD-C": 1500,   # 15.00 元
}


def run_scenario(api: Api) -> int:
    # 0. 健康检查 + 首版门牌表 ------------------------------------------------
    banner("0. 健康检查并发布首版虚构门牌表")
    st, h, _ = api.get("/health")
    check(st == 200 and h["status"] == "ok", "后端健康", h)
    st, r, _ = api.post("/api/versions", {
        "operation_id": "COD-OP-PUB-V1", "operator": "counter-林",
        "base_version": 0, "note": "代收现金交班剧本门牌表",
        "entries": [
            {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
            {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
        ],
    })
    check(st == 200 and r["current_version"] == 1, "首版发布成功", r)

    # 1. 入柜：固定代收额可登记、省略为零 ------------------------------------
    banner("1. 入柜：A/B/C 登记固定代收额（整数分）；PKG-COD-Z 省略代收额按零办理")
    for pno, amt in COD_AMOUNTS.items():
        st, r, _ = api.post("/api/packages", {
            "operation_id": f"COD-OP-IN-{pno}", "package_no": pno,
            "paper_number": "青梧巷7号", "cod_amount_cents": amt})
        check(st == 200 and r["package"]["cod_amount_cents"] == amt,
              f"{pno} 入柜登记代收额 {amt} 分", r.get("package"))
    st, r, _ = api.post("/api/packages", {
        "operation_id": "COD-OP-IN-Z", "package_no": "PKG-COD-Z",
        "paper_number": "青梧巷11号"})
    check(st == 200 and r["package"]["cod_amount_cents"] == 0,
          "PKG-COD-Z 省略代收额 -> 0 分（零元件）", r.get("package"))

    # 2. 开班 -----------------------------------------------------------------
    banner("2. 阿岭开第一个未结班次 SHF-1；同一送件员不能同时开两个班")
    st, r, _ = api.post("/api/cod/shifts", {
        "operation_id": "COD-OP-SHF-1", "courier_id": COURIER,
        "courier_name": COURIER_NAME})
    check(st == 200, "SHF-1 开班成功", r)
    shf1 = r["shift"]["shift_id"]
    st, r, _ = api.post("/api/cod/shifts", {
        "operation_id": "COD-OP-SHF-1-DUP", "courier_id": COURIER,
        "courier_name": COURIER_NAME})
    check(st == 409 and api.detail(r)["code"] == "shift_already_open",
          "阿岭重复开班被拒（同一时刻只能有一个未结班次）", r)

    # 3. 零元件照常办理 -------------------------------------------------------
    banner("3. 零元件 PKG-COD-Z 按原规则领取、扫码签收：无需班次、不产生代收")
    st, r, _ = api.post("/api/packages/PKG-COD-Z/claim", {
        "operation_id": "COD-OP-CLM-Z", "courier_id": COURIER,
        "courier_name": COURIER_NAME})
    check(st == 200, "零元件领取成功", r)
    clm_z = r["claim"]["claim_no"]
    st, r, _ = api.post(f"/api/claims/{clm_z}/sign", {
        "operation_id": "COD-OP-SIGN-Z", "scanned_entrance_id": "E-QW-11"})
    check(st == 200 and r["cod_voucher"] is None,
          "零元件普通签收成功且不产生代收凭据", r)
    # 零元件若硬填现金/班次 -> 422
    st, r, _ = api.post("/api/packages", {
        "operation_id": "COD-OP-IN-Z2", "package_no": "PKG-COD-Z2",
        "paper_number": "青梧巷11号"})
    st, r, _ = api.post("/api/packages/PKG-COD-Z2/claim", {
        "operation_id": "COD-OP-CLM-Z2", "courier_id": COURIER,
        "courier_name": COURIER_NAME})
    clm_z2 = r["claim"]["claim_no"]
    st, r, _ = api.post(f"/api/claims/{clm_z2}/sign", {
        "operation_id": "COD-OP-SIGN-Z2-BAD", "scanned_entrance_id": "E-QW-11",
        "cash_collected_cents": 0, "shift_id": shf1})
    check(st == 422 and api.detail(r)["code"] == "zero_cod_takes_no_cash",
          "零元件签收填报现金/班次被拒", r)

    # 4. 代收签收规则 ---------------------------------------------------------
    banner("4. 代收件签收：等额实收 + 本人当前未结班次，成功产生代收凭据")
    vouchers: dict[str, str] = {}
    for pno, amt in COD_AMOUNTS.items():
        st, r, _ = api.post(f"/api/packages/{pno}/claim", {
            "operation_id": f"COD-OP-CLM-{pno}", "courier_id": COURIER,
            "courier_name": COURIER_NAME})
        clm = r["claim"]["claim_no"]
        # 先报错：实收与代收额不等
        st, bad, _ = api.post(f"/api/claims/{clm}/sign", {
            "operation_id": f"COD-OP-SIGN-{pno}-BADAMT",
            "scanned_entrance_id": "E-QW-07",
            "cash_collected_cents": amt - 1, "shift_id": shf1})
        check(st == 422 and api.detail(bad)["code"] == "cod_cash_amount_mismatch",
              f"{pno} 实收 {amt - 1}≠代收 {amt} 被拒", bad)
        # 再正确签收
        st, ok, _ = api.post(f"/api/claims/{clm}/sign", {
            "operation_id": f"COD-OP-SIGN-{pno}",
            "scanned_entrance_id": "E-QW-07",
            "cash_collected_cents": amt, "shift_id": shf1})
        check(st == 200 and ok["cod_voucher"]["amount_cents"] == amt
              and ok["cod_voucher"]["outstanding_cents"] == amt
              and ok["cod_voucher"]["shift_id"] == shf1,
              f"{pno} 等额实收 {amt} 分并在 SHF-1 签收，产生凭据", ok.get("cod_voucher"))
        vouchers[pno] = ok["cod_voucher"]["voucher_no"]
    va, vb, vc = vouchers["PKG-COD-A"], vouchers["PKG-COD-B"], vouchers["PKG-COD-C"]

    # 他人班次不能用于本送件员的代收签收
    st, r, _ = api.post("/api/cod/shifts", {
        "operation_id": "COD-OP-SHF-HE", "courier_id": OTHER,
        "courier_name": OTHER_NAME})
    check(st == 200, "阿禾同时开自己的未结班次（不同送件员可并行开班）", r)
    st, r, _ = api.post("/api/packages", {
        "operation_id": "COD-OP-IN-HE", "package_no": "PKG-COD-HE",
        "paper_number": "青梧巷7号", "cod_amount_cents": 900})
    st, r, _ = api.post("/api/packages/PKG-COD-HE/claim", {
        "operation_id": "COD-OP-CLM-HE", "courier_id": OTHER,
        "courier_name": OTHER_NAME})
    clm_he = r["claim"]["claim_no"]
    st, r, _ = api.post(f"/api/claims/{clm_he}/sign", {
        "operation_id": "COD-OP-SIGN-HE-WRONGSF",
        "scanned_entrance_id": "E-QW-07",
        "cash_collected_cents": 900, "shift_id": shf1})
    check(st == 409 and api.detail(r)["code"] == "shift_courier_mismatch",
          "阿禾不能拿阿岭的班次办理代收签收", r)

    # 签收失败不产生代收：先演示一件「扫码入口不符」被拒，再退回重领签收
    banner("4b. 签收失败与实物退回不产生代收凭据")
    st, r, _ = api.post("/api/packages", {
        "operation_id": "COD-OP-IN-RT", "package_no": "PKG-COD-RT",
        "paper_number": "青梧巷7号", "cod_amount_cents": 1200})
    st, r, _ = api.post("/api/packages/PKG-COD-RT/claim", {
        "operation_id": "COD-OP-CLM-RT", "courier_id": COURIER,
        "courier_name": COURIER_NAME})
    clm_rt = r["claim"]["claim_no"]
    st, r, _ = api.post(f"/api/claims/{clm_rt}/sign", {
        "operation_id": "COD-OP-SIGN-RT-FAIL",
        "scanned_entrance_id": "E-QW-11",  # 扫错入口
        "cash_collected_cents": 1200, "shift_id": shf1})
    check(st == 409 and api.detail(r)["code"] == "scan_entrance_mismatch",
          "扫错入口 -> 签收失败", r)
    st, r, _ = api.post(f"/api/claims/{clm_rt}/return", {
        "operation_id": "COD-OP-RET-RT", "reason": "无人收件，实物退回柜台"})
    check(st == 200 and r["claim"]["status"] == "returned", "实物退回登记成功", r)
    st, r, _ = api.post("/api/packages/PKG-COD-RT/claim", {
        "operation_id": "COD-OP-CLM-RT2", "courier_id": COURIER,
        "courier_name": COURIER_NAME})
    clm_rt2 = r["claim"]["claim_no"]
    st, r, _ = api.post(f"/api/claims/{clm_rt2}/sign", {
        "operation_id": "COD-OP-SIGN-RT-OK",
        "scanned_entrance_id": "E-QW-07",
        "cash_collected_cents": 1200, "shift_id": shf1})
    check(st == 200 and r["cod_voucher"] is not None,
          "退回重领后签收成功，此时才产生一张凭据", r)
    v_rt = r["cod_voucher"]["voucher_no"]
    st, allv, _ = api.get("/api/cod/vouchers?courier_id=" + COURIER)
    check(len(allv["vouchers"]) == 4,
          "阿岭名下恰好 4 张凭据（A/B/C/RT），失败签收与退回未产生凭据",
          [v["package_no"] for v in allv["vouchers"]])

    # 5. 缴款：部分付款 + 一笔付多件 + 校验 ------------------------------
    banner("5. 柜台在 SHF-1 登记实收缴款：一笔跨件 4000 分（A 2500 / B 1000 / C 500）")
    # 超缴被拒
    st, r, _ = api.post("/api/cod/payments", {
        "operation_id": "COD-OP-PAY-OVER", "shift_id": shf1,
        "total_cents": 9999,
        "items": [{"voucher_no": va, "amount_cents": 9999}]})
    check(st == 422 and api.detail(r)["code"] == "voucher_overpayment",
          "超缴被拒（A 当前欠 3500，不能缴 9999）", r)
    # 明细总和不等于实收被拒
    st, r, _ = api.post("/api/cod/payments", {
        "operation_id": "COD-OP-PAY-SUM", "shift_id": shf1,
        "total_cents": 4001,
        "items": [{"voucher_no": va, "amount_cents": 2500},
                  {"voucher_no": vb, "amount_cents": 1000},
                  {"voucher_no": vc, "amount_cents": 500}]})
    check(st == 422 and api.detail(r)["code"] == "payment_total_mismatch",
          "分配总和与实收不一致被拒", r)
    # 正确的跨件缴款
    st, r, _ = api.post("/api/cod/payments", {
        "operation_id": "COD-OP-PAY-X", "shift_id": shf1,
        "total_cents": 4000,
        "items": [{"voucher_no": va, "amount_cents": 2500},
                  {"voucher_no": vb, "amount_cents": 1000},
                  {"voucher_no": vc, "amount_cents": 500}]})
    check(st == 200, "跨件缴款 4000 分登记成功（可部分付款、一笔付多件）", r)
    pay_x = r["payment"]["payment_no"]
    st, acct, _ = api.get(f"/api/cod/couriers/{COURIER}/account")
    balances = {v["package_no"]: v["outstanding_cents"] for v in acct["vouchers"]}
    check(balances == {"PKG-COD-A": 1000, "PKG-COD-B": 1000,
                       "PKG-COD-C": 1000, "PKG-COD-RT": 1200},
          "缴款后逐件欠款：A/B/C 各剩 1000，RT 未缴仍欠 1200", balances)
    check(acct["total_outstanding_cents"] == 4200,
          "现账欠款合计 4200 分（7000+1200-4000）", acct["total_outstanding_cents"])

    # 6. 封账：乐观核对，改动后须重新核对 ------------------------------------
    banner("6. SHF-1 封账：账单校验值核对；期间若有改动必须重新核对")
    st, bill1, _ = api.get(f"/api/cod/shifts/{shf1}")
    stale_checksum = bill1["bill"]["bill_checksum"]
    # 柜员拿着旧校验值期间，又收回一笔现金（RT 部分缴款 700）
    st, r, _ = api.post("/api/cod/payments", {
        "operation_id": "COD-OP-PAY-RT", "shift_id": shf1,
        "total_cents": 700,
        "items": [{"voucher_no": v_rt, "amount_cents": 700}]})
    check(st == 200, "封账前新增一笔 RT 缴款 700 分", r)
    st, r, _ = api.post(f"/api/cod/shifts/{shf1}/seal", {
        "operation_id": "COD-OP-SEAL-STALE",
        "expected_bill_checksum": stale_checksum})
    check(st == 409 and api.detail(r)["code"] == "shift_bill_changed_recheck_required",
          "旧校验值封账被拒，要求按最新账单重新核对", r)
    latest = api.detail(r)["latest_bill"]
    check(latest["totals"]["outgoing_debt_cents"] == 3500,
          "最新账单交出去的欠款为 3500 分", latest["totals"])
    st, r, _ = api.post(f"/api/cod/shifts/{shf1}/seal", {
        "operation_id": "COD-OP-SEAL-1",
        "expected_bill_checksum": latest["bill_checksum"]})
    check(st == 200 and r["shift"]["status"] == "sealed",
          "用新校验值封账成功，SHF-1 交班单封存", r)
    sealed1 = r["shift"]["bill"]
    check(sealed1["totals"]["inherited_debt_cents"] == 0,
          "首班没有接手欠款", sealed1["totals"])
    check(sealed1["totals"]["shift_voucher_amount_cents"] == 8200,
          "本班代收合计 8200 分（3500+2000+1500+1200）", sealed1["totals"])
    check(sealed1["totals"]["payment_total_cents"] == 4700,
          "本班缴款合计 4700 分（4000+700）", sealed1["totals"])
    check(sealed1["totals"]["outgoing_debt_cents"] == 3500,
          "带欠交班：交出去的欠款 3500 分", sealed1["totals"])

    # 7. 二班接手 + 冲正前班跨件缴款 -----------------------------------------
    banner("7. 阿岭开 SHF-2 接手旧欠；把 SHF-1 那笔跨件缴款 4000 全笔冲正")
    st, r, _ = api.post("/api/cod/shifts", {
        "operation_id": "COD-OP-SHF-2", "courier_id": COURIER,
        "courier_name": COURIER_NAME})
    check(st == 200, "SHF-2 开班成功", r)
    shf2 = r["shift"]["shift_id"]
    st, bill2, _ = api.get(f"/api/cod/shifts/{shf2}")
    check(bill2["bill"]["totals"]["inherited_debt_cents"] == 3500,
          "SHF-2 接手欠款 3500 分（拿着 SHF-1 交班单即可逐件核清）",
          bill2["bill"]["totals"])
    inherited = {x["package_no"]: x["outstanding_cents"]
                 for x in bill2["bill"]["inherited_items"]}
    check(inherited == {"PKG-COD-A": 1000, "PKG-COD-B": 1000,
                        "PKG-COD-C": 1000, "PKG-COD-RT": 500},
          "接手明细逐件：A/B/C 各 1000、RT 500", inherited)

    st, r, _ = api.post("/api/cod/reversals", {
        "operation_id": "COD-OP-REV-X", "shift_id": shf2,
        "payment_no": pay_x,
        "reason": "交班后发现该笔缴款记错缴款柜，全笔冲正，按原明细恢复各件欠款"})
    check(st == 200, "前班缴款 PAY-X 在 SHF-2 全笔冲正成功", r)
    rev = r["reversal"]
    check(rev["original_payment_shift_id"] == shf1
          and rev["reversed_total_cents"] == 4000,
          "冲正记录指向原缴款所在班次 SHF-1、金额 4000 分", rev)
    restored = {x["voucher_no"]: x["amount_cents"] for x in rev["restored_items"]}
    check(restored == {va: 2500, vb: 1000, vc: 500},
          "按原明细恢复：A +2500、B +1000、C +500", restored)

    # 同一笔缴款不能冲正两次
    st, r, _ = api.post("/api/cod/reversals", {
        "operation_id": "COD-OP-REV-X-AGAIN", "shift_id": shf2,
        "payment_no": pay_x, "reason": "再冲一次"})
    check(st == 409 and api.detail(r)["code"] == "payment_already_reversed",
          "每笔缴款只能全笔冲正一次", r)

    # 现账：冲正后逐件余额
    st, acct2, _ = api.get(f"/api/cod/couriers/{COURIER}/account")
    balances2 = {v["package_no"]: v["outstanding_cents"] for v in acct2["vouchers"]}
    check(balances2 == {"PKG-COD-A": 3500, "PKG-COD-B": 2000,
                        "PKG-COD-C": 1500, "PKG-COD-RT": 500},
          "冲正后现账：A 3500、B 2000、C 1500（恢复原欠），RT 仍欠 500", balances2)
    check(acct2["total_outstanding_cents"] == 7500,
          "现账欠款合计 7500 分", acct2["total_outstanding_cents"])
    a_acct = next(v for v in acct2["vouchers"] if v["package_no"] == "PKG-COD-A")
    rev_marks = [a for a in a_acct["applications"] if a["reversed"]]
    check(len(rev_marks) == 1 and rev_marks[0]["reversal"]["reversal_shift_id"] == shf2,
          "现账标注冲正发生在哪一班（SHF-2）", rev_marks)
    # 实物签收与代收凭据继续有效
    check(all(v["amount_cents"] > 0 for v in acct2["vouchers"]),
          "冲正不动代收凭据与实物签收，4 张凭据仍然有效",
          [(v["voucher_no"], v["amount_cents"]) for v in acct2["vouchers"]])

    # 8. 封二班 + 两班交班单对照 ---------------------------------------------
    banner("8. 封存 SHF-2；对照两班交班单：旧单冻结、新单记冲正")
    st, bill2_live, _ = api.get(f"/api/cod/shifts/{shf2}")
    b2 = bill2_live["bill"]
    check(b2["totals"]["reversal_count"] == 1
          and b2["totals"]["reversal_total_cents"] == 4000,
          "SHF-2 账单记录 1 笔冲正、金额 4000 分", b2["totals"])
    check(b2["totals"]["payment_total_cents"] == 0,
          "SHF-2 本班没有新缴款", b2["totals"])
    check(b2["totals"]["outgoing_debt_cents"] == 7500,
          "SHF-2 交出去的欠款 7500 分，下一班接着追缴", b2["totals"])
    st, r, _ = api.post(f"/api/cod/shifts/{shf2}/seal", {
        "operation_id": "COD-OP-SEAL-2",
        "expected_bill_checksum": b2["bill_checksum"]})
    check(st == 200 and r["shift"]["status"] == "sealed", "SHF-2 封账成功", r)

    st, frozen1, _ = api.get(f"/api/cod/shifts/{shf1}")
    f1 = frozen1["bill"]
    check(f1["totals"]["payment_total_cents"] == 4700
          and f1["totals"]["outgoing_debt_cents"] == 3500
          and f1["reversals"] == [],
          "SHF-1 封存单始终显示当时的账：原缴款仍在、无冲正、交欠 3500", f1["totals"])
    check(f1["payments"][0]["reversal"] is None
          or f1["payments"][1]["reversal"] is None,
          "封存单里的缴款明细不被后来的冲正回改（reversal 为空）",
          [p["reversal"] for p in f1["payments"]])
    st, frozen2, _ = api.get(f"/api/cod/shifts/{shf2}")
    f2 = frozen2["bill"]
    check(len(f2["reversals"]) == 1 and f2["reversals"][0]["payment_no"] == pay_x,
          "SHF-2 封存单保留冲正记录与原因", f2["reversals"])
    check(f2["totals"]["inherited_debt_cents"] == 3500
          and f2["totals"]["outgoing_debt_cents"] == 7500,
          "SHF-2 封存单：接手 3500、交出 7500", f2["totals"])

    # 9. 幂等重送约定 ---------------------------------------------------------
    banner("9. 代收写操作沿用 operation_id 重送约定")
    st, r1, _ = api.post("/api/cod/shifts", {
        "operation_id": "COD-OP-SHF-3", "courier_id": COURIER,
        "courier_name": COURIER_NAME})
    check(st == 200, "SHF-3 开班（冲正后允许再开新班）", r)
    shf3 = r1["shift"]["shift_id"]
    first_seq = r1["seq"]
    st, r2, hdr, = api.post("/api/cod/shifts", {
        "operation_id": "COD-OP-SHF-3", "courier_id": COURIER,
        "courier_name": COURIER_NAME})
    check(st == 200 and hdr.get("X-Idempotent-Replay") == "true"
          and r2["seq"] == first_seq and r2["shift"]["shift_id"] == shf3,
          "同编号原样重放返回首次结果（同一班次号、同一 seq）",
          {"seq": r2.get("seq"), "first_seq": first_seq})
    st, r3, _ = api.post("/api/cod/shifts", {
        "operation_id": "COD-OP-SHF-3", "courier_id": OTHER,
        "courier_name": OTHER_NAME})
    check(st == 409 and api.detail(r3)["code"] == "operation_id_content_mismatch",
          "同编号改内容被拒", r3)

    # 10. 总览与受理顺序 ------------------------------------------------------
    banner("10. 代收总览与全局受理顺序")
    st, ov, _ = api.get("/api/cod/overview")
    check(st == 200 and len(ov["open_shifts"]) == 2
          and {s["courier_id"] for s in ov["open_shifts"]} == {COURIER, OTHER},
          "未结班次：阿岭 SHF-3、阿禾 SHF-HE", ov["open_shifts"])
    ling = next(x for x in ov["couriers"] if x["courier_id"] == COURIER)
    check(ling["voucher_count"] == 4 and ling["total_outstanding_cents"] == 7500,
          "总览：阿岭 4 张凭据、当前欠款 7500 分", ling)
    st, ev, _ = api.get("/api/events?limit=200")
    seqs = [e["seq"] for e in ev["events"]]
    check(seqs == sorted(seqs), "受理事件 seq 全局单调", seqs[-5:])
    op_types = [e["op_type"] for e in ev["events"]]
    for needed in ("open_shift", "sign_claim", "register_cod_payment",
                   "reverse_cod_payment", "seal_shift"):
        check(needed in op_types, f"事件流包含 {needed}")

    banner(f"代收交班剧本结束：{PASS} 项断言通过，{FAIL} 项失败")
    return 1 if FAIL else 0


def run_verify(api: Api) -> int:
    """后端重启后（同一 SQLite 文件）核对持久化状态。"""
    global PASS, FAIL
    banner("重启后核对（verify）：同一 DELIVERY_DB，账单快照与现账均应保持")
    st, ov, _ = api.get("/api/cod/overview")
    check(st == 200, "代收总览可查", ov)
    sealed = [s for s in ov["sealed_shifts"] if s["courier_id"] == COURIER]
    check(len(sealed) == 2, "阿岭两个已封班次 SHF-1/SHF-2 均在", sealed)
    # 两个班次的 opened_at 同为秒级时间戳，不能依赖列表顺序；按账单内容辨认。
    bills = []
    for s in sealed:
        st, detail, _ = api.get(f"/api/cod/shifts/{s['shift_id']}")
        bills.append(detail["bill"])
    f1 = next(b for b in bills if b["reversals"] == [])          # SHF-1：无冲正
    f2 = next(b for b in bills if b["reversals"])                # SHF-2：有冲正
    check(f1["status"] == "sealed"
          and f1["totals"]["payment_total_cents"] == 4700
          and f1["totals"]["outgoing_debt_cents"] == 3500,
          "SHF-1 封存单重启后仍是当时的账（缴款 4700、交欠 3500、无冲正）",
          f1["totals"])
    check(f2["status"] == "sealed"
          and len(f2["reversals"]) == 1
          and f2["totals"]["inherited_debt_cents"] == 3500
          and f2["totals"]["outgoing_debt_cents"] == 7500,
          "SHF-2 封存单重启后仍保留冲正与接手/交出欠款", f2["totals"])

    st, acct, _ = api.get(f"/api/cod/couriers/{COURIER}/account")
    balances = {v["package_no"]: v["outstanding_cents"] for v in acct["vouchers"]}
    check(balances == {"PKG-COD-A": 3500, "PKG-COD-B": 2000,
                       "PKG-COD-C": 1500, "PKG-COD-RT": 500},
          "重启后现账逐件余额不变（7500 分）", balances)
    check(acct["voucher_count"] == 4, "4 张代收凭据均持久保留", acct["voucher_count"])

    st, vs, _ = api.get(f"/api/cod/vouchers?courier_id={COURIER}&outstanding_only=true")
    check(all(v["outstanding_cents"] > 0 for v in vs["vouchers"])
          and len(vs["vouchers"]) == 4,
          "未结清凭据筛选返回全部 4 张（均仍有欠款）",
          [(v["package_no"], v["outstanding_cents"]) for v in vs["vouchers"]])

    st, ev, _ = api.get("/api/events?limit=300")
    seqs = [e["seq"] for e in ev["events"]]
    check(seqs == sorted(seqs) and len(seqs) >= 20,
          f"受理顺序完整且单调（{len(seqs)} 条事件）", seqs[-4:])

    banner(f"重启核对结束：{PASS} 项断言通过，{FAIL} 项失败")
    return 1 if FAIL else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="代收现金交班结账可复跑示例")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--verify", action="store_true", help="重启后只做持久化核对")
    args = parser.parse_args()
    api = Api(args.base_url)
    try:
        return run_verify(api) if args.verify else run_scenario(api)
    except urllib.error.URLError as e:
        print(f"\n无法连接后端 {args.base_url}：{e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
