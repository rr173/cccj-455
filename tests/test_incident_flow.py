"""面单水损事故（临签换正式件号）规则回归测试。

运行（在 /workspace）：
    python3 -m unittest tests.test_incident_flow -v

覆盖：开案资格与整组扣留、完整一一对应生效条件、查询口径
（possible_package_nos 只含能出现在至少一种完整对应中的件号）、
换签的「所有完整对应一致」强判定、成批更正（含不可行整批回滚、
已换签位置不可重用）、开案取消未领预约并释放运力、扣留闸门
（旧领件 / 新建预约 / 预约固定领件）、扣留期间门牌发布与去处确认、
同件新案件再事故、operation_id 幂等、重启持久化与线程并发。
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

CASE = "AC-TEST-WATER-01"

# 与 scripts/incident_demo.py 完全同一套组合矩阵：
#   LT-2 表面有 A/B/C 三个候选，但 C 只出现在它的清单里，
#   组内每件恰用一次 => 所有完整对应都把 LT-2 配给 C（唯一强配对）。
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

# v2：E-WE 一拆二（用于 PKG-E 的待确认 / 扣留期间确认故事）。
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

# 核心案件矩阵（5 件 / 5 签）。
CORE_PACKAGES = [PKG_A, PKG_B, PKG_C, PKG_D, PKG_E]
CORE_TAGS = [
    {"tag_no": "LT-W-01", "candidate_package_nos": [PKG_A, PKG_B], "clue": "残签片段一"},
    {"tag_no": "LT-W-02", "candidate_package_nos": [PKG_A, PKG_B, PKG_C], "clue": "头条多候选残签"},
    {"tag_no": "LT-W-03", "candidate_package_nos": [PKG_A, PKG_B, PKG_D], "clue": "残签片段三"},
    {"tag_no": "LT-W-04", "candidate_package_nos": [PKG_B, PKG_D], "clue": "残签片段四"},
    {"tag_no": "LT-W-05", "candidate_package_nos": [PKG_E], "clue": "E 线索唯一"},
]


def fresh_client() -> TestClient:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="delivery-inc-test-"))
    os.environ["DELIVERY_DB"] = str(tmp / "test.db")
    db.init_db()
    return TestClient(app)


def publish(c: TestClient, version: int, op: str, entries=None, removals=None, base=None):
    return c.post(
        "/api/versions",
        json={
            "operation_id": op,
            "operator": "clerk-林",
            "base_version": version - 1 if base is None else base,
            "note": f"水损案件测试 v{version}",
            "entries": ENTRIES_V1 if entries is None else entries,
            "removals": [] if removals is None else removals,
        },
    )


def intake(c: TestClient, no: str, paper: str, op: str):
    return c.post(
        "/api/packages",
        json={"operation_id": op, "package_no": no, "paper_number": paper},
    )


def setup_world(c: TestClient, *, split_e: bool = False) -> None:
    """发布首版并入柜全部虚构件；split_e=True 时再发 v2 把 E-WE 拆二。"""
    r = publish(c, 1, "OP-PUB-V1")
    assert r.status_code == 200, r.text
    papers = {
        PKG_A: "青梧巷11号", PKG_B: "青梧巷12号", PKG_C: "青梧巷13号",
        PKG_D: "青梧巷14号", PKG_E: "青梧巷16号",
        PKG_O1: "青梧巷15号", PKG_O2: "青梧巷17号",
    }
    for i, (no, paper) in enumerate(papers.items()):
        r = intake(c, no, paper, f"OP-IN-{i}")
        assert r.status_code == 200, r.text
    if split_e:
        r = publish(c, 2, "OP-PUB-V2", entries=ENTRIES_V2, removals=REMOVALS_V2)
        assert r.status_code == 200, r.text


def open_case(
    c: TestClient,
    *,
    case_no: str = CASE,
    op: str = "OP-CASE-OPEN-1",
    packages=None,
    tags=None,
    note: str = "面单进水事故测试",
):
    return c.post(
        "/api/incidents",
        json={
            "operation_id": op,
            "incident_no": case_no,
            "operator": "counter-林",
            "note": note,
            "package_nos": CORE_PACKAGES if packages is None else packages,
            "tags": CORE_TAGS if tags is None else tags,
        },
    )


def case_detail(c: TestClient, case_no: str = CASE) -> dict:
    r = c.get(f"/api/incidents/{case_no}")
    assert r.status_code == 200, r.text
    return r.json()


def tag_view(detail: dict, tag_no: str) -> dict:
    return next(t for t in detail["tags"] if t["tag_no"] == tag_no)


def swap(c: TestClient, tag_no: str, package_no: str, op: str, case_no: str = CASE):
    return c.post(
        f"/api/incidents/{case_no}/swaps",
        json={"operation_id": op, "tag_no": tag_no, "package_no": package_no,
              "operator": "counter-林"},
    )


def claim_and_sign(c: TestClient, package_no: str, entrance_id: str, op_prefix: str):
    r = c.post(
        f"/api/packages/{package_no}/claim",
        json={"operation_id": f"{op_prefix}-CLAIM", "courier_id": "C-LING",
              "courier_name": "阿岭"},
    )
    assert r.status_code == 200, r.text
    claim_no = r.json()["claim"]["claim_no"]
    r2 = c.post(
        f"/api/claims/{claim_no}/sign",
        json={"operation_id": f"{op_prefix}-SIGN", "scanned_entrance_id": entrance_id},
    )
    assert r2.status_code == 200, r2.text
    return r2.json()


class IncidentOpenQueryTests(unittest.TestCase):
    def test_open_detains_group_and_query_possible_edges(self):
        with fresh_client() as c:
            setup_world(c)
            r = open_case(c)
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual(body["incident"]["status"], "active")
            self.assertEqual(body["incident"]["group_size"], 5)
            self.assertTrue(body["incident"]["matching"]["complete_one_to_one"])

            detail = case_detail(c)
            # 头条临签：原始候选 3 个，但结合整组只有 C 可能。
            t2 = tag_view(detail, "LT-W-02")
            self.assertEqual(t2["candidate_package_nos"], [PKG_A, PKG_B, PKG_C])
            self.assertEqual(t2["possible_package_nos"], [PKG_C])
            self.assertEqual(t2["forced_package_no"], PKG_C)
            # 其余临签的可能边与设计矩阵一致。
            self.assertEqual(tag_view(detail, "LT-W-01")["possible_package_nos"],
                             [PKG_A, PKG_B])
            self.assertEqual(tag_view(detail, "LT-W-03")["possible_package_nos"],
                             [PKG_A, PKG_B, PKG_D])
            self.assertEqual(tag_view(detail, "LT-W-04")["possible_package_nos"],
                             [PKG_B, PKG_D])
            self.assertEqual(tag_view(detail, "LT-W-05")["possible_package_nos"], [PKG_E])

            # 按件查当前扣留与对应案件。
            p = c.get(f"/api/packages/{PKG_C}").json()
            self.assertEqual(p["incident_detention"]["incident_no"], CASE)
            det = c.get(f"/api/packages/{PKG_C}/detention").json()
            self.assertTrue(det["detained"])
            self.assertEqual(det["current_detention"]["incident_no"], CASE)
            self.assertEqual(len(det["incident_memberships"]), 1)

            lst = c.get(f"/api/incidents?package_no={PKG_C}").json()["incidents"]
            self.assertEqual([x["incident_no"] for x in lst], [CASE])
            active = c.get("/api/incidents?status=active").json()["incidents"]
            self.assertEqual(len(active), 1)
            completed = c.get("/api/incidents?status=completed").json()["incidents"]
            self.assertEqual(completed, [])

    def test_open_validation_failures_roll_back(self):
        with fresh_client() as c:
            setup_world(c)

            # 件不存在 -> 404。
            r = open_case(c, case_no="AC-BAD-404", op="OP-CASE-BAD-404",
                          packages=["PKG-NOPE"], tags=[{"tag_no": "LT-X",
                                                        "candidate_package_nos": ["PKG-NOPE"]}])
            self.assertEqual(r.status_code, 404)
            self.assertEqual(r.json()["detail"]["code"], "package_not_found")

            # 件数与临签数不等 -> 422。
            r = open_case(c, case_no="AC-BAD-COUNT", op="OP-CASE-BAD-COUNT",
                          packages=[PKG_A, PKG_B],
                          tags=[{"tag_no": "LT-1", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-2", "candidate_package_nos": [PKG_B]},
                                {"tag_no": "LT-3", "candidate_package_nos": [PKG_A]}])
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "tag_package_count_mismatch")

            # 全集内件号重复 / 临签重复 -> 422。
            r = open_case(c, case_no="AC-BAD-DUP-P", op="OP-CASE-BAD-DUP-P",
                          packages=[PKG_A, PKG_A],
                          tags=[{"tag_no": "LT-1", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-2", "candidate_package_nos": [PKG_A]}])
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "duplicate_case_package")

            r = open_case(c, case_no="AC-BAD-DUP-T", op="OP-CASE-BAD-DUP-T",
                          packages=[PKG_A, PKG_B],
                          tags=[{"tag_no": "LT-DUP", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-DUP", "candidate_package_nos": [PKG_B]}])
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "duplicate_tag")

            # 候选超出案件全集 -> 422。
            r = open_case(c, case_no="AC-BAD-OUT", op="OP-CASE-BAD-OUT",
                          packages=[PKG_A, PKG_B],
                          tags=[{"tag_no": "LT-1", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-2", "candidate_package_nos": [PKG_B, PKG_O1]}])
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "candidate_not_in_case_package_set")

            # 单张临签候选重复 -> 422。
            r = open_case(c, case_no="AC-BAD-CANDDUP", op="OP-CASE-BAD-CANDDUP",
                          packages=[PKG_A, PKG_B],
                          tags=[{"tag_no": "LT-1", "candidate_package_nos": [PKG_A, PKG_A]},
                                {"tag_no": "LT-2", "candidate_package_nos": [PKG_B]}])
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "duplicate_candidate_package")

            # 候选图无完整一一对应 -> 409，整案回滚（案件查无）。
            r = open_case(c, case_no="AC-BAD-MATCH", op="OP-CASE-BAD-MATCH",
                          packages=[PKG_A, PKG_B],
                          tags=[{"tag_no": "LT-1", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-2", "candidate_package_nos": [PKG_A]}])
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "incident_no_complete_matching")
            self.assertEqual(c.get("/api/incidents/AC-BAD-MATCH").status_code, 404)

            # 事故编号重复（不同操作编号）-> 409。
            ok = open_case(c, case_no="AC-DUP-NO", op="OP-CASE-DUP-1",
                           packages=[PKG_A], tags=[{"tag_no": "LT-SOLO",
                                                    "candidate_package_nos": [PKG_A]}])
            self.assertEqual(ok.status_code, 200, ok.text)
            r = open_case(c, case_no="AC-DUP-NO", op="OP-CASE-DUP-2",
                          packages=[PKG_A], tags=[{"tag_no": "LT-SOLO2",
                                                   "candidate_package_nos": [PKG_A]}])
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "incident_exists")

            # 临签编号跨案复用 -> 409。
            r = open_case(c, case_no="AC-TAG-REUSE", op="OP-CASE-TAG-REUSE",
                          packages=[PKG_B], tags=[{"tag_no": "LT-SOLO",
                                                   "candidate_package_nos": [PKG_B]}])
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "incident_tag_reused")

    def test_open_excludes_signed_claimed_and_other_hold(self):
        with fresh_client() as c:
            setup_world(c)
            # PKG_O1 领取并签收（走完整原流程）。
            claim_and_sign(c, PKG_O1, "E-O1", "OP-O1")
            # PKG_O2 只领取不签收（在送件员手上）。
            r = c.post(f"/api/packages/{PKG_O2}/claim",
                       json={"operation_id": "OP-O2-CLAIM", "courier_id": "C-HE",
                             "courier_name": "阿禾"})
            self.assertEqual(r.status_code, 200, r.text)

            r = open_case(c, case_no="AC-WITH-SIGNED", op="OP-CASE-SIGNED",
                          packages=[PKG_A, PKG_O1],
                          tags=[{"tag_no": "LT-X1", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-X2", "candidate_package_nos": [PKG_O1]}])
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "package_signed_not_eligible")

            r = open_case(c, case_no="AC-WITH-HELD", op="OP-CASE-HELD",
                          packages=[PKG_A, PKG_O2],
                          tags=[{"tag_no": "LT-Y1", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-Y2", "candidate_package_nos": [PKG_O2]}])
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "package_not_in_cabinet")

            # 先开一个两要件案件扣留 A/B，再试图把 A 纳入新案件。
            r = open_case(c, case_no="AC-FIRST", op="OP-CASE-FIRST",
                          packages=[PKG_A, PKG_B],
                          tags=[{"tag_no": "LT-F1", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-F2", "candidate_package_nos": [PKG_B]}])
            self.assertEqual(r.status_code, 200, r.text)
            r = open_case(c, case_no="AC-SECOND", op="OP-CASE-SECOND",
                          packages=[PKG_A, PKG_C],
                          tags=[{"tag_no": "LT-S1", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-S2", "candidate_package_nos": [PKG_C]}])
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"],
                             "package_detained_by_another_incident")
            self.assertEqual(r.json()["detail"]["existing_incident_no"], "AC-FIRST")


class ReservationAndClaimGuardTests(unittest.TestCase):
    DATE = "2026-12-10"

    def _config(self, c: TestClient):
        r = c.post(
            f"/api/service-days/{self.DATE}/config",
            json={
                "operation_id": "OP-CFG-INC",
                "operator": "counter-林",
                "couriers": [
                    {"courier_id": "C-LING", "courier_name": "阿岭",
                     "start_min": 540, "end_min": 720,
                     "depart_counter_id": "CTR", "return_counter_id": "CTR"},
                ],
                "travels": [
                    {"from_node": "CTR", "to_node": "E-WA", "minutes": 15},
                    {"from_node": "E-WA", "to_node": "CTR", "minutes": 12},
                    {"from_node": "CTR", "to_node": "E-WB", "minutes": 15},
                    {"from_node": "E-WB", "to_node": "CTR", "minutes": 12},
                    {"from_node": "E-WA", "to_node": "E-WB", "minutes": 5},
                    {"from_node": "E-WB", "to_node": "E-WA", "minutes": 5},
                ],
            },
        )
        self.assertEqual(r.status_code, 200, r.text)

    def test_open_cancels_booked_reservations_releases_capacity_and_blocks(self):
        with fresh_client() as c:
            setup_world(c)
            self._config(c)
            # 开案前给 A、B 各登记一张未领取预约（均可履行）。
            r1 = c.post("/api/reservations", json={
                "operation_id": "OP-RSV-A", "package_no": PKG_A,
                "service_date": self.DATE, "window_start_min": 600, "window_end_min": 640})
            self.assertEqual(r1.status_code, 200, r1.text)
            r2 = c.post("/api/reservations", json={
                "operation_id": "OP-RSV-B", "package_no": PKG_B,
                "service_date": self.DATE, "window_start_min": 600, "window_end_min": 640})
            self.assertEqual(r2.status_code, 200, r2.text)
            rno_a = r1.json()["reservation"]["reservation_no"]
            rno_b = r2.json()["reservation"]["reservation_no"]

            r = open_case(c, packages=[PKG_A, PKG_B],
                          tags=[{"tag_no": "LT-G1", "candidate_package_nos": [PKG_A]},
                                {"tag_no": "LT-G2", "candidate_package_nos": [PKG_B]}],
                          case_no="AC-RSV", op="OP-CASE-RSV")
            self.assertEqual(r.status_code, 200, r.text)
            cancelled = r.json()["cancelled_reservations"]
            self.assertEqual({x["reservation_no"] for x in cancelled}, {rno_a, rno_b})
            for x in cancelled:
                self.assertEqual(x["cancel_kind"], "case_detention")
                self.assertEqual(x["cancel_reason_code"], "water_label_incident_hold")
                self.assertIn("AC-RSV", x["cancel_reason"])

            # 预约详情已是 cancelled/case_detention，计划中不再出现。
            ra = c.get(f"/api/reservations/{rno_a}").json()
            self.assertEqual(ra["status"], "cancelled")
            self.assertEqual(ra["cancel_kind"], "case_detention")
            self.assertTrue(any(a["op"] == "cancelled_by_incident_hold" for a in ra["audit"]))
            plan = c.get(f"/api/service-days/{self.DATE}/plan").json()["plan"]
            stop_nos = {st["reservation_no"] for route in plan["routes"] for st in route["stops"]}
            self.assertEqual(stop_nos, set())

            # 扣留期间：旧领件入口被拦、新建预约被拦、对已取消预约固定领件被拦。
            rc = c.post(f"/api/packages/{PKG_A}/claim",
                        json={"operation_id": "OP-CLAIM-A-BLOCK", "courier_id": "C-LING",
                              "courier_name": "阿岭"})
            self.assertEqual(rc.status_code, 409)
            self.assertEqual(rc.json()["detail"]["code"], "package_detained_by_incident")

            rr = c.post("/api/reservations", json={
                "operation_id": "OP-RSV-A-NEW", "package_no": PKG_A,
                "service_date": self.DATE, "window_start_min": 600, "window_end_min": 640})
            self.assertEqual(rr.status_code, 409)
            self.assertEqual(rr.json()["detail"]["code"], "package_detained_by_incident")

            rclm = c.post(f"/api/reservations/{rno_a}/claim", json={
                "operation_id": "OP-RSV-A-CLAIM-BLOCK", "courier_id": "C-LING",
                "courier_name": "阿岭", "start_min": 600})
            self.assertEqual(rclm.status_code, 409)
            self.assertEqual(rclm.json()["detail"]["code"], "reservation_cancelled")

            # 柜内其他件照常：O1 可领取并签收。
            claim_and_sign(c, PKG_O1, "E-O1", "OP-OTHER")


class DuringHoldOperationsTests(unittest.TestCase):
    def test_publish_and_confirm_continue_while_detained(self):
        with fresh_client() as c:
            setup_world(c, split_e=True)  # PKG_E 因 E-WE 一拆二处于待确认
            r = open_case(c)
            self.assertEqual(r.status_code, 200, r.text)
            pe = c.get(f"/api/packages/{PKG_E}").json()
            self.assertEqual(pe["status"], "awaiting_confirmation")

            # 扣留期间直接领取仍被扣留闸门拦截（先于去处判定）。
            rc = c.post(f"/api/packages/{PKG_E}/claim",
                        json={"operation_id": "OP-CLAIM-E-BLOCK", "courier_id": "C-LING",
                              "courier_name": "阿岭"})
            self.assertEqual(rc.status_code, 409)
            self.assertEqual(rc.json()["detail"]["code"], "package_detained_by_incident")

            # 扣留期间照常办理去处确认：在拆分候选中确认 E-WE1。
            cf = c.post(f"/api/packages/{PKG_E}/confirm", json={
                "operation_id": "OP-CONF-E", "entrance_id": "E-WE1",
                "note": "水损案件扣留期间据残存门牌与拆分记录确认主入口 E-WE1"})
            self.assertEqual(cf.status_code, 200, cf.text)
            pe = c.get(f"/api/packages/{PKG_E}").json()
            self.assertEqual(pe["status"], "claimable")
            self.assertEqual(pe["resolution"]["destinations"][0]["entrance_id"], "E-WE1")
            self.assertTrue(pe["resolution"]["auto_claimable"])

            # 确认后仍在扣留：领取依旧被拦。
            rc = c.post(f"/api/packages/{PKG_E}/claim",
                        json={"operation_id": "OP-CLAIM-E-BLOCK2", "courier_id": "C-LING",
                              "courier_name": "阿岭"})
            self.assertEqual(rc.status_code, 409)
            self.assertEqual(rc.json()["detail"]["code"], "package_detained_by_incident")

            # 扣留期间照常发布门牌 v3（纯换号 E-WA），案件与扣留不受影响。
            entries_v3 = [dict(e) for e in ENTRIES_V2]
            for e in entries_v3:
                if e["entrance_id"] == "E-WA":
                    e["house_number"] = "青梧巷11号附1号"
            pub = c.post("/api/versions", json={
                "operation_id": "OP-PUB-V3", "operator": "clerk-林", "base_version": 2,
                "note": "扣留期间例行换牌", "entries": entries_v3, "removals": []})
            self.assertEqual(pub.status_code, 200, pub.text)
            self.assertEqual(pub.json()["current_version"], 3)
            detail = case_detail(c)
            self.assertEqual(detail["status"], "active")
            self.assertTrue(all(p["hold_state"] == "detained" for p in detail["packages"]))
            # E 的确认锚点仍追踪到 E-WE1（发布重算不改变确认锚点）。
            pe = c.get(f"/api/packages/{PKG_E}").json()
            self.assertEqual(pe["anchor_entrance_id"], "E-WE1")


class CorrectionAndSwapTests(unittest.TestCase):
    def test_swap_unanimity_release_and_resume_delivery(self):
        with fresh_client() as c:
            setup_world(c)
            self.assertEqual(open_case(c).status_code, 200)

            # 错误配对 A：出现在原始候选但不属于任何完整对应 -> 拒绝并带回 possible。
            r = swap(c, "LT-W-02", PKG_A, "OP-SWAP-T2-A-BAD")
            self.assertEqual(r.status_code, 409)
            d = r.json()["detail"]
            self.assertEqual(d["code"], "swap_pair_not_in_complete_matching")
            self.assertEqual(d["possible_package_nos"], [PKG_C])

            # LT-1->A 虽出现在某些完整对应，但并非所有对应一致 -> 拒绝。
            r = swap(c, "LT-W-01", PKG_A, "OP-SWAP-T1-A-BAD")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "swap_pair_not_unanimous")
            self.assertEqual(r.json()["detail"]["possible_package_nos"], [PKG_A, PKG_B])

            # 被拒后没有任何换签落库。
            detail = case_detail(c)
            self.assertEqual(detail["swaps"], [])
            self.assertEqual(tag_view(detail, "LT-W-02")["state"], "open")

            # 唯一强配对 LT-2 -> C 成功：登记换签并解除 C 的扣留。
            r = swap(c, "LT-W-02", PKG_C, "OP-SWAP-T2-C-OK")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["case_completed"] is False)
            detail = case_detail(c)
            self.assertEqual([(s["tag_no"], s["package_no"]) for s in detail["swaps"]],
                             [("LT-W-02", PKG_C)])
            t2 = tag_view(detail, "LT-W-02")
            self.assertEqual(t2["state"], "swapped")
            self.assertEqual(t2["swapped_package_no"], PKG_C)
            pc = next(p for p in detail["packages"] if p["package_no"] == PKG_C)
            self.assertEqual(pc["hold_state"], "released")
            self.assertEqual(pc["swapped_tag_no"], "LT-W-02")

            det = c.get(f"/api/packages/{PKG_C}/detention").json()
            self.assertFalse(det["detained"])
            self.assertIsNone(det["current_detention"])
            self.assertEqual(c.get(f"/api/packages/{PKG_C}").json()["incident_detention"], None)

            # C 解扣后按现有领件/签收规则恢复派送。
            signed = claim_and_sign(c, PKG_C, "E-WC", "OP-C-RESUME")
            self.assertEqual(signed["claim"]["status"], "signed")
            self.assertEqual(c.get(f"/api/packages/{PKG_C}").json()["status"], "signed")

            # 其余件仍扣留：A 领取被拦。
            rc = c.post(f"/api/packages/{PKG_A}/claim",
                        json={"operation_id": "OP-CLAIM-A-BLOCK", "courier_id": "C-LING",
                              "courier_name": "阿岭"})
            self.assertEqual(rc.status_code, 409)
            self.assertEqual(rc.json()["detail"]["code"], "package_detained_by_incident")

            # 同一张临签重复换签（新操作编号）-> 409。
            r = swap(c, "LT-W-02", PKG_C, "OP-SWAP-T2-DUP")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "tag_already_swapped")

            # 同一 operation_id 原样重放 -> 首次结果（含 seq）+ 重放头。
            payload = {"operation_id": "OP-SWAP-T2-C-OK", "tag_no": "LT-W-02",
                       "package_no": PKG_C, "operator": "counter-林"}
            r1 = c.post(f"/api/incidents/{CASE}/swaps", json=payload)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.headers.get("X-Idempotent-Replay"), "true")
            seq_first = r1.json()["swap"]["seq"]
            r2 = c.post(f"/api/incidents/{CASE}/swaps", json={**payload, "note": "改内容"})
            self.assertEqual(r2.status_code, 409)
            self.assertEqual(r2.json()["detail"]["code"], "operation_id_content_mismatch")
            self.assertEqual(r1.json()["swap"]["seq"], seq_first)

    def test_correction_batch_atomic_and_position_locks(self):
        with fresh_client() as c:
            setup_world(c)
            self.assertEqual(open_case(c).status_code, 200)
            self.assertEqual(swap(c, "LT-W-02", PKG_C, "OP-SWAP-C").status_code, 200)

            # 不可行的成批更正：LT-1 与 LT-3 都只剩 A -> 整批拒绝且原清单不变。
            r = c.post(f"/api/incidents/{CASE}/candidate-corrections", json={
                "operation_id": "OP-CORR-BAD", "operator": "counter-林",
                "corrections": [
                    {"tag_no": "LT-W-01", "candidate_package_nos": [PKG_A],
                     "reason": "误判线索，两件都只认 A"},
                    {"tag_no": "LT-W-03", "candidate_package_nos": [PKG_A],
                     "reason": "另一张也只认 A"},
                ]})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"],
                             "candidate_correction_no_complete_matching")
            detail = case_detail(c)
            self.assertEqual(tag_view(detail, "LT-W-01")["candidate_package_nos"], [PKG_A, PKG_B])
            self.assertEqual(len(tag_view(detail, "LT-W-01")["revisions"]), 1)

            # 更正已换签临签 -> 409 锁定。
            r = c.post(f"/api/incidents/{CASE}/candidate-corrections", json={
                "operation_id": "OP-CORR-SWAPPED",
                "corrections": [{"tag_no": "LT-W-02", "candidate_package_nos": [PKG_A],
                                 "reason": "试图改写已换签临签"}]})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"],
                             "tag_already_swapped_candidates_locked")

            # 新候选引用已被换签占据的 C 位置 -> 409。
            r = c.post(f"/api/incidents/{CASE}/candidate-corrections", json={
                "operation_id": "OP-CORR-REUSE",
                "corrections": [{"tag_no": "LT-W-01",
                                 "candidate_package_nos": [PKG_C, PKG_A],
                                 "reason": "候选里混入已解扣件"}]})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "correction_reuses_swapped_position")

            # 同批重复临签 -> 422；候选超出全集 -> 422；原因过短 -> 422。
            r = c.post(f"/api/incidents/{CASE}/candidate-corrections", json={
                "operation_id": "OP-CORR-DUP",
                "corrections": [
                    {"tag_no": "LT-W-01", "candidate_package_nos": [PKG_A], "reason": "原因够长"},
                    {"tag_no": "LT-W-01", "candidate_package_nos": [PKG_B], "reason": "原因够长"},
                ]})
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "duplicate_correction_tag")

            r = c.post(f"/api/incidents/{CASE}/candidate-corrections", json={
                "operation_id": "OP-CORR-OUT",
                "corrections": [{"tag_no": "LT-W-01",
                                 "candidate_package_nos": [PKG_O1], "reason": "候选在案外"}]})
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "candidate_not_in_case_package_set")

            # 合法成批更正：LT-4 收窄到 D（成为强制对），LT-3 去掉 D。
            r = c.post(f"/api/incidents/{CASE}/candidate-corrections", json={
                "operation_id": "OP-CORR-OK-1", "operator": "counter-林",
                "corrections": [
                    {"tag_no": "LT-W-04", "candidate_package_nos": [PKG_D],
                     "reason": "残签显出『14』片段，与 PKG-INC-D 入柜纸单青梧巷14号一致"},
                    {"tag_no": "LT-W-03", "candidate_package_nos": [PKG_A, PKG_B],
                     "reason": "残单代收线索排除 D，只余 A/B 两号片段"},
                ]})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["possible_after"]["LT-W-04"], [PKG_D])
            detail = case_detail(c)
            t4 = tag_view(detail, "LT-W-04")
            self.assertEqual(t4["candidate_package_nos"], [PKG_D])
            self.assertEqual(t4["possible_package_nos"], [PKG_D])
            self.assertEqual(t4["forced_package_no"], PKG_D)
            self.assertEqual(len(t4["revisions"]), 2)  # revision 0 初始 + revision 1 更正
            self.assertEqual(t4["revisions"][1]["reason"],
                             "残签显出『14』片段，与 PKG-INC-D 入柜纸单青梧巷14号一致")

            # 更正后 LT-4 强配对可换；LT-1 在 A/B 间仍不唯一，强换 A 被拒。
            self.assertEqual(swap(c, "LT-W-04", PKG_D, "OP-SWAP-D").status_code, 200)
            r = swap(c, "LT-W-01", PKG_A, "OP-SWAP-T1-A-STILL-AMBIG")
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "swap_pair_not_unanimous")

            # 最后一批线索把 LT-1 钉到 B -> 整组唯一，依次换完剩余签，案件办结。
            r = c.post(f"/api/incidents/{CASE}/candidate-corrections", json={
                "operation_id": "OP-CORR-OK-2",
                "corrections": [{"tag_no": "LT-W-01", "candidate_package_nos": [PKG_B],
                                 "reason": "烘干后显出门牌12号片段，对应 PKG-INC-B"}]})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(swap(c, "LT-W-01", PKG_B, "OP-SWAP-B").status_code, 200)
            self.assertEqual(swap(c, "LT-W-03", PKG_A, "OP-SWAP-A").status_code, 200)
            r5 = swap(c, "LT-W-05", PKG_E, "OP-SWAP-E")
            self.assertEqual(r5.status_code, 200, r5.text)
            self.assertTrue(r5.json()["case_completed"])
            detail = case_detail(c)
            self.assertEqual(detail["status"], "completed")
            self.assertIsNotNone(detail["completed_at"])
            self.assertEqual(len(detail["swaps"]), 5)
            self.assertTrue(all(p["hold_state"] == "released" for p in detail["packages"]))

            # 全部解扣后按原规则派送：A/B/E 均可领取签收。
            claim_and_sign(c, PKG_A, "E-WA", "OP-A-FINAL")
            claim_and_sign(c, PKG_B, "E-WB", "OP-B-FINAL")
            claim_and_sign(c, PKG_E, "E-WE", "OP-E-FINAL")

    def test_new_case_for_same_released_package(self):
        with fresh_client() as c:
            setup_world(c)
            # 案件一：E 与 O2 两件（E 的临签有两个候选但被整组逼到 E）。
            r = open_case(
                c, case_no="AC-ONE", op="OP-CASE-ONE", packages=[PKG_E, PKG_O2],
                tags=[{"tag_no": "LT-R1", "candidate_package_nos": [PKG_E, PKG_O2]},
                      {"tag_no": "LT-R2", "candidate_package_nos": [PKG_O2]}])
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(swap(c, "LT-R2", PKG_O2, "OP-R2", case_no="AC-ONE").status_code, 200)
            self.assertEqual(swap(c, "LT-R1", PKG_E, "OP-R1", case_no="AC-ONE").status_code, 200)
            self.assertEqual(case_detail(c, "AC-ONE")["status"], "completed")

            # E 未领取、仍在柜 -> 可因新事故再开案。
            r = open_case(
                c, case_no="AC-TWO", op="OP-CASE-TWO", packages=[PKG_E, PKG_O2],
                tags=[{"tag_no": "LT-N1", "candidate_package_nos": [PKG_E]},
                      {"tag_no": "LT-N2", "candidate_package_nos": [PKG_O2]}])
            self.assertEqual(r.status_code, 200, r.text)
            view = c.get(f"/api/packages/{PKG_E}/detention").json()
            self.assertTrue(view["detained"])
            self.assertEqual(view["current_detention"]["incident_no"], "AC-TWO")
            self.assertEqual([m["incident_no"] for m in view["incident_memberships"]],
                             ["AC-ONE", "AC-TWO"])

            # 新案件扣留期间再开第三个案件含 E -> 被拦。
            r = open_case(
                c, case_no="AC-THREE", op="OP-CASE-THREE", packages=[PKG_E],
                tags=[{"tag_no": "LT-T1", "candidate_package_nos": [PKG_E]}])
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"],
                             "package_detained_by_another_incident")

            # 办结新案件后 E 再次解扣。
            self.assertEqual(swap(c, "LT-N1", PKG_E, "OP-N1", case_no="AC-TWO").status_code, 200)
            self.assertEqual(swap(c, "LT-N2", PKG_O2, "OP-N2", case_no="AC-TWO").status_code, 200)
            self.assertFalse(c.get(f"/api/packages/{PKG_E}/detention").json()["detained"])


    def test_swapped_awaiting_package_still_needs_confirmation_before_claim(self):
        """换签只解除身份扣留；去处仍多候选/缺口时，仍按原规则不能直接领取。"""
        with fresh_client() as c:
            setup_world(c, split_e=True)  # PKG_E 因拆分处于 awaiting_confirmation
            self.assertEqual(open_case(c).status_code, 200)
            # LT-W-05 候选只有 E，换签强判定通过、E 解扣。
            r = swap(c, "LT-W-05", PKG_E, "OP-SWAP-E-RELEASE")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse(c.get(f"/api/packages/{PKG_E}/detention").json()["detained"])

            # 但 E 的去处仍是 E-WE1/E-WE2 两个 -> 旧领件入口按原规则拒绝。
            rc = c.post(f"/api/packages/{PKG_E}/claim",
                        json={"operation_id": "OP-CLAIM-E-AWAIT", "courier_id": "C-LING",
                              "courier_name": "阿岭"})
            self.assertEqual(rc.status_code, 409)
            self.assertEqual(rc.json()["detail"]["code"], "not_claimable")

            # 柜员确认主门后即可按现有规则领取、扫码签收。
            cf = c.post(f"/api/packages/{PKG_E}/confirm", json={
                "operation_id": "OP-CONF-E-AFTER-SWAP", "entrance_id": "E-WE1",
                "note": "换签核清身份后确认拆分主入口"})
            self.assertEqual(cf.status_code, 200, cf.text)
            s = claim_and_sign(c, PKG_E, "E-WE1", "OP-E-AFTER-CONF")
            self.assertEqual(s["claim"]["status"], "signed")


class PersistenceAndConcurrencyTests(unittest.TestCase):
    def test_restart_continues_unfinished_case(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="delivery-inc-restart-"))
        os.environ["DELIVERY_DB"] = str(tmp / "restart.db")
        db.init_db()
        with TestClient(app) as c:
            setup_world(c)
            self.assertEqual(open_case(c).status_code, 200)
            self.assertEqual(swap(c, "LT-W-02", PKG_C, "OP-SWAP-C").status_code, 200)
            r = c.post(f"/api/incidents/{CASE}/candidate-corrections", json={
                "operation_id": "OP-CORR-RESTART",
                "corrections": [{"tag_no": "LT-W-04", "candidate_package_nos": [PKG_D],
                                 "reason": "重启前登记的更正"}]})
            self.assertEqual(r.status_code, 200, r.text)
            seqs_before = c.get("/api/events?limit=100").json()["events"]
            last_seq = seqs_before[-1]["seq"]

        # 模拟杀进程重启：同一 SQLite 文件、新连接 / 新 TestClient，schema 幂等。
        db.init_db()
        with TestClient(app) as c2:
            health = c2.get("/health").json()
            self.assertEqual(health["db"], str(tmp / "restart.db"))
            detail = case_detail(c2)
            self.assertEqual(detail["status"], "active")
            self.assertEqual([(s["tag_no"], s["package_no"]) for s in detail["swaps"]],
                             [("LT-W-02", PKG_C)])
            t4 = tag_view(detail, "LT-W-04")
            self.assertEqual(t4["candidate_package_nos"], [PKG_D])
            self.assertEqual(t4["forced_package_no"], PKG_D)
            self.assertEqual(len(t4["revisions"]), 2)
            # 事件序号连续：重启后新写操作的 seq 接续。
            r = swap(c2, "LT-W-04", PKG_D, "OP-SWAP-D-AFTER-RESTART")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertGreater(r.json()["seq"], last_seq)
            events = c2.get("/api/events?limit=100").json()["events"]
            op_types = [e["op_type"] for e in events]
            self.assertIn("open_incident", op_types)
            self.assertIn("swap_incident_tag", op_types)
            self.assertIn("correct_incident_candidates", op_types)

    def test_concurrent_swaps_same_tag_exactly_one_winner(self):
        with fresh_client() as c:
            setup_world(c)
            r = open_case(
                c, case_no="AC-CONC-SWAP", op="OP-CASE-CONC-SWAP",
                packages=[PKG_A, PKG_B],
                tags=[{"tag_no": "LT-C1", "candidate_package_nos": [PKG_A]},
                      {"tag_no": "LT-C2", "candidate_package_nos": [PKG_B]}])
            self.assertEqual(r.status_code, 200, r.text)
            results = []

            def do_swap(i: int):
                rr = swap(c, "LT-C1", PKG_A, f"OP-CONC-SWAP-{i}", case_no="AC-CONC-SWAP")
                results.append((rr.status_code, rr.json().get("detail", {}).get("code")))

            threads = [threading.Thread(target=do_swap, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            wins = [x for x in results if x[0] == 200]
            locked = [x for x in results if x[1] == "tag_already_swapped"]
            self.assertEqual(len(wins), 1, results)
            self.assertEqual(len(locked), 7, results)
            detail = case_detail(c, "AC-CONC-SWAP")
            self.assertEqual(len(detail["swaps"]), 1)
            pa = next(p for p in detail["packages"] if p["package_no"] == PKG_A)
            self.assertEqual(pa["hold_state"], "released")
            pb = next(p for p in detail["packages"] if p["package_no"] == PKG_B)
            self.assertEqual(pb["hold_state"], "detained")

    def test_concurrent_claim_after_release_exactly_one_winner(self):
        with fresh_client() as c:
            setup_world(c)
            open_case(
                c, case_no="AC-CONC-CLAIM", op="OP-CASE-CONC-CLAIM",
                packages=[PKG_A], tags=[{"tag_no": "LT-CA",
                                         "candidate_package_nos": [PKG_A]}])
            self.assertEqual(swap(c, "LT-CA", PKG_A, "OP-CONC-RELEASE",
                                 case_no="AC-CONC-CLAIM").status_code, 200)
            results = []

            def do_claim(i: int):
                rr = c.post(f"/api/packages/{PKG_A}/claim", json={
                    "operation_id": f"OP-CONC-CLAIM-{i}", "courier_id": "C-LING",
                    "courier_name": "阿岭"})
                results.append((rr.status_code, rr.json().get("detail", {}).get("code")))

            threads = [threading.Thread(target=do_claim, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            wins = [x for x in results if x[0] == 200]
            already = [x for x in results if x[1] == "package_already_claimed"]
            self.assertEqual(len(wins), 1, results)
            self.assertEqual(len(already), 7, results)

    def test_concurrent_open_vs_claim_invariant(self):
        """开案扣留与领件并发：两种可解释结局之一，不存在「领件成功且件仍被新案扣留」。"""
        with fresh_client() as c:
            setup_world(c)
            barrier = threading.Barrier(2)
            outcomes: list[tuple[str, str]] = []

            def do_open():
                barrier.wait()
                rr = open_case(
                    c, case_no="AC-RACE", op="OP-CASE-RACE", packages=[PKG_A],
                    tags=[{"tag_no": "LT-RACE", "candidate_package_nos": [PKG_A]}])
                outcomes.append(("open", rr.status_code,
                                 rr.json().get("detail", {}).get("code")))

            def do_claim():
                barrier.wait()
                rr = c.post(f"/api/packages/{PKG_A}/claim", json={
                    "operation_id": "OP-CLAIM-RACE", "courier_id": "C-LING",
                    "courier_name": "阿岭"})
                outcomes.append(("claim", rr.status_code,
                                 rr.json().get("detail", {}).get("code")))

            t1 = threading.Thread(target=do_open)
            t2 = threading.Thread(target=do_claim)
            t1.start(); t2.start(); t1.join(); t2.join()

            open_res = next(x for x in outcomes if x[0] == "open")
            claim_res = next(x for x in outcomes if x[0] == "claim")
            # 结局一：开案先提交 -> 开案 200，领件 409 package_detained_by_incident。
            # 结局二：领件先提交 -> 领件 200，开案 409 package_not_in_cabinet（或
            # package_has_active_claim）。二者必居其一。
            if open_res[1] == 200:
                self.assertEqual(claim_res[1], 409)
                self.assertEqual(claim_res[2], "package_detained_by_incident", outcomes)
                det = c.get(f"/api/packages/{PKG_A}/detention").json()
                self.assertTrue(det["detained"])
            else:
                self.assertEqual(claim_res[1], 200, outcomes)
                self.assertIn(open_res[2], {"package_not_in_cabinet",
                                             "package_has_active_claim"}, outcomes)
                det = c.get(f"/api/packages/{PKG_A}/detention").json()
                self.assertFalse(det["detained"])


class MatchingEngineUnitTests(unittest.TestCase):
    def test_demo_matrix_headline_tag_forced(self):
        from app.incidents import (
            has_perfect_matching, possible_partners_map, forced_package_for,
        )

        tags = ["LT-W-01", "LT-W-02", "LT-W-03", "LT-W-04", "LT-W-05"]
        pkgs = CORE_PACKAGES
        cand = {t["tag_no"]: t["candidate_package_nos"] for t in CORE_TAGS}
        self.assertTrue(has_perfect_matching(tags, pkgs, cand))
        possible = possible_partners_map(tags, pkgs, cand)
        self.assertEqual(possible["LT-W-02"], [PKG_C])
        self.assertEqual(forced_package_for(possible["LT-W-02"]), PKG_C)
        # LT-1 在两种完整对应里分属 A/B，不被强制。
        self.assertEqual(set(possible["LT-W-01"]), {PKG_A, PKG_B})
        self.assertIsNone(forced_package_for(possible["LT-W-01"]))

    def test_no_matching_when_two_tags_share_single_candidate(self):
        from app.incidents import has_perfect_matching

        self.assertFalse(has_perfect_matching(
            ["T1", "T2"], ["P1", "P2"], {"T1": ["P1"], "T2": ["P1"]}))
        # 数量不等直接 False。
        self.assertFalse(has_perfect_matching(["T1"], ["P1", "P2"], {"T1": ["P1", "P2"]}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
