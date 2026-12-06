"""代收现金交班结账规则回归测试。

覆盖（虚构件号/送件员/金额，金额均为整数分）：

* 入柜固定代收额（省略为零、旧件按零）；零元件签收无需班次；
* 代收签收：等额实收 + 本人当前未结班次，产生代收凭据；
  金额不等、缺班次、他人班次、已封班次、零元件带现金均被拒；
* 签收失败/实物退回不产生代收凭据；
* 同一送件员同时只能有一个未结班次；
* 缴款：部分付款、一笔付多件、跨班付旧欠；正数/总和/不超缴校验；
* 冲正：全笔一次、可冲正前班缴款、按原明细恢复欠款、凭据与签收仍有效；
* 封账：校验值乐观核对，期间改动须重新核对；交班单冻结，后续冲正不改旧单；
* 现账逐件余额与冲正发生班次；首班无接手欠款、可带欠交班；
* 全部新写操作沿用 operation_id 幂等重送约定。
"""

from __future__ import annotations

import os
import pathlib
import tempfile
import unittest

from fastapi.testclient import TestClient

from app import db
from app.main import app


def fresh_client() -> TestClient:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="delivery-cod-"))
    os.environ["DELIVERY_DB"] = str(tmp / "cod.db")
    db.init_db()
    return TestClient(app)


def publish_v1(c: TestClient, op: str = "COD-OP-V1") -> None:
    r = c.post(
        "/api/versions",
        json={
            "operation_id": op,
            "operator": "clerk-林",
            "base_version": 0,
            "entries": [
                {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
                {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
            ],
        },
    )
    assert r.status_code == 200, r.text


def intake(
    c: TestClient,
    package_no: str,
    paper: str = "青梧巷7号",
    cod: int = 0,
    op: str | None = None,
):
    body = {
        "operation_id": op or f"OP-IN-{package_no}",
        "package_no": package_no,
        "paper_number": paper,
    }
    if cod:
        body["cod_amount_cents"] = cod
    r = c.post("/api/packages", json=body)
    assert r.status_code == 200, r.text
    return r.json()["package"]


def claim(c: TestClient, package_no: str, courier_id="COUR-LING",
          courier_name="阿岭", op: str | None = None):
    r = c.post(
        f"/api/packages/{package_no}/claim",
        json={
            "operation_id": op or f"OP-CLM-{package_no}",
            "courier_id": courier_id,
            "courier_name": courier_name,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["claim"]


def open_shift(c: TestClient, courier_id="COUR-LING", courier_name="阿岭",
               op: str | None = None):
    r = c.post(
        "/api/cod/shifts",
        json={
            "operation_id": op or f"OP-SHF-OPEN-{courier_id}",
            "courier_id": courier_id,
            "courier_name": courier_name,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["shift"]


def cod_sign(c: TestClient, claim_no: str, entrance: str, shift_id: str,
             cash: int, op: str):
    return c.post(
        f"/api/claims/{claim_no}/sign",
        json={
            "operation_id": op,
            "scanned_entrance_id": entrance,
            "cash_collected_cents": cash,
            "shift_id": shift_id,
        },
    )


def normal_sign(c: TestClient, claim_no: str, entrance: str, op: str):
    return c.post(
        f"/api/claims/{claim_no}/sign",
        json={"operation_id": op, "scanned_entrance_id": entrance},
    )


class IntakeAndZeroCodTests(unittest.TestCase):
    def test_cod_default_zero_and_zero_package_signs_without_shift(self):
        with fresh_client() as c:
            publish_v1(c)
            pkg = intake(c, "PKG-Z-1")  # 省略代收额
            self.assertEqual(pkg["cod_amount_cents"], 0)
            self.assertIsNone(pkg["cod_voucher"])
            cl = claim(c, "PKG-Z-1", op="OP-CLM-Z1")
            r = normal_sign(c, cl["claim_no"], "E-QW-07", "OP-SIGN-Z1")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIsNone(r.json()["cod_voucher"])
            pkg2 = c.get("/api/packages/PKG-Z-1").json()
            self.assertIsNone(pkg2["cod_voucher"])
            self.assertEqual(c.get("/api/cod/vouchers").json()["vouchers"], [])

    def test_zero_cod_sign_rejects_cash_and_shift(self):
        with fresh_client() as c:
            publish_v1(c)
            intake(c, "PKG-Z-2")
            sh = open_shift(c)
            cl = claim(c, "PKG-Z-2", op="OP-CLM-Z2")
            r = cod_sign(c, cl["claim_no"], "E-QW-07", sh["shift_id"], 0,
                         "OP-SIGN-Z2-BAD")
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "zero_cod_takes_no_cash")


class CodSignRuleTests(unittest.TestCase):
    def test_cod_sign_requires_equal_cash_and_own_open_shift_and_creates_voucher(self):
        with fresh_client() as c:
            publish_v1(c)
            intake(c, "PKG-C-1", cod=1500)
            sh = open_shift(c)
            cl = claim(c, "PKG-C-1", op="OP-CLM-C1")

            # 缺实收/班次
            r = c.post(f"/api/claims/{cl['claim_no']}/sign",
                       json={"operation_id": "OP-SIGN-NOCASH",
                             "scanned_entrance_id": "E-QW-07"})
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "cod_cash_or_shift_missing")

            # 金额不等
            r = cod_sign(c, cl["claim_no"], "E-QW-07", sh["shift_id"], 1499,
                         "OP-SIGN-BADAMT")
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "cod_cash_amount_mismatch")

            # 不存在的班次
            r = cod_sign(c, cl["claim_no"], "E-QW-07", "SHF-NOPE", 1500,
                         "OP-SIGN-NOSHIFT")
            self.assertEqual(r.status_code, 404)
            self.assertEqual(r.json()["detail"]["code"], "shift_not_found")

            # 他人班次
            sh_other = open_shift(c, courier_id="COUR-HE", courier_name="阿禾",
                                   op="OP-SHF-OPEN-HE")
            r = cod_sign(c, cl["claim_no"], "E-QW-07", sh_other["shift_id"], 1500,
                         "OP-SIGN-OTHERSHIFT")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "shift_courier_mismatch")

            # 正确签收：等额实收 + 本人未结班次
            r = cod_sign(c, cl["claim_no"], "E-QW-07", sh["shift_id"], 1500,
                         "OP-SIGN-OK")
            self.assertEqual(r.status_code, 200, r.text)
            vch = r.json()["cod_voucher"]
            self.assertEqual(vch["amount_cents"], 1500)
            self.assertEqual(vch["outstanding_cents"], 1500)
            self.assertEqual(vch["shift_id"], sh["shift_id"])
            self.assertEqual(vch["claim_no"], cl["claim_no"])
            self.assertEqual(vch["package_no"], "PKG-C-1")

            # 件上能回查到凭据
            pkg = c.get("/api/packages/PKG-C-1").json()
            self.assertEqual(pkg["cod_voucher"]["voucher_no"], vch["voucher_no"])

    def test_failed_sign_and_return_create_no_voucher(self):
        with fresh_client() as c:
            publish_v1(c)
            intake(c, "PKG-C-2", cod=2000)
            sh = open_shift(c)
            cl = claim(c, "PKG-C-2", op="OP-CLM-C2")
            # 扫码入口不符 -> 拒签，无凭据
            r = cod_sign(c, cl["claim_no"], "E-QW-11", sh["shift_id"], 2000,
                         "OP-SIGN-WRONGSCAN")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "scan_entrance_mismatch")
            self.assertEqual(c.get("/api/cod/vouchers").json()["vouchers"], [])

            # 实物退回 -> 无凭据
            r = c.post(f"/api/claims/{cl['claim_no']}/return",
                       json={"operation_id": "OP-RET-C2", "reason": "无人收件，退回"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(c.get("/api/cod/vouchers").json()["vouchers"], [])

            # 重新领取后可正常代收签收
            cl2 = claim(c, "PKG-C-2", op="OP-CLM-C2-2")
            r = cod_sign(c, cl2["claim_no"], "E-QW-07", sh["shift_id"], 2000,
                         "OP-SIGN-C2-OK")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(len(c.get("/api/cod/vouchers").json()["vouchers"]), 1)

    def test_sign_into_sealed_shift_rejected(self):
        with fresh_client() as c:
            publish_v1(c)
            intake(c, "PKG-C-3", cod=800)
            sh = open_shift(c)
            cl = claim(c, "PKG-C-3", op="OP-CLM-C3")
            chk = c.get(f"/api/cod/shifts/{sh['shift_id']}").json()["bill"]["bill_checksum"]
            r = c.post(f"/api/cod/shifts/{sh['shift_id']}/seal",
                       json={"operation_id": "OP-SEAL-EMPTY",
                             "expected_bill_checksum": chk})
            self.assertEqual(r.status_code, 200, r.text)
            r = cod_sign(c, cl["claim_no"], "E-QW-07", sh["shift_id"], 800,
                         "OP-SIGN-SEALED")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "shift_not_open")


class ShiftUniquenessTests(unittest.TestCase):
    def test_one_open_shift_per_courier(self):
        with fresh_client() as c:
            sh = open_shift(c)
            r = c.post("/api/cod/shifts",
                       json={"operation_id": "OP-SHF-DUP",
                             "courier_id": "COUR-LING", "courier_name": "阿岭"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "shift_already_open")
            # 另一名送件员可同时开班
            sh2 = open_shift(c, courier_id="COUR-HE", courier_name="阿禾",
                             op="OP-SHF-OPEN-HE2")
            self.assertEqual(sh2["status"], "open")
            self.assertNotEqual(sh["shift_id"], sh2["shift_id"])


class BillAccountingInvariantTests(unittest.TestCase):
    def test_bill_identity_incoming_plus_cod_minus_payments_plus_reversals(self):
        """交班单恒等式：接手欠款 + 本班代收 - 本班缴款 + 本班冲正 = 交出欠款。"""
        with fresh_client() as c:
            publish_v1(c)
            sh1 = open_shift(c, op="OP-INV-SHF-1")
            # 两张凭据 1000 + 2000
            voucher_nos = []
            for i, amt in enumerate((1000, 2000), start=1):
                pno = f"PKG-INV-{i}"
                intake(c, pno, cod=amt)
                cl = claim(c, pno, op=f"OP-INV-CLM-{i}")
                r = cod_sign(c, cl["claim_no"], "E-QW-07", sh1["shift_id"], amt,
                             f"OP-INV-SIGN-{i}")
                voucher_nos.append(r.json()["cod_voucher"]["voucher_no"])
            v1, v2 = voucher_nos
            # 缴款 2500：v1 全清 1000、v2 部分 1500
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-INV-PAY", "shift_id": sh1["shift_id"],
                "total_cents": 2500,
                "items": [{"voucher_no": v1, "amount_cents": 1000},
                          {"voucher_no": v2, "amount_cents": 1500}]})
            self.assertEqual(r.status_code, 200, r.text)
            pay_no = r.json()["payment"]["payment_no"]

            b1 = c.get(f"/api/cod/shifts/{sh1['shift_id']}").json()["bill"]
            t = b1["totals"]
            self.assertEqual(
                t["inherited_debt_cents"] + t["shift_voucher_amount_cents"]
                - t["payment_total_cents"] + t["reversal_total_cents"],
                t["outgoing_debt_cents"],
            )
            self.assertEqual(t["outgoing_debt_cents"], 500)

            # 封一班、开二班并冲正（+2500），再在二班新缴 500
            r = c.post(f"/api/cod/shifts/{sh1['shift_id']}/seal", json={
                "operation_id": "OP-INV-SEAL-1",
                "expected_bill_checksum": b1["bill_checksum"]})
            self.assertEqual(r.status_code, 200, r.text)
            sh2 = open_shift(c, op="OP-INV-SHF-2")
            r = c.post("/api/cod/reversals", json={
                "operation_id": "OP-INV-REV", "shift_id": sh2["shift_id"],
                "payment_no": pay_no, "reason": "记错，全笔冲正"})
            self.assertEqual(r.status_code, 200, r.text)
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-INV-PAY2", "shift_id": sh2["shift_id"],
                "total_cents": 500,
                "items": [{"voucher_no": v2, "amount_cents": 500}]})
            self.assertEqual(r.status_code, 200, r.text)

            b2 = c.get(f"/api/cod/shifts/{sh2['shift_id']}").json()["bill"]
            t2 = b2["totals"]
            # 接手 500 + 本班代收 0 - 本班缴款 500 + 本班冲正 2500 = 交出 2500
            self.assertEqual(
                t2["inherited_debt_cents"] + t2["shift_voucher_amount_cents"]
                - t2["payment_total_cents"] + t2["reversal_total_cents"],
                t2["outgoing_debt_cents"],
            )
            self.assertEqual(t2["inherited_debt_cents"], 500)
            self.assertEqual(t2["outgoing_debt_cents"], 2500)
            # 现账逐件：v1 恢复欠 1000、v2 欠 2000-1500+1500-500 = 1500，合计 2500
            acct = c.get("/api/cod/couriers/COUR-LING/account").json()
            bals = {v["voucher_no"]: v["outstanding_cents"] for v in acct["vouchers"]}
            self.assertEqual(bals, {v1: 1000, v2: 1500})
            self.assertEqual(acct["total_outstanding_cents"], 2500)


class PaymentValidationTests(unittest.TestCase):
    def _three_vouchers(self, c: TestClient):
        publish_v1(c)
        sh = open_shift(c)
        nos = []
        for i, amt in enumerate((1000, 2000, 3000), start=1):
            pno = f"PKG-P-{i}"
            intake(c, pno, cod=amt)
            cl = claim(c, pno, op=f"OP-CLM-{pno}")
            r = cod_sign(c, cl["claim_no"], "E-QW-07", sh["shift_id"], amt,
                         f"OP-SIGN-{pno}")
            assert r.status_code == 200, r.text
            nos.append(r.json()["cod_voucher"]["voucher_no"])
        return sh, nos

    def test_partial_multi_voucher_payment_and_overpayment_guard(self):
        with fresh_client() as c:
            sh, (v1, v2, v3) = self._three_vouchers(c)

            # 明细含非正数 -> 422（pydantic gt=0 先拦，这里构造服务端重复/超缴场景）
            # 超缴：v1 欠 1000，分配 1200
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-OVER", "shift_id": sh["shift_id"],
                "total_cents": 1200,
                "items": [{"voucher_no": v1, "amount_cents": 1200}]})
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "voucher_overpayment")

            # 总和不等于实收
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-SUM", "shift_id": sh["shift_id"],
                "total_cents": 999,
                "items": [{"voucher_no": v1, "amount_cents": 500},
                          {"voucher_no": v2, "amount_cents": 400}]})
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "payment_total_mismatch")

            # 同笔重复凭据
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-DUPV", "shift_id": sh["shift_id"],
                "total_cents": 900,
                "items": [{"voucher_no": v1, "amount_cents": 500},
                          {"voucher_no": v1, "amount_cents": 400}]})
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "duplicate_voucher_in_payment")

            # 正常：一笔付多件 + 部分付款（v1 付 600、v2 付 400，共 1000）
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-1", "shift_id": sh["shift_id"],
                "total_cents": 1000,
                "items": [{"voucher_no": v1, "amount_cents": 600},
                          {"voucher_no": v2, "amount_cents": 400}]})
            self.assertEqual(r.status_code, 200, r.text)
            pay1 = r.json()["payment"]
            self.assertEqual(pay1["total_cents"], 1000)
            self.assertEqual(len(pay1["items"]), 2)

            acct = c.get("/api/cod/couriers/COUR-LING/account").json()
            balances = {v["voucher_no"]: v["outstanding_cents"] for v in acct["vouchers"]}
            self.assertEqual(balances[v1], 400)
            self.assertEqual(balances[v2], 1600)
            self.assertEqual(balances[v3], 3000)
            self.assertEqual(acct["total_outstanding_cents"], 5000)

            # v1 剩余 400 再缴清 -> settled
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-2", "shift_id": sh["shift_id"],
                "total_cents": 400,
                "items": [{"voucher_no": v1, "amount_cents": 400}]})
            self.assertEqual(r.status_code, 200, r.text)
            v1_detail = c.get(f"/api/cod/vouchers/{v1}").json()
            self.assertEqual(v1_detail["outstanding_cents"], 0)
            self.assertTrue(v1_detail["settled"])
            # 已结清凭据不能再缴款（超缴，欠款 0）
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-3", "shift_id": sh["shift_id"],
                "total_cents": 10,
                "items": [{"voucher_no": v1, "amount_cents": 10}]})
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "voucher_overpayment")

    def test_payment_rejects_other_courier_voucher_and_sealed_shift(self):
        with fresh_client() as c:
            publish_v1(c)
            sh_ling = open_shift(c)
            sh_he = open_shift(c, courier_id="COUR-HE", courier_name="阿禾",
                               op="OP-SHF-HE")
            intake(c, "PKG-L-1", cod=1000)
            cl = claim(c, "PKG-L-1", op="OP-CLM-L1")
            r = cod_sign(c, cl["claim_no"], "E-QW-07", sh_ling["shift_id"], 1000,
                         "OP-SIGN-L1")
            v_ling = r.json()["cod_voucher"]["voucher_no"]
            pay_body = {
                "operation_id": "OP-PAY-CROSS", "shift_id": sh_he["shift_id"],
                "total_cents": 1000,
                "items": [{"voucher_no": v_ling, "amount_cents": 1000}]}
            # 阿禾的班不能核销阿岭的凭据
            r = c.post("/api/cod/payments", json=pay_body)
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "voucher_courier_mismatch")

            # 阿岭自己缴款成功，随后阿禾的班也不能冲正阿岭的缴款
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-LING", "shift_id": sh_ling["shift_id"],
                "total_cents": 1000,
                "items": [{"voucher_no": v_ling, "amount_cents": 1000}]})
            self.assertEqual(r.status_code, 200, r.text)
            pay_no = r.json()["payment"]["payment_no"]
            r = c.post("/api/cod/reversals", json={
                "operation_id": "OP-REV-CROSS", "shift_id": sh_he["shift_id"],
                "payment_no": pay_no, "reason": "试图在别的送件员班里冲正"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "reversal_courier_mismatch")


class ReversalAndSealedBillTests(unittest.TestCase):
    def test_reverse_previous_shift_payment_restores_debts_but_keeps_snapshot(self):
        with fresh_client() as c:
            publish_v1(c)
            # --- 首班 SHF-1：两张凭据，一笔跨件缴款，带欠封账 ---
            sh1 = open_shift(c, op="OP-SHF-1")
            intake(c, "PKG-R-1", cod=1000)
            cl1 = claim(c, "PKG-R-1", op="OP-CLM-R1")
            r = cod_sign(c, cl1["claim_no"], "E-QW-07", sh1["shift_id"], 1000,
                         "OP-SIGN-R1")
            v1 = r.json()["cod_voucher"]["voucher_no"]
            intake(c, "PKG-R-2", cod=2000)
            cl2 = claim(c, "PKG-R-2", op="OP-CLM-R2")
            r = cod_sign(c, cl2["claim_no"], "E-QW-07", sh1["shift_id"], 2000,
                         "OP-SIGN-R2")
            v2 = r.json()["cod_voucher"]["voucher_no"]

            # 跨件缴款 1500：v1 付 1000（结清）、v2 付 500（部分）
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-X", "shift_id": sh1["shift_id"],
                "total_cents": 1500,
                "items": [{"voucher_no": v1, "amount_cents": 1000},
                          {"voucher_no": v2, "amount_cents": 500}]})
            self.assertEqual(r.status_code, 200, r.text)
            pay_no = r.json()["payment"]["payment_no"]

            bill1 = c.get(f"/api/cod/shifts/{sh1['shift_id']}").json()["bill"]
            self.assertEqual(bill1["totals"]["inherited_debt_cents"], 0)  # 首班无接手欠款
            self.assertEqual(bill1["totals"]["shift_voucher_amount_cents"], 3000)
            self.assertEqual(bill1["totals"]["payment_total_cents"], 1500)
            self.assertEqual(bill1["totals"]["outgoing_debt_cents"], 1500)
            outgoing = {x["voucher_no"]: x["outstanding_cents"]
                        for x in bill1["outgoing_items"]}
            # v1 已结清（欠款 0），不出现在交欠清单；只有 v2 带欠 1500 交班
            self.assertEqual(outgoing, {v2: 1500})
            self.assertEqual(len(bill1["outgoing_items"]), 1)

            chk = bill1["bill_checksum"]
            r = c.post(f"/api/cod/shifts/{sh1['shift_id']}/seal",
                       json={"operation_id": "OP-SEAL-1",
                             "expected_bill_checksum": chk})
            self.assertEqual(r.status_code, 200, r.text)
            sealed1 = r.json()["shift"]["bill"]
            self.assertEqual(sealed1["status"], "sealed")

            # --- 二班 SHF-2：接手欠款 1500，冲正首班那笔缴款 ---
            sh2 = open_shift(c, op="OP-SHF-2")
            bill2 = c.get(f"/api/cod/shifts/{sh2['shift_id']}").json()["bill"]
            self.assertEqual(bill2["totals"]["inherited_debt_cents"], 1500)
            inherited = {x["voucher_no"]: x["outstanding_cents"]
                         for x in bill2["inherited_items"]}
            self.assertEqual(inherited, {v2: 1500})

            # 冲正前班缴款
            r = c.post("/api/cod/reversals", json={
                "operation_id": "OP-REV-1", "shift_id": sh2["shift_id"],
                "payment_no": pay_no,
                "reason": "交班后发现该笔缴款记错柜号，全笔冲正并按原明细恢复欠款"})
            self.assertEqual(r.status_code, 200, r.text)
            rev = r.json()["reversal"]
            self.assertEqual(rev["original_payment_shift_id"], sh1["shift_id"])
            self.assertEqual(rev["reversed_total_cents"], 1500)
            restored = {x["voucher_no"]: x["amount_cents"] for x in rev["restored_items"]}
            self.assertEqual(restored, {v1: 1000, v2: 500})

            # 现账：按原明细恢复，v1 欠 1000、v2 欠 2000；凭据与签收仍有效
            acct = c.get("/api/cod/couriers/COUR-LING/account").json()
            balances = {v["voucher_no"]: v["outstanding_cents"] for v in acct["vouchers"]}
            self.assertEqual(balances, {v1: 1000, v2: 2000})
            self.assertEqual(acct["total_outstanding_cents"], 3000)
            for v in acct["vouchers"]:
                self.assertFalse(v["settled"] if v["outstanding_cents"] else True)
            # 现账标注冲正发生在哪班
            v1_acct = next(v for v in acct["vouchers"] if v["voucher_no"] == v1)
            app0 = v1_acct["applications"][0]
            self.assertTrue(app0["reversed"])
            self.assertEqual(app0["reversal"]["reversal_shift_id"], sh2["shift_id"])

            # 同一缴款不能再次冲正
            r = c.post("/api/cod/reversals", json={
                "operation_id": "OP-REV-2", "shift_id": sh2["shift_id"],
                "payment_no": pay_no, "reason": "再冲一次"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "payment_already_reversed")

            # 封二班
            bill2_live = c.get(f"/api/cod/shifts/{sh2['shift_id']}").json()["bill"]
            self.assertEqual(bill2_live["totals"]["reversal_total_cents"], 1500)
            self.assertEqual(bill2_live["totals"]["payment_total_cents"], 0)
            self.assertEqual(bill2_live["totals"]["outgoing_debt_cents"], 3000)
            r = c.post(f"/api/cod/shifts/{sh2['shift_id']}/seal",
                       json={"operation_id": "OP-SEAL-2",
                             "expected_bill_checksum": bill2_live["bill_checksum"]})
            self.assertEqual(r.status_code, 200, r.text)

            # 旧交班单始终显示当时的账：首班快照里原缴款仍在、交欠仍为 1500，
            # 不含后来在二班发生的冲正。
            frozen1 = c.get(f"/api/cod/shifts/{sh1['shift_id']}").json()["bill"]
            self.assertEqual(frozen1["totals"]["payment_total_cents"], 1500)
            self.assertEqual(frozen1["totals"]["outgoing_debt_cents"], 1500)
            self.assertEqual(frozen1["reversals"], [])
            pay_in_snapshot = frozen1["payments"][0]
            self.assertIsNone(pay_in_snapshot["reversal"])
            # 二班快照记录了这笔冲正及其原因
            frozen2 = c.get(f"/api/cod/shifts/{sh2['shift_id']}").json()["bill"]
            self.assertEqual(len(frozen2["reversals"]), 1)
            self.assertEqual(frozen2["reversals"][0]["payment_no"], pay_no)
            self.assertEqual(frozen2["totals"]["inherited_debt_cents"], 1500)
            self.assertEqual(frozen2["totals"]["outgoing_debt_cents"], 3000)

    def test_seal_requires_fresh_checksum_after_change(self):
        with fresh_client() as c:
            publish_v1(c)
            sh = open_shift(c)
            intake(c, "PKG-S-1", cod=500)
            cl = claim(c, "PKG-S-1", op="OP-CLM-S1")
            r = cod_sign(c, cl["claim_no"], "E-QW-07", sh["shift_id"], 500,
                         "OP-SIGN-S1")
            v = r.json()["cod_voucher"]["voucher_no"]
            bill = c.get(f"/api/cod/shifts/{sh['shift_id']}").json()["bill"]
            stale = bill["bill_checksum"]

            # 柜员拿着旧校验值期间，班里又登记了一笔缴款
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-S", "shift_id": sh["shift_id"],
                "total_cents": 500,
                "items": [{"voucher_no": v, "amount_cents": 500}]})
            self.assertEqual(r.status_code, 200, r.text)

            r = c.post(f"/api/cod/shifts/{sh['shift_id']}/seal",
                       json={"operation_id": "OP-SEAL-STALE",
                             "expected_bill_checksum": stale})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"],
                             "shift_bill_changed_recheck_required")
            latest = r.json()["detail"]["latest_bill"]
            self.assertEqual(latest["totals"]["outgoing_debt_cents"], 0)

            # 重新核对后用新校验值封账成功
            r = c.post(f"/api/cod/shifts/{sh['shift_id']}/seal",
                       json={"operation_id": "OP-SEAL-OK",
                             "expected_bill_checksum": latest["bill_checksum"]})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["shift"]["status"], "sealed")
            # 封账后不能再在该班缴款
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-PAY-AFTER-SEAL", "shift_id": sh["shift_id"],
                "total_cents": 1,
                "items": [{"voucher_no": v, "amount_cents": 1}]})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "shift_not_open")


class CrossShiftPaymentAndSameShiftReversalTests(unittest.TestCase):
    def test_pay_inherited_debt_in_next_shift_and_reverse_within_same_shift(self):
        with fresh_client() as c:
            publish_v1(c)
            # 首班：一张 3000 分凭据，缴款 1000（部分），带欠 2000 封账
            sh1 = open_shift(c, op="OP-X-SHF-1")
            intake(c, "PKG-X-1", cod=3000)
            cl = claim(c, "PKG-X-1", op="OP-X-CLM-1")
            r = cod_sign(c, cl["claim_no"], "E-QW-07", sh1["shift_id"], 3000,
                         "OP-X-SIGN-1")
            v = r.json()["cod_voucher"]["voucher_no"]
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-X-PAY-1", "shift_id": sh1["shift_id"],
                "total_cents": 1000,
                "items": [{"voucher_no": v, "amount_cents": 1000}]})
            self.assertEqual(r.status_code, 200, r.text)
            pay1 = r.json()["payment"]["payment_no"]
            bill1 = c.get(f"/api/cod/shifts/{sh1['shift_id']}").json()["bill"]
            self.assertEqual(bill1["totals"]["outgoing_debt_cents"], 2000)
            r = c.post(f"/api/cod/shifts/{sh1['shift_id']}/seal", json={
                "operation_id": "OP-X-SEAL-1",
                "expected_bill_checksum": bill1["bill_checksum"]})
            self.assertEqual(r.status_code, 200, r.text)

            # 二班接手 2000 欠款；在二班直接核销旧班凭据（跨班付旧欠）
            sh2 = open_shift(c, op="OP-X-SHF-2")
            bill2 = c.get(f"/api/cod/shifts/{sh2['shift_id']}").json()["bill"]
            self.assertEqual(bill2["totals"]["inherited_debt_cents"], 2000)
            r = c.post("/api/cod/payments", json={
                "operation_id": "OP-X-PAY-2", "shift_id": sh2["shift_id"],
                "total_cents": 1500,
                "items": [{"voucher_no": v, "amount_cents": 1500}]})
            self.assertEqual(r.status_code, 200, r.text)  # 旧欠可在下一班继续缴
            self.assertEqual(
                c.get(f"/api/cod/vouchers/{v}").json()["outstanding_cents"], 500)

            # 同一班次内冲正本班缴款（冲正不限于前班，本班记错也可冲）
            r = c.post("/api/cod/reversals", json={
                "operation_id": "OP-X-REV-2", "shift_id": sh2["shift_id"],
                "payment_no": r.json()["payment"]["payment_no"],
                "reason": "当班发现金额记错，全笔冲正"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["reversal"]["shift_id"], sh2["shift_id"])
            # 恢复到接手时的 2000 欠款
            self.assertEqual(
                c.get(f"/api/cod/vouchers/{v}").json()["outstanding_cents"], 2000)

            # 再冲正首班那笔缴款：也允许（可冲正前班缴款），恢复后回到 3000
            r = c.post("/api/cod/reversals", json={
                "operation_id": "OP-X-REV-1", "shift_id": sh2["shift_id"],
                "payment_no": pay1, "reason": "交班后发现首班缴款记错"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["reversal"]["original_payment_shift_id"],
                             sh1["shift_id"])
            self.assertEqual(
                c.get(f"/api/cod/vouchers/{v}").json()["outstanding_cents"], 3000)

            # 封二班：本班无净缴款（一笔缴款被同班冲正），冲正合计 2500
            live = c.get(f"/api/cod/shifts/{sh2['shift_id']}").json()["bill"]
            self.assertEqual(live["totals"]["inherited_debt_cents"], 2000)
            self.assertEqual(live["totals"]["payment_total_cents"], 1500)
            self.assertEqual(live["totals"]["reversal_total_cents"], 2500)
            self.assertEqual(live["totals"]["outgoing_debt_cents"], 3000)
            r = c.post(f"/api/cod/shifts/{sh2['shift_id']}/seal", json={
                "operation_id": "OP-X-SEAL-2",
                "expected_bill_checksum": live["bill_checksum"]})
            self.assertEqual(r.status_code, 200, r.text)
            # 首班封存单不受二班两次冲正影响
            frozen1 = c.get(f"/api/cod/shifts/{sh1['shift_id']}").json()["bill"]
            self.assertEqual(frozen1["totals"]["outgoing_debt_cents"], 2000)
            self.assertEqual(frozen1["reversals"], [])


class IdempotencyCodTests(unittest.TestCase):
    def test_cod_writes_follow_replay_convention(self):
        with fresh_client() as c:
            publish_v1(c)
            sh = open_shift(c, op="OP-SHF-IDEM")
            intake(c, "PKG-I-1", cod=700)
            cl = claim(c, "PKG-I-1", op="OP-CLM-I1")
            body_sign = {
                "operation_id": "OP-SIGN-IDEM",
                "scanned_entrance_id": "E-QW-07",
                "cash_collected_cents": 700,
                "shift_id": sh["shift_id"],
            }
            r1 = c.post(f"/api/claims/{cl['claim_no']}/sign", json=body_sign)
            self.assertEqual(r1.status_code, 200, r1.text)
            first_seq = r1.json()["seq"]
            vno = r1.json()["cod_voucher"]["voucher_no"]
            # 原样重放
            r2 = c.post(f"/api/claims/{cl['claim_no']}/sign", json=body_sign)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.headers.get("x-idempotent-replay"), "true")
            self.assertEqual(r2.json()["seq"], first_seq)
            self.assertEqual(r2.json()["cod_voucher"]["voucher_no"], vno)
            # 凭据只有一张
            self.assertEqual(len(c.get("/api/cod/vouchers").json()["vouchers"]), 1)

            # 缴款幂等
            pay_body = {
                "operation_id": "OP-PAY-IDEM", "shift_id": sh["shift_id"],
                "total_cents": 700,
                "items": [{"voucher_no": vno, "amount_cents": 700}]}
            p1 = c.post("/api/cod/payments", json=pay_body)
            self.assertEqual(p1.status_code, 200, p1.text)
            p2 = c.post("/api/cod/payments", json=pay_body)
            self.assertEqual(p2.status_code, 200)
            self.assertEqual(p2.headers.get("x-idempotent-replay"), "true")
            self.assertEqual(p2.json()["seq"], p1.json()["seq"])
            # 没有重复核销：凭据仍结清
            self.assertEqual(c.get(f"/api/cod/vouchers/{vno}").json()["outstanding_cents"], 0)

            # 同编号改内容 -> 拒绝
            tampered = dict(pay_body, total_cents=699)
            r3 = c.post("/api/cod/payments", json=tampered)
            self.assertEqual(r3.status_code, 409)
            self.assertEqual(r3.json()["detail"]["code"], "operation_id_content_mismatch")

            # 冲正幂等：同编号原样重放返回同一冲正结果，不重复恢复欠款
            rev_body = {
                "operation_id": "OP-REV-IDEM", "shift_id": sh["shift_id"],
                "payment_no": p1.json()["payment"]["payment_no"],
                "reason": "记错，全笔冲正"}
            rv1 = c.post("/api/cod/reversals", json=rev_body)
            self.assertEqual(rv1.status_code, 200, rv1.text)
            rev_seq = rv1.json()["seq"]
            rv2 = c.post("/api/cod/reversals", json=rev_body)
            self.assertEqual(rv2.status_code, 200)
            self.assertEqual(rv2.headers.get("x-idempotent-replay"), "true")
            self.assertEqual(rv2.json()["seq"], rev_seq)
            self.assertEqual(
                c.get(f"/api/cod/vouchers/{vno}").json()["outstanding_cents"], 700)

            # 封账幂等：同编号原样重放返回同一封存结果
            bill = c.get(f"/api/cod/shifts/{sh['shift_id']}").json()["bill"]
            seal_body = {
                "operation_id": "OP-SEAL-IDEM",
                "expected_bill_checksum": bill["bill_checksum"]}
            s1 = c.post(f"/api/cod/shifts/{sh['shift_id']}/seal", json=seal_body)
            self.assertEqual(s1.status_code, 200, s1.text)
            seal_seq = s1.json()["seq"]
            s2 = c.post(f"/api/cod/shifts/{sh['shift_id']}/seal", json=seal_body)
            self.assertEqual(s2.status_code, 200)
            self.assertEqual(s2.headers.get("x-idempotent-replay"), "true")
            self.assertEqual(s2.json()["seq"], seal_seq)
            self.assertEqual(s2.json()["shift"]["status"], "sealed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
