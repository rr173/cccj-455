"""预约承诺与派件安排规则回归测试（FastAPI TestClient + 每用例独立临时库）。

运行（在 /workspace）：
    python3 -m unittest tests.test_reservation_flow -v
"""

from __future__ import annotations

import os
import pathlib
import tempfile
import threading
import unittest

from fastapi.testclient import TestClient

from app import db
from app.main import app

DATE = "2026-12-06"
CTR = "CTR-MAIN"
EA, EB, EC = "E-A", "E-B", "E-C"

# 与 scripts/reservation_demo.py 同一套已验证的路程口径（分钟，有向；A->CTR 略短）。
TRAVELS = [
    {"from_node": CTR, "to_node": EA, "minutes": 15},
    {"from_node": EA, "to_node": CTR, "minutes": 12},
    {"from_node": CTR, "to_node": EB, "minutes": 40},
    {"from_node": EB, "to_node": CTR, "minutes": 40},
    {"from_node": CTR, "to_node": EC, "minutes": 55},
    {"from_node": EC, "to_node": CTR, "minutes": 55},
    {"from_node": EA, "to_node": EB, "minutes": 25},
    {"from_node": EB, "to_node": EA, "minutes": 25},
    {"from_node": EB, "to_node": EC, "minutes": 15},
    {"from_node": EC, "to_node": EB, "minutes": 15},
    {"from_node": EA, "to_node": EC, "minutes": 40},
    {"from_node": EC, "to_node": EA, "minutes": 40},
]

COURIERS_2 = [
    {"courier_id": "C-LING", "courier_name": "阿岭", "start_min": 540, "end_min": 720,
     "depart_counter_id": CTR, "return_counter_id": CTR},
    {"courier_id": "C-HE", "courier_name": "阿禾", "start_min": 540, "end_min": 720,
     "depart_counter_id": CTR, "return_counter_id": CTR},
]


def fresh_client() -> TestClient:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="delivery-rsv-test-"))
    os.environ["DELIVERY_DB"] = str(tmp / "test.db")
    db.init_db()
    return TestClient(app)


def publish_v1(c: TestClient, op: str = "OP-PUB-V1"):
    return c.post(
        "/api/versions",
        json={
            "operation_id": op,
            "operator": "clerk-林",
            "base_version": 0,
            "note": "预约测试首版",
            "entries": [
                {"entrance_id": EA, "house_number": "青梧巷A号"},
                {"entrance_id": EB, "house_number": "青梧巷B号"},
                {"entrance_id": EC, "house_number": "青梧巷C号"},
            ],
        },
    )


def save_config(c: TestClient, date: str = DATE, op: str = "OP-CFG-1",
                couriers=None, travels=None):
    return c.post(
        f"/api/service-days/{date}/config",
        json={
            "operation_id": op,
            "operator": "counter-林",
            "couriers": COURIERS_2 if couriers is None else couriers,
            "travels": TRAVELS if travels is None else travels,
        },
    )


def intake(c: TestClient, no: str, paper: str, op: str):
    return c.post(
        "/api/packages",
        json={"operation_id": op, "package_no": no, "paper_number": paper},
    )


def reserve(c: TestClient, pkg: str, ws: int, we: int, op: str, date: str = DATE):
    return c.post(
        "/api/reservations",
        json={
            "operation_id": op,
            "operator": "counter-林",
            "package_no": pkg,
            "service_date": date,
            "window_start_min": ws,
            "window_end_min": we,
        },
    )


def find_stop(plan: dict, reservation_no: str):
    """``plan`` 为求解结果 dict（含 routes 列表），即响应里的 ``plan`` 字段。"""
    for route in plan["routes"]:
        for st in route["stops"]:
            if st["reservation_no"] == reservation_no:
                return route["courier_id"], st["visit_start_min"], st
    return None


def claim_from_plan(c: TestClient, rno: str, op: str, date: str = DATE):
    """按当前可行计划中该预约的送件员/起始分钟领取。"""
    wrapper = c.get(f"/api/service-days/{date}/plan").json()
    hit = find_stop(wrapper["plan"], rno)
    assert hit is not None, f"plan 中找不到 {rno}: {wrapper}"
    cid, start, _ = hit
    name = "阿岭" if cid == "C-LING" else "阿禾"
    return c.post(
        f"/api/reservations/{rno}/claim",
        json={"operation_id": op, "courier_id": cid, "courier_name": name,
              "start_min": start},
    )


class ReservationConfigTests(unittest.TestCase):
    def test_config_register_list_and_freeze(self):
        with fresh_client() as c:
            self.assertEqual(publish_v1(c).status_code, 200)
            r = save_config(c)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse(r.json()["config"]["config_frozen"])

            g = c.get(f"/api/service-days/{DATE}")
            self.assertEqual(g.status_code, 200)
            body = g.json()
            self.assertEqual(len(body["couriers"]), 2)
            self.assertEqual(len(body["travels"]), 12)
            self.assertFalse(body["config_frozen"])

            days = c.get("/api/service-days").json()["service_days"]
            self.assertIn(DATE, [d["service_date"] for d in days])

            pk = intake(c, "PKG-CFG-1", "青梧巷A号", "OP-IN-CFG-1").json()
            self.assertEqual(pk["package"]["status"], "claimable")
            r = reserve(c, "PKG-CFG-1", 600, 640, "OP-RSV-CFG-1")
            self.assertEqual(r.status_code, 200, r.text)
            rno = r.json()["reservation"]["reservation_no"]
            self.assertTrue(r.json()["config_frozen"])

            # 首张预约受理后配置固定：再调整被拒，旧配置原样。
            r = save_config(c, op="OP-CFG-2", couriers=COURIERS_2[:1])
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "service_config_frozen")
            g = c.get(f"/api/service-days/{DATE}").json()
            self.assertEqual(len(g["couriers"]), 2)

            # 非法出勤窗口 / 重复送件员 / 重复路程腿 -> 422（用其它合法服务日）。
            r = c.post("/api/service-days/2026-12-07/config", json={
                "operation_id": "OP-CFG-BAD1",
                "couriers": [dict(COURIERS_2[0], start_min=720, end_min=540)],
                "travels": [],
            })
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "bad_attendance_window")
            r = c.post("/api/service-days/2026-12-08/config", json={
                "operation_id": "OP-CFG-BAD2",
                "couriers": [COURIERS_2[0], dict(COURIERS_2[0], courier_name="重复")],
                "travels": [],
            })
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "duplicate_courier_schedule")
            r = c.post("/api/service-days/2026-12-09/config", json={
                "operation_id": "OP-CFG-BAD3",
                "couriers": COURIERS_2,
                "travels": [TRAVELS[0], TRAVELS[0]],
            })
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "duplicate_travel_leg")

    def test_bad_date_and_short_window(self):
        with fresh_client() as c:
            publish_v1(c)
            save_config(c)
            intake(c, "PKG-W", "青梧巷A号", "OP-IN-W")
            r = reserve(c, "PKG-W", 600, 605, "OP-RSV-SHORT")
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "window_too_short")
            r = c.post("/api/reservations", json={
                "operation_id": "OP-RSV-BADDATE", "package_no": "PKG-W",
                "service_date": "2026-13-99", "window_start_min": 600, "window_end_min": 700,
            })
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "bad_service_date")


class ReservationEligibilityTests(unittest.TestCase):
    def _ready_world(self, c):
        publish_v1(c)
        save_config(c)

    def test_requires_unique_entrance_and_in_cabinet(self):
        with fresh_client() as c:
            # v1：E-DEAD 挂青梧巷死路号，随后 v2 撤除无接替 -> 在柜件变待确认。
            c.post("/api/versions", json={
                "operation_id": "OP-PUB-V1-DEAD", "operator": "x", "base_version": 0,
                "entries": [
                    {"entrance_id": EA, "house_number": "青梧巷A号"},
                    {"entrance_id": "E-DEAD", "house_number": "青梧巷死路号"},
                ],
            })
            save_config(c, op="OP-CFG-D")
            r = intake(c, "PKG-DEAD", "青梧巷死路号", "OP-IN-DEAD")
            self.assertEqual(r.json()["package"]["status"], "claimable")
            r = c.post("/api/versions", json={
                "operation_id": "OP-PUB-V2-DEAD", "operator": "x", "base_version": 1,
                "entries": [{"entrance_id": EA, "house_number": "青梧巷A号"}],
                "removals": [{"entrance_id": "E-DEAD", "successor_ids": []}],
            })
            self.assertEqual(r.status_code, 200, r.text)
            pkg = c.get("/api/packages/PKG-DEAD").json()
            self.assertEqual(pkg["status"], "awaiting_confirmation")
            r = reserve(c, "PKG-DEAD", 600, 700, "OP-RSV-DEAD")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"],
                             "reservation_package_awaiting_confirmation")

    def test_signed_and_duplicate_rejected(self):
        with fresh_client() as c:
            self._ready_world(c)
            intake(c, "PKG-S", "青梧巷A号", "OP-IN-S")
            clm = c.post("/api/packages/PKG-S/claim", json={
                "operation_id": "OP-CLM-S", "courier_id": "C-LING", "courier_name": "阿岭",
            }).json()["claim"]["claim_no"]
            sr = c.post(f"/api/claims/{clm}/sign", json={
                "operation_id": "OP-SIGN-S", "scanned_entrance_id": EA,
            })
            self.assertEqual(sr.status_code, 200, sr.text)
            r = reserve(c, "PKG-S", 600, 700, "OP-RSV-S")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "package_signed")

            intake(c, "PKG-DUP", "青梧巷B号", "OP-IN-DUP")
            r1 = reserve(c, "PKG-DUP", 600, 640, "OP-RSV-DUP-1")
            self.assertEqual(r1.status_code, 200, r1.text)
            r2 = reserve(c, "PKG-DUP", 600, 640, "OP-RSV-DUP-2")
            self.assertEqual(r2.status_code, 409)
            self.assertEqual(r2.json()["detail"]["code"], "reservation_already_exists")

    def test_missing_travel_rejected(self):
        with fresh_client() as c:
            publish_v1(c)
            # 有出勤员但完全没有路程登记。
            save_config(c, op="OP-CFG-NOTRAVEL", travels=[])
            intake(c, "PKG-NT", "青梧巷A号", "OP-IN-NT")
            r = reserve(c, "PKG-NT", 600, 700, "OP-RSV-NT")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "reservation_route_not_registered")
            self.assertTrue(r.json()["detail"]["missing_travel_pairs"])

    def test_no_courier_config_rejected(self):
        with fresh_client() as c:
            publish_v1(c)
            intake(c, "PKG-NC", "青梧巷A号", "OP-IN-NC")
            r = reserve(c, "PKG-NC", 600, 700, "OP-RSV-NC")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "service_schedule_missing")


class SchedulingStoryTests(unittest.TestCase):
    def _world(self, c):
        publish_v1(c)
        save_config(c)

    def test_story_a_committed_reservation_changes_courier(self):
        """R1 单独时首选阿岭 10:00；加入窄窗口 R2 后，R1 被改派阿禾。"""
        with fresh_client() as c:
            self._world(c)
            intake(c, "PKG-R1", "青梧巷A号", "OP-IN-R1")
            intake(c, "PKG-R2", "青梧巷B号", "OP-IN-R2")

            r1 = reserve(c, "PKG-R1", 600, 640, "OP-RSV-R1")
            self.assertEqual(r1.status_code, 200, r1.text)
            r1no = r1.json()["reservation"]["reservation_no"]
            cid, start, _ = find_stop(r1.json()["plan"], r1no)
            self.assertEqual((cid, start), ("C-LING", 600))

            r2 = reserve(c, "PKG-R2", 600, 620, "OP-RSV-R2")
            self.assertEqual(r2.status_code, 200, r2.text)
            r2no = r2.json()["reservation"]["reservation_no"]

            plan = c.get(f"/api/service-days/{DATE}/plan").json()["plan"]
            self.assertTrue(plan["feasible"])
            self.assertEqual(find_stop(plan, r1no)[:2], ("C-HE", 600))
            self.assertEqual(find_stop(plan, r2no)[:2], ("C-LING", 600))
            # 计划里每个 stop 都带十分钟起止且窗口包含。
            for route in plan["routes"]:
                for st in route["stops"]:
                    self.assertEqual(st["visit_end_min"], st["visit_start_min"] + 10)
                    self.assertGreaterEqual(st["visit_start_min"], st["window_start_min"])
                    self.assertLessEqual(st["visit_end_min"], st["window_end_min"])
                self.assertIsNotNone(route["return_arrival_min"])
                self.assertLessEqual(route["return_arrival_min"], route["shift_end_min"])

    def test_story_b_bad_claim_rejected_then_plan_claim_accepted(self):
        """单件看似可行、实则挤掉其他已承诺预约的固定领件被拒；合规钉选成功。"""
        with fresh_client() as c:
            self._world(c)
            for pkg, paper, ws, we, op in [
                ("PKG-Q1", "青梧巷A号", 600, 640, "OP-IN-Q1"),
                ("PKG-Q2", "青梧巷B号", 600, 640, "OP-IN-Q2"),
                ("PKG-Q3", "青梧巷C号", 600, 640, "OP-IN-Q3"),
            ]:
                self.assertEqual(intake(c, pkg, paper, op).status_code, 200)
            qnos = {}
            for pkg, ws, we, op in [
                ("PKG-Q1", 600, 640, "OP-RSV-Q1"),
                ("PKG-Q2", 600, 640, "OP-RSV-Q2"),
                ("PKG-Q3", 600, 640, "OP-RSV-Q3"),
            ]:
                r = reserve(c, pkg, ws, we, op)
                self.assertEqual(r.status_code, 200, r.text)
                qnos[pkg] = r.json()["reservation"]["reservation_no"]
            q3 = qnos["PKG-Q3"]

            # 坏钉选：Q3(C 入口) 固定给阿岭 10:20。单件满足窗口/班次/首程，
            # 但会把 Q1(A)、Q2(B) 挤到同一人且顺序时间不成立。
            bad = c.post(f"/api/reservations/{q3}/claim", json={
                "operation_id": "OP-RCLM-BAD", "courier_id": "C-LING",
                "courier_name": "阿岭", "start_min": 620,
            })
            self.assertEqual(bad.status_code, 409)
            detail = bad.json()["detail"]
            self.assertEqual(detail["code"], "scheduled_claim_displaces_commitments")
            self.assertIn("current_plan", detail)
            # 拒绝未产生任何固定/领件事实。
            g = c.get(f"/api/reservations/{q3}").json()
            self.assertEqual(g["status"], "booked")
            pkg = c.get("/api/packages/PKG-Q3").json()
            self.assertEqual(pkg["status"], "claimable")
            self.assertEqual([cl for cl in pkg["claims"] if cl["status"] == "active"], [])

            # 合规钉选：计划中 Q3 在阿禾 10:25（接在 Q2 之后）。
            good = c.post(f"/api/reservations/{q3}/claim", json={
                "operation_id": "OP-RCLM-GOOD", "courier_id": "C-HE",
                "courier_name": "阿禾", "start_min": 625,
            })
            self.assertEqual(good.status_code, 200, good.text)
            body = good.json()
            self.assertEqual(body["reservation"]["status"], "fixed")
            self.assertEqual(body["reservation"]["fixed_courier_id"], "C-HE")
            self.assertEqual(body["reservation"]["fixed_start_min"], 625)
            self.assertEqual(body["claim"]["entrance_id"], EC)
            self.assertTrue(body["plan"]["feasible"])
            self.assertEqual(find_stop(body["plan"], q3)[:2], ("C-HE", 625))

    def test_old_claim_entry_blocked_for_reserved_package(self):
        with fresh_client() as c:
            self._world(c)
            intake(c, "PKG-OLD", "青梧巷A号", "OP-IN-OLD")
            r = reserve(c, "PKG-OLD", 600, 640, "OP-RSV-OLD")
            rno = r.json()["reservation"]["reservation_no"]
            old = c.post("/api/packages/PKG-OLD/claim", json={
                "operation_id": "OP-CLM-OLD-BLOCK", "courier_id": "C-LING",
                "courier_name": "阿岭",
            })
            self.assertEqual(old.status_code, 409)
            self.assertEqual(old.json()["detail"]["code"],
                             "package_has_reservation_use_scheduled_claim")
            self.assertEqual(old.json()["detail"]["reservation_no"], rno)

    def test_fixed_start_window_and_shift_validation(self):
        with fresh_client() as c:
            self._world(c)
            intake(c, "PKG-T", "青梧巷A号", "OP-IN-T")
            rno = reserve(c, "PKG-T", 600, 620, "OP-RSV-T").json()["reservation"]["reservation_no"]
            # 10 分钟装不进窗口（615 开始 -> 625 结束 > 620）。
            r = c.post(f"/api/reservations/{rno}/claim", json={
                "operation_id": "OP-RCLM-W1", "courier_id": "C-LING",
                "courier_name": "阿岭", "start_min": 615,
            })
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "fixed_start_outside_window")
            # 未登记出勤的送件员。
            r = c.post(f"/api/reservations/{rno}/claim", json={
                "operation_id": "OP-RCLM-W2", "courier_id": "C-GHOST",
                "courier_name": "幽灵", "start_min": 600,
            })
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "courier_not_on_duty")


class LifecycleTests(unittest.TestCase):
    def _three_packages(self, c):
        publish_v1(c)
        save_config(c)
        for pkg, paper, op in [
            ("PKG-L1", "青梧巷A号", "OP-IN-L1"),
            ("PKG-L2", "青梧巷B号", "OP-IN-L2"),
            ("PKG-L3", "青梧巷C号", "OP-IN-L3"),
        ]:
            self.assertEqual(intake(c, pkg, paper, op).status_code, 200)
        nos = {}
        for pkg, op in [("PKG-L1", "OP-RSV-L1"), ("PKG-L2", "OP-RSV-L2"), ("PKG-L3", "OP-RSV-L3")]:
            r = reserve(c, pkg, 600, 640, op)
            self.assertEqual(r.status_code, 200, r.text)
            nos[pkg] = r.json()["reservation"]["reservation_no"]
        return nos

    def test_clerk_cancel_then_rebook_and_fixed_cancel_guidance(self):
        with fresh_client() as c:
            nos = self._three_packages(c)
            r1 = nos["PKG-L1"]
            r = c.post(f"/api/reservations/{r1}/cancel",
                       json={"operation_id": "OP-RSV-CAN-1", "reason": "居民改期"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["reservation"]["status"], "cancelled")
            self.assertEqual(r.json()["reservation"]["cancel_kind"], "clerk")
            plan = c.get(f"/api/service-days/{DATE}/plan").json()["plan"]
            self.assertIsNone(find_stop(plan, r1))
            # 重复取消 -> 409。
            r = c.post(f"/api/reservations/{r1}/cancel",
                       json={"operation_id": "OP-RSV-CAN-2"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "reservation_already_cancelled")
            # 取消后同件可重新预约。
            r = reserve(c, "PKG-L1", 620, 660, "OP-RSV-L1-AGAIN")
            self.assertEqual(r.status_code, 200, r.text)
            r1b = r.json()["reservation"]["reservation_no"]
            # 领取后柜员取消被引导到退回接口。
            cr = claim_from_plan(c, r1b, "OP-RCLM-L1")
            self.assertEqual(cr.status_code, 200, cr.text)
            r = c.post(f"/api/reservations/{r1b}/cancel",
                       json={"operation_id": "OP-RSV-CAN-3"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "reservation_already_fixed")
            self.assertIn("/return", r.json()["detail"]["message"])

    def test_sign_keeps_occupancy_and_return_releases(self):
        with fresh_client() as c:
            nos = self._three_packages(c)
            r3 = nos["PKG-L3"]
            cr = claim_from_plan(c, r3, "OP-RCLM-L3")
            self.assertEqual(cr.status_code, 200, cr.text)
            claim_no = cr.json()["claim"]["claim_no"]
            # 沿用原扫码签收规则（零代收）。
            sr = c.post(f"/api/claims/{claim_no}/sign", json={
                "operation_id": "OP-SIGN-L3", "scanned_entrance_id": EC,
            })
            self.assertEqual(sr.status_code, 200, sr.text)
            self.assertEqual(sr.json()["reservation"]["status"], "signed")
            plan = c.get(f"/api/service-days/{DATE}/plan").json()["plan"]
            hit = find_stop(plan, r3)
            self.assertIsNotNone(hit)
            self.assertTrue(hit[2]["fixed"])

            # 对另一张预约领取后退回 -> 固定安排解除、预约取消、占用释放、件回柜可重约。
            r2 = nos["PKG-L2"]
            cr2 = claim_from_plan(c, r2, "OP-RCLM-L2")
            self.assertEqual(cr2.status_code, 200, cr2.text)
            claim2 = cr2.json()["claim"]["claim_no"]
            rr = c.post(f"/api/claims/{claim2}/return", json={
                "operation_id": "OP-RET-L2", "reason": "居民不在家，实物退回",
            })
            self.assertEqual(rr.status_code, 200, rr.text)
            self.assertEqual(rr.json()["reservation"]["status"], "cancelled")
            self.assertEqual(rr.json()["reservation"]["cancel_kind"], "returned")
            plan = c.get(f"/api/service-days/{DATE}/plan").json()["plan"]
            self.assertIsNone(find_stop(plan, r2))
            pkg = c.get("/api/packages/PKG-L2").json()
            self.assertEqual(pkg["status"], "claimable")
            # 退回后预约已取消：旧领件入口重新可用，也可重新预约。
            old = c.post("/api/packages/PKG-L2/claim", json={
                "operation_id": "OP-CLM-L2-OLD", "courier_id": "C-LING", "courier_name": "阿岭",
            })
            self.assertEqual(old.status_code, 200, old.text)

    def test_doorplate_publish_cancels_booked_keeps_fixed_and_signed(self):
        with fresh_client() as c:
            publish_v1(c)
            save_config(c)
            for pkg, paper, op in [
                ("PKG-DA", "青梧巷A号", "OP-IN-DA"),
                ("PKG-DB", "青梧巷B号", "OP-IN-DB"),
                ("PKG-DC", "青梧巷C号", "OP-IN-DC"),
            ]:
                self.assertEqual(intake(c, pkg, paper, op).status_code, 200)
            na = reserve(c, "PKG-DA", 600, 640, "OP-RSV-DA").json()["reservation"]["reservation_no"]
            nb = reserve(c, "PKG-DB", 600, 640, "OP-RSV-DB").json()["reservation"]["reservation_no"]
            nc = reserve(c, "PKG-DC", 600, 640, "OP-RSV-DC").json()["reservation"]["reservation_no"]

            # C 件先领取并签收（v1 下 E-C 唯一）。
            cc = claim_from_plan(c, nc, "OP-RCLM-DC")
            self.assertEqual(cc.status_code, 200, cc.text)
            cclaim = cc.json()["claim"]["claim_no"]
            self.assertEqual(c.post(f"/api/claims/{cclaim}/sign", json={
                "operation_id": "OP-SIGN-DC", "scanned_entrance_id": EC}).status_code, 200)

            # B 件领取但不签收（在手中）。
            cb = claim_from_plan(c, nb, "OP-RCLM-DB")
            self.assertEqual(cb.status_code, 200, cb.text)
            bclaim = cb.json()["claim"]["claim_no"]
            b_fixed_start = cb.json()["reservation"]["fixed_start_min"]
            b_courier = cb.json()["reservation"]["fixed_courier_id"]

            # v2：A、B 各一拆二；C 也一拆二（已签收占用仍应保留）。
            pr = c.post("/api/versions", json={
                "operation_id": "OP-PUB-V2-SPLIT", "operator": "clerk-林", "base_version": 1,
                "note": "ABC 三入口都分拆",
                "entries": [
                    {"entrance_id": "E-A1", "house_number": "青梧巷A号"},
                    {"entrance_id": "E-A2", "house_number": "青梧巷A附1号"},
                    {"entrance_id": "E-B1", "house_number": "青梧巷B号"},
                    {"entrance_id": "E-B2", "house_number": "青梧巷B附1号"},
                    {"entrance_id": "E-C1", "house_number": "青梧巷C号"},
                    {"entrance_id": "E-C2", "house_number": "青梧巷C附1号"},
                ],
                "removals": [
                    {"entrance_id": EA, "successor_ids": ["E-A1", "E-A2"]},
                    {"entrance_id": EB, "successor_ids": ["E-B1", "E-B2"]},
                    {"entrance_id": EC, "successor_ids": ["E-C1", "E-C2"]},
                ],
            })
            self.assertEqual(pr.status_code, 200, pr.text)
            actions = {x["reservation_no"]: x for x in pr.json()["reservation_invalidations"]}
            self.assertIn(na, actions)
            self.assertEqual(actions[na]["action"], "cancelled_commitment_released")
            self.assertIn(nb, actions)
            self.assertEqual(actions[nb]["action"], "fixed_arrangement_retained_until_return")
            self.assertNotIn(nc, actions)  # 已签收不再评估/取消

            ra = c.get(f"/api/reservations/{na}").json()
            self.assertEqual(ra["status"], "cancelled")
            self.assertEqual(ra["cancel_kind"], "address_changed")
            self.assertIn("E-A", ra["cancel_reason"])

            rb = c.get(f"/api/reservations/{nb}").json()
            self.assertEqual(rb["status"], "fixed")  # 手中实物的固定安排保留
            self.assertEqual(rb["address_status"], "lost")
            self.assertEqual(rb["fixed_start_min"], b_fixed_start)
            plan = c.get(f"/api/service-days/{DATE}/plan").json()["plan"]
            hit_b = find_stop(plan, nb)
            self.assertEqual(hit_b[:2], (b_courier, b_fixed_start))
            hit_c = find_stop(plan, nc)  # 已签收的十分钟占用仍在
            self.assertIsNotNone(hit_c)
            self.assertTrue(hit_c[2]["fixed"])

            # 旧单在分拆后不能按旧入口/新入口签收，只能退回 -> 预约随之取消。
            sr = c.post(f"/api/claims/{bclaim}/sign", json={
                "operation_id": "OP-SIGN-DB-OLD", "scanned_entrance_id": EB})
            self.assertEqual(sr.status_code, 409)
            self.assertEqual(sr.json()["detail"]["code"], "sign_destination_changed")
            rr = c.post(f"/api/claims/{bclaim}/return", json={
                "operation_id": "OP-RET-DB", "reason": "门牌分拆，实物退回"})
            self.assertEqual(rr.status_code, 200, rr.text)
            self.assertEqual(rr.json()["reservation"]["status"], "cancelled")
            self.assertEqual(rr.json()["reservation"]["cancel_kind"], "returned")

    def test_pure_renumber_keeps_reservation_valid(self):
        """入口 id 不变只换门牌文字：预约继续有效（与签收换号规则一致）。"""
        with fresh_client() as c:
            publish_v1(c)
            save_config(c, op="OP-CFG-RN")
            intake(c, "PKG-RN", "青梧巷A号", "OP-IN-RN")
            rno = reserve(c, "PKG-RN", 600, 640, "OP-RSV-RN").json()["reservation"]["reservation_no"]
            pr = c.post("/api/versions", json={
                "operation_id": "OP-PUB-V2-RENUM", "operator": "x", "base_version": 1,
                "entries": [
                    {"entrance_id": EA, "house_number": "青梧巷A门新号"},
                    {"entrance_id": EB, "house_number": "青梧巷B号"},
                    {"entrance_id": EC, "house_number": "青梧巷C号"},
                ],
            })
            self.assertEqual(pr.status_code, 200, pr.text)
            self.assertEqual(pr.json()["reservation_invalidations"], [])
            r = c.get(f"/api/reservations/{rno}").json()
            self.assertEqual(r["status"], "booked")
            self.assertEqual(r["address_status"], "ok")


class IdempotencyAndConcurrencyTests(unittest.TestCase):
    def test_reservation_idempotent_replay_and_content_mismatch(self):
        with fresh_client() as c:
            publish_v1(c)
            save_config(c)
            intake(c, "PKG-ID", "青梧巷A号", "OP-IN-ID")
            body = {
                "operation_id": "OP-RSV-ID", "package_no": "PKG-ID", "service_date": DATE,
                "window_start_min": 600, "window_end_min": 640,
            }
            r1 = c.post("/api/reservations", json=body)
            self.assertEqual(r1.status_code, 200, r1.text)
            rno = r1.json()["reservation"]["reservation_no"]
            seq = r1.json()["seq"]
            r2 = c.post("/api/reservations", json=body)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.headers.get("x-idempotent-replay"), "true")
            self.assertEqual(r2.json()["reservation"]["reservation_no"], rno)
            self.assertEqual(r2.json()["seq"], seq)
            r3 = c.post("/api/reservations", json={**body, "window_end_min": 650})
            self.assertEqual(r3.status_code, 409)
            self.assertEqual(r3.json()["detail"]["code"], "operation_id_content_mismatch")

    def test_concurrent_same_package_reservation_single_winner(self):
        with fresh_client() as c:
            publish_v1(c)
            save_config(c)
            intake(c, "PKG-CONC", "青梧巷A号", "OP-IN-CONC")
            results = []

            def make(i):
                r = c.post("/api/reservations", json={
                    "operation_id": f"OP-RSV-CONC-{i}",
                    "package_no": "PKG-CONC", "service_date": DATE,
                    "window_start_min": 600, "window_end_min": 640,
                })
                results.append((r.status_code, r.json().get("detail", {}).get("code")))

            threads = [threading.Thread(target=make, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            wins = [x for x in results if x[0] == 200]
            dup = [x for x in results if x[1] == "reservation_already_exists"]
            self.assertEqual(len(wins), 1, results)
            self.assertEqual(len(dup), 7, results)

    def test_concurrent_claim_same_reservation_single_fixed(self):
        with fresh_client() as c:
            publish_v1(c)
            save_config(c)
            intake(c, "PKG-CC", "青梧巷A号", "OP-IN-CC")
            rno = reserve(c, "PKG-CC", 600, 640, "OP-RSV-CC").json()["reservation"]["reservation_no"]
            results = []

            def claim(i):
                r = c.post(f"/api/reservations/{rno}/claim", json={
                    "operation_id": f"OP-RCLM-CONC-{i}",
                    "courier_id": "C-LING", "courier_name": "阿岭", "start_min": 600,
                })
                results.append((r.status_code, r.json().get("detail", {}).get("code")))

            threads = [threading.Thread(target=claim, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            wins = [x for x in results if x[0] == 200]
            already = [x for x in results if x[1] == "reservation_already_fixed"]
            self.assertEqual(len(wins), 1, results)
            self.assertEqual(len(already), 7, results)

    def test_concurrent_capacity_bound_reservations_only_one_commits(self):
        """同一运力只能容纳一件时，两个并发新承诺经 IMMEDIATE 串行复核后恰好一个成立。"""
        with fresh_client() as c:
            publish_v1(c, op="OP-PUB-CAP")
            d = "2026-12-10"
            cap_travels = [
                {"from_node": CTR, "to_node": EA, "minutes": 10},
                {"from_node": EA, "to_node": CTR, "minutes": 10},
                {"from_node": CTR, "to_node": EB, "minutes": 10},
                {"from_node": EB, "to_node": CTR, "minutes": 10},
                {"from_node": EA, "to_node": EB, "minutes": 100},
                {"from_node": EB, "to_node": EA, "minutes": 100},
            ]
            r = save_config(c, date=d, op="OP-CFG-CAP",
                            couriers=[COURIERS_2[0]], travels=cap_travels)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(intake(c, "PKG-CA", "青梧巷A号", "OP-IN-CA").status_code, 200)
            self.assertEqual(intake(c, "PKG-CB", "青梧巷B号", "OP-IN-CB").status_code, 200)
            results = []

            def make(pkg, op):
                r = c.post("/api/reservations", json={
                    "operation_id": op, "package_no": pkg, "service_date": d,
                    "window_start_min": 600, "window_end_min": 615,
                })
                results.append((pkg, r.status_code, r.json().get("detail", {}).get("code")))

            t1 = threading.Thread(target=make, args=("PKG-CA", "OP-RSV-CAP-A"))
            t2 = threading.Thread(target=make, args=("PKG-CB", "OP-RSV-CAP-B"))
            t1.start(); t2.start(); t1.join(); t2.join()
            wins = [x for x in results if x[1] == 200]
            rejected = [x for x in results if x[2] == "reservation_capacity_unavailable"]
            self.assertEqual(len(wins), 1, results)
            self.assertEqual(len(rejected), 1, results)
            rs = c.get(f"/api/reservations?service_date={d}").json()["reservations"]
            booked = [x for x in rs if x["status"] == "booked"]
            self.assertEqual(len(booked), 1)


class SolverUnitTests(unittest.TestCase):
    def test_directed_travel_and_waiting(self):
        from app import scheduling as S

        courier = S.CourierConfig("C1", "阿岭", 480, 720, "CTR", "CTR")
        # 去程 30、回程 5；入口窗口晚于到达 -> 在入口等待到窗口起点。
        travel = {("CTR", "E1"): 30, ("E1", "CTR"): 5}
        task = S.Task("R1", "P1", "E1", 600, 620)
        result = S.solve_day([courier], travel, [task])
        self.assertTrue(result.feasible, result.reason)
        stop = result.routes["C1"].stops[0]
        self.assertEqual(stop.arrival_min, 510)       # 480 + 30
        self.assertEqual(stop.visit_start_min, 600)  # 窗口起点，等待 90 分
        self.assertEqual(stop.wait_min, 90)
        self.assertEqual(result.routes["C1"].return_arrival_min, 615)  # 610 + 5

    def test_missing_leg_makes_infeasible(self):
        from app import scheduling as S

        courier = S.CourierConfig("C1", "阿岭", 480, 720, "CTR", "CTR")
        task = S.Task("R1", "P1", "E1", 600, 700)
        result = S.solve_day([courier], {}, [task])
        self.assertFalse(result.feasible)
        self.assertIn(("CTR", "E1"), result.missing_pairs)

    def test_fixed_task_is_preserved_around_flex(self):
        from app import scheduling as S

        courier = S.CourierConfig("C1", "阿岭", 540, 720, "CTR", "CTR")
        travel = {("CTR", "EA"): 15, ("EA", "CTR"): 12,
                  ("CTR", "EB"): 40, ("EB", "CTR"): 40,
                  ("EA", "EB"): 25, ("EB", "EA"): 25}
        # B 固定在 10:40（窗口放宽到 11:40）：A 可在 10:00 先办，10:10 出发，
        # 10:35 到 B，等待到固定时刻 10:40；固定时刻不得被求解器改写。
        fixed = S.Task("RF", "PF", "EB", 600, 700, S.TASK_FIXED, "C1", 640)
        flex = S.Task("RX", "PX", "EA", 600, 640)
        result = S.solve_day([courier], travel, [fixed, flex])
        self.assertTrue(result.feasible, result.reason)
        stops = result.routes["C1"].stops
        fixed_stop = next(s for s in stops if s.reservation_no == "RF")
        self.assertEqual(fixed_stop.visit_start_min, 640)  # 硬固定时刻不被改写
        self.assertTrue(fixed_stop.kind == S.TASK_FIXED)
        self.assertEqual([s.reservation_no for s in stops], ["RX", "RF"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
