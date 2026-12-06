"""规则回归测试：用 FastAPI TestClient + 每个用例独立的临时 SQLite 库。

运行（在 /workspace）：
    /tmp/dvenv/bin/python -m unittest discover -s tests -v
或使用任意装好 requirements.txt 的 Python：
    python -m unittest discover -s tests -v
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
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="delivery-test-"))
    os.environ["DELIVERY_DB"] = str(tmp / "test.db")
    db.init_db()
    return TestClient(app)


def client_at(path: str) -> TestClient:
    os.environ["DELIVERY_DB"] = path
    db.init_db()
    return TestClient(app)


def pub_v1(c: TestClient, op: str = "OP-V1"):
    return c.post(
        "/api/versions",
        json={
            "operation_id": op,
            "operator": "clerk-林",
            "base_version": 0,
            "note": "首版虚构门牌表",
            "entries": [
                {"entrance_id": "E-QW-03", "house_number": "青梧巷3号"},
                {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
                {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
                {"entrance_id": "E-QW-19", "house_number": "青梧巷19号"},
            ],
        },
    )


class VersionPublishTests(unittest.TestCase):
    def test_bijection_base_conflict_and_retired_reuse(self):
        with fresh_client() as c:
            r = pub_v1(c)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["current_version"], 1)

            # 版内门牌重复 -> 422，整批不写入
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-DUP-NUM",
                    "operator": "x",
                    "base_version": 1,
                    "entries": [
                        {"entrance_id": "E-A", "house_number": "同号"},
                        {"entrance_id": "E-B", "house_number": "同号"},
                    ],
                },
            )
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "duplicate_house_number")

            # 基于错误的现行版 -> 409，现行表照旧（仍为 v1）
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-BAD-BASE",
                    "operator": "x",
                    "base_version": 0,
                    "entries": [{"entrance_id": "E-X", "house_number": "X号"}],
                },
            )
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "base_version_mismatch")
            self.assertEqual(c.get("/api/versions/current").json()["version_num"], 1)

            # 现行入口消失却未登记撤除 -> 422
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-MISS",
                    "operator": "x",
                    "base_version": 1,
                    "entries": [
                        {"entrance_id": "E-QW-03", "house_number": "青梧巷3号"},
                        {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
                        {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
                        # E-QW-19 凭空消失
                    ],
                },
            )
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "unregistered_disappearance")

            # v2：撤除 E-QW-19（零接替）
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V2",
                    "operator": "clerk-林",
                    "base_version": 1,
                    "entries": [
                        {"entrance_id": "E-QW-03", "house_number": "青梧巷3号"},
                        {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
                        {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
                    ],
                    "removals": [{"entrance_id": "E-QW-19", "successor_ids": []}],
                },
            )
            self.assertEqual(r.status_code, 200, r.text)

            # 已撤除入口编号再次启用 -> 409
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-REUSE-ID",
                    "operator": "x",
                    "base_version": 2,
                    "entries": [
                        {"entrance_id": "E-QW-03", "house_number": "青梧巷3号"},
                        {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
                        {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
                        {"entrance_id": "E-QW-19", "house_number": "青梧巷19号新"},
                    ],
                },
            )
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "entrance_retired_reuse")

            # 旧版仍可查询
            v1 = c.get("/api/versions/1").json()
            self.assertEqual(len(v1["entries"]), 4)
            v2 = c.get("/api/versions/2").json()
            self.assertEqual(v2["removals"][0]["entrance_id"], "E-QW-19")
            self.assertEqual(v2["removals"][0]["successor_ids"], [])

    def test_successor_must_be_active_in_new_version(self):
        with fresh_client() as c:
            pub_v1(c)
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V2-BAD-SUCC",
                    "operator": "x",
                    "base_version": 1,
                    "entries": [
                        {"entrance_id": "E-QW-03", "house_number": "青梧巷3号"},
                        {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
                        {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
                    ],
                    "removals": [
                        {"entrance_id": "E-QW-19", "successor_ids": ["E-GHOST"]}
                    ],
                },
            )
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["detail"]["code"], "successor_not_active")


class NumberReuseFreezeTests(unittest.TestCase):
    def test_old_number_reused_does_not_join_frozen_candidates(self):
        with fresh_client() as c:
            pub_v1(c)
            # 旧门牌件在复用发生前入柜
            r = c.post(
                "/api/packages",
                json={
                    "operation_id": "OP-IN-REUSE",
                    "package_no": "PKG-REUSE-01",
                    "paper_number": "青梧巷3号",
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            pkg = r.json()["package"]
            self.assertEqual(pkg["status"], "claimable")
            self.assertEqual(pkg["origins"], [{"entrance_id": "E-QW-03", "found_versions": [1]}])

            # v2：E-QW-03 撤除并迁到 E-QW-03N；旧门牌 3 号被另一个入口 E-QW-21 复用
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V2-REUSE",
                    "operator": "clerk-林",
                    "base_version": 1,
                    "note": "3号门牌改挂另一处；原3号入口迁新门",
                    "entries": [
                        {"entrance_id": "E-QW-03N", "house_number": "青梧巷3号附2号"},
                        {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
                        {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
                        {"entrance_id": "E-QW-21", "house_number": "青梧巷3号"},
                    ],
                    "removals": [
                        {"entrance_id": "E-QW-03", "successor_ids": ["E-QW-03N"]},
                        {"entrance_id": "E-QW-19", "successor_ids": []},
                    ],
                },
            )
            self.assertEqual(r.status_code, 200, r.text)

            v2 = c.get("/api/versions/2").json()
            num_to_entrance = {e["house_number"]: e["entrance_id"] for e in v2["entries"]}
            self.assertEqual(num_to_entrance["青梧巷3号"], "E-QW-21")  # 门牌确实被复用

            pkg = c.get("/api/packages/PKG-REUSE-01").json()
            # 候选仍是入柜时冻结的 E-QW-03，沿接替到 E-QW-03N；E-QW-21 未加入
            self.assertEqual(pkg["origins"], [{"entrance_id": "E-QW-03", "found_versions": [1]}])
            dests = [d["entrance_id"] for d in pkg["resolution"]["destinations"]]
            self.assertEqual(dests, ["E-QW-03N"])
            self.assertTrue(pkg["resolution"]["complete"])
            self.assertEqual(pkg["status"], "claimable")

            # 复用之后才入柜、且不注版本的件：会查到 v1 旧主与 v2 新主两个原入口
            r = c.post(
                "/api/packages",
                json={
                    "operation_id": "OP-IN-AFTER",
                    "package_no": "PKG-REUSE-02",
                    "paper_number": "青梧巷3号",
                },
            )
            self.assertEqual(r.status_code, 200)
            pkg2 = r.json()["package"]
            self.assertEqual(pkg2["status"], "awaiting_confirmation")
            dests2 = sorted(d["entrance_id"] for d in pkg2["resolution"]["destinations"])
            self.assertEqual(dests2, ["E-QW-03N", "E-QW-21"])

            # 候选完整且仅两个 -> 不能选候选外的 E-QW-11
            r = c.post(
                "/api/packages/PKG-REUSE-02/confirm",
                json={
                    "operation_id": "OP-CONF-BAD",
                    "entrance_id": "E-QW-11",
                    "note": "想指定一个不相干入口",
                },
            )
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "outside_candidates")
            # 可以在候选中指定
            r = c.post(
                "/api/packages/PKG-REUSE-02/confirm",
                json={
                    "operation_id": "OP-CONF-OK",
                    "entrance_id": "E-QW-21",
                    "note": "纸单即当前3号门牌，现场核对为复用后的 E-QW-21",
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["package"]["status"], "claimable")


class SplitFlowTests(unittest.TestCase):
    def test_claimed_package_split_requires_return_then_reclaim(self):
        with fresh_client() as c:
            pub_v1(c)
            r = c.post(
                "/api/packages",
                json={"operation_id": "OP-IN-SPLIT", "package_no": "PKG-SPLIT-1",
                      "paper_number": "青梧巷7号"},
            )
            self.assertEqual(r.status_code, 200)

            r = c.post(
                "/api/packages/PKG-SPLIT-1/claim",
                json={"operation_id": "OP-CLM-OLD", "courier_id": "COUR-LING",
                      "courier_name": "阿岭"},
            )
            self.assertEqual(r.status_code, 200, r.text)
            old_claim = r.json()["claim"]
            self.assertEqual(old_claim["entrance_id"], "E-QW-07")
            self.assertEqual(old_claim["house_number_at_claim"], "青梧巷7号")
            self.assertEqual(old_claim["claim_version"], 1)
            old_no = old_claim["claim_no"]

            # v2：E-QW-07 拆成两个入口
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V2-SPLIT",
                    "operator": "clerk-林",
                    "base_version": 1,
                    "entries": [
                        {"entrance_id": "E-QW-03", "house_number": "青梧巷3号"},
                        {"entrance_id": "E-QW-07A", "house_number": "青梧巷7号"},
                        {"entrance_id": "E-QW-07B", "house_number": "青梧巷7号附1号"},
                        {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
                        {"entrance_id": "E-QW-19", "house_number": "青梧巷19号"},
                    ],
                    "removals": [{"entrance_id": "E-QW-07",
                                  "successor_ids": ["E-QW-07A", "E-QW-07B"]}],
                },
            )
            self.assertEqual(r.status_code, 200, r.text)

            # 旧单扫旧入口码：入口已分拆，不再是唯一去处 -> 拒签
            r = c.post(f"/api/claims/{old_no}/sign",
                       json={"operation_id": "OP-SIGN-OLD-SCAN",
                             "scanned_entrance_id": "E-QW-07"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "sign_destination_changed")
            self.assertEqual(
                sorted(d["entrance_id"] for d in r.json()["detail"]["resolution"]["destinations"]),
                ["E-QW-07A", "E-QW-07B"],
            )

            # 旧单扫新入口码：与领件入口不一致 -> 拒签
            r = c.post(f"/api/claims/{old_no}/sign",
                       json={"operation_id": "OP-SIGN-NEW-SCAN",
                             "scanned_entrance_id": "E-QW-07A"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "scan_entrance_mismatch")

            # 旧单仍有效时，不能把件直接派给第二人
            r = c.post(
                "/api/packages/PKG-SPLIT-1/claim",
                json={"operation_id": "OP-CLM-SECOND", "courier_id": "COUR-HE",
                      "courier_name": "阿禾"},
            )
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "package_already_claimed")

            # 先按原领件单登记实物退回
            r = c.post(f"/api/claims/{old_no}/return",
                       json={"operation_id": "OP-RET-OLD",
                             "reason": "7号入口分拆，旧单无法签收，实物退回"})
            self.assertEqual(r.status_code, 200, r.text)
            ret = r.json()
            self.assertEqual(ret["claim"]["status"], "returned")
            self.assertEqual(ret["package"]["status"], "awaiting_confirmation")
            self.assertEqual(
                sorted(d["entrance_id"] for d in ret["package"]["resolution"]["destinations"]),
                ["E-QW-07A", "E-QW-07B"],
            )

            # 候选完整但多个：候选外指定被拒
            r = c.post(
                "/api/packages/PKG-SPLIT-1/confirm",
                json={"operation_id": "OP-CONF-BAD2", "entrance_id": "E-QW-11",
                      "note": "错误指定"},
            )
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "outside_candidates")

            # 柜员在候选中确认主门
            r = c.post(
                "/api/packages/PKG-SPLIT-1/confirm",
                json={"operation_id": "OP-CONF-A", "entrance_id": "E-QW-07A",
                      "note": "现场核对纸单青梧巷7号对应主门 E-QW-07A；附1号为副门"},
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["package"]["status"], "claimable")
            self.assertEqual(r.json()["package"]["anchor_entrance_id"], "E-QW-07A")

            # 再按新去处领取给第二名送件员
            r = c.post(
                "/api/packages/PKG-SPLIT-1/claim",
                json={"operation_id": "OP-CLM-NEW", "courier_id": "COUR-HE",
                      "courier_name": "阿禾"},
            )
            self.assertEqual(r.status_code, 200, r.text)
            new_claim = r.json()["claim"]
            self.assertEqual(new_claim["entrance_id"], "E-QW-07A")
            self.assertEqual(new_claim["claim_version"], 2)
            new_no = new_claim["claim_no"]
            self.assertNotEqual(new_no, old_no)

            # 新单现场扫 E-QW-07A 签收成功，记录签收版本与当时门牌
            r = c.post(f"/api/claims/{new_no}/sign",
                       json={"operation_id": "OP-SIGN-NEW-OK",
                             "scanned_entrance_id": "E-QW-07A"})
            self.assertEqual(r.status_code, 200, r.text)
            signed = r.json()["claim"]
            self.assertEqual(signed["status"], "signed")
            self.assertEqual(signed["sign_version"], 2)
            self.assertEqual(signed["sign_house_number"], "青梧巷7号")
            self.assertEqual(signed["sign_scanned_entrance_id"], "E-QW-07A")

            # 件上保留原领件信息（旧单 returned + 新单 signed）
            pkg = c.get("/api/packages/PKG-SPLIT-1").json()
            self.assertEqual(pkg["status"], "signed")
            statuses = {cl["claim_no"]: cl["status"] for cl in pkg["claims"]}
            self.assertEqual(statuses[old_no], "returned")
            self.assertEqual(statuses[new_no], "signed")
            old = next(cl for cl in pkg["claims"] if cl["claim_no"] == old_no)
            self.assertEqual(old["courier_id"], "COUR-LING")
            self.assertEqual(old["entrance_id"], "E-QW-07")
            self.assertEqual(old["claim_version"], 1)


class GapAndVersionScopeTests(unittest.TestCase):
    def test_dead_end_gap_and_missing_origin(self):
        with fresh_client() as c:
            pub_v1(c)
            # PKG-DEAD：入柜时 E-QW-19 在用；v2 中 E-QW-19 零接替撤除
            r = c.post(
                "/api/packages",
                json={"operation_id": "OP-IN-DEAD", "package_no": "PKG-DEAD-1",
                      "paper_number": "青梧巷19号"},
            )
            self.assertEqual(r.json()["package"]["status"], "claimable")

            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V2-DEAD",
                    "operator": "clerk-林",
                    "base_version": 1,
                    "entries": [
                        {"entrance_id": "E-QW-03", "house_number": "青梧巷3号"},
                        {"entrance_id": "E-QW-07", "house_number": "青梧巷7号"},
                        {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
                    ],
                    "removals": [{"entrance_id": "E-QW-19", "successor_ids": []}],
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            recompute = r.json()["package_status_recompute"]
            self.assertEqual(recompute["awaiting_confirmation"], 1)

            pkg = c.get("/api/packages/PKG-DEAD-1").json()
            self.assertEqual(pkg["status"], "awaiting_confirmation")
            self.assertEqual(pkg["resolution"]["destinations"], [])
            self.assertEqual(pkg["resolution"]["gaps"][0]["kind"], "dead_end_removed")
            self.assertEqual(pkg["resolution"]["gaps"][0]["entrance_id"], "E-QW-19")

            # 说明必填
            r = c.post(
                "/api/packages/PKG-DEAD-1/confirm",
                json={"operation_id": "OP-CONF-NO-NOTE", "entrance_id": "E-QW-11", "note": "x"},
            )
            self.assertEqual(r.status_code, 422)

            # 有缺口时候选不完整，可指定任意在用入口 + 说明
            r = c.post(
                "/api/packages/PKG-DEAD-1/confirm",
                json={"operation_id": "OP-CONF-DEAD", "entrance_id": "E-QW-11",
                      "note": "19号入口已拆除无接替，现场核实件改交11号入口代收"},
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["package"]["status"], "claimable")

            # 纸单注明版本且该版查无此门牌 -> 原入口缺失缺口，只查该版
            r = c.post(
                "/api/packages",
                json={"operation_id": "OP-IN-NOORIG", "package_no": "PKG-NOORIG-1",
                      "paper_number": "青梧巷99号", "version": 1},
            )
            self.assertEqual(r.status_code, 200)
            pkg2 = r.json()["package"]
            self.assertEqual(pkg2["specified_version"], 1)
            self.assertEqual(pkg2["status"], "awaiting_confirmation")
            self.assertEqual(pkg2["resolution"]["gaps"][0]["kind"], "original_not_found")
            self.assertEqual(pkg2["origins"], [])

            # 注明不存在的版本 -> 404
            r = c.post(
                "/api/packages",
                json={"operation_id": "OP-IN-BADVER", "package_no": "PKG-BADVER",
                      "paper_number": "青梧巷11号", "version": 99},
            )
            self.assertEqual(r.status_code, 404)

    def test_specified_version_ignores_later_reuse(self):
        with fresh_client() as c:
            pub_v1(c)
            c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V2-REUSE2",
                    "operator": "x",
                    "base_version": 1,
                    "entries": [
                        {"entrance_id": "E-QW-03", "house_number": "青梧巷3号"},
                        {"entrance_id": "E-QW-11", "house_number": "青梧巷11号"},
                        {"entrance_id": "E-QW-21", "house_number": "青梧巷7号"},
                    ],
                    "removals": [
                        {"entrance_id": "E-QW-07", "successor_ids": ["E-QW-21"]},
                        {"entrance_id": "E-QW-19", "successor_ids": []},
                    ],
                },
            )
            # 纸单注明 v1 的 7 号 -> 只查 v1，命中旧主 E-QW-07
            r = c.post(
                "/api/packages",
                json={"operation_id": "OP-IN-SPEC", "package_no": "PKG-SPEC-1",
                      "paper_number": "青梧巷7号", "version": 1},
            )
            pkg = r.json()["package"]
            self.assertEqual(pkg["origins"], [{"entrance_id": "E-QW-07", "found_versions": [1]}])
            # 注明 v2 查 7 号 -> v2 中该门牌已改挂 E-QW-21（旧入口 E-QW-07 撤除）
            r2 = c.post(
                "/api/packages",
                json={"operation_id": "OP-IN-SPEC2", "package_no": "PKG-SPEC-2",
                      "paper_number": "青梧巷7号", "version": 2},
            )
            self.assertEqual(r2.status_code, 200, r2.text)
            self.assertEqual(
                r2.json()["package"]["origins"],
                [{"entrance_id": "E-QW-21", "found_versions": [2]}],
            )


class MergeAndRenumberTests(unittest.TestCase):
    def test_merge_old_slip_blocked_then_return_reclaim(self):
        with fresh_client() as c:
            c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V1-M", "operator": "x", "base_version": 0,
                    "entries": [
                        {"entrance_id": "E-A", "house_number": "青梧巷1号"},
                        {"entrance_id": "E-B", "house_number": "青梧巷2号"},
                    ],
                },
            )
            c.post("/api/packages",
                   json={"operation_id": "OP-IN-M", "package_no": "PKG-M-1",
                         "paper_number": "青梧巷1号"})
            r = c.post("/api/packages/PKG-M-1/claim",
                       json={"operation_id": "OP-CLM-M", "courier_id": "C1",
                             "courier_name": "阿岭"})
            old_no = r.json()["claim"]["claim_no"]
            self.assertEqual(r.json()["claim"]["entrance_id"], "E-A")

            # v2：E-A、E-B 合并为 E-M
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V2-MERGE", "operator": "x", "base_version": 1,
                    "entries": [{"entrance_id": "E-M", "house_number": "青梧巷1号"}],
                    "removals": [
                        {"entrance_id": "E-A", "successor_ids": ["E-M"]},
                        {"entrance_id": "E-B", "successor_ids": ["E-M"]},
                    ],
                },
            )
            self.assertEqual(r.status_code, 200, r.text)

            # 扫旧入口码：路径唯一汇聚到 E-M，但旧入口自身已不是去处
            r = c.post(f"/api/claims/{old_no}/sign",
                       json={"operation_id": "OP-SIGN-M-OLD", "scanned_entrance_id": "E-A"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "sign_destination_changed")
            # 扫合并后的新入口：与单上入口不符
            r = c.post(f"/api/claims/{old_no}/sign",
                       json={"operation_id": "OP-SIGN-M-NEW", "scanned_entrance_id": "E-M"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "scan_entrance_mismatch")

            # 退回后从 E-A 追查，唯一汇聚 E-M -> 自动可领
            r = c.post(f"/api/claims/{old_no}/return",
                       json={"operation_id": "OP-RET-M"})
            self.assertEqual(r.json()["package"]["status"], "claimable")
            r = c.post("/api/packages/PKG-M-1/claim",
                       json={"operation_id": "OP-CLM-M2", "courier_id": "C2",
                             "courier_name": "阿禾"})
            new_no = r.json()["claim"]["claim_no"]
            self.assertEqual(r.json()["claim"]["entrance_id"], "E-M")
            r = c.post(f"/api/claims/{new_no}/sign",
                       json={"operation_id": "OP-SIGN-M-OK", "scanned_entrance_id": "E-M"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["claim"]["sign_house_number"], "青梧巷1号")

    def test_swap_numbers_keeps_entrance_identity_sign_at_same_entrance(self):
        with fresh_client() as c:
            c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V1-SWAP", "operator": "x", "base_version": 0,
                    "entries": [
                        {"entrance_id": "E-A", "house_number": "青梧巷3号"},
                        {"entrance_id": "E-B", "house_number": "青梧巷5号"},
                    ],
                },
            )
            c.post("/api/packages",
                   json={"operation_id": "OP-IN-SWAP", "package_no": "PKG-SWAP-1",
                         "paper_number": "青梧巷3号"})
            r = c.post("/api/packages/PKG-SWAP-1/claim",
                       json={"operation_id": "OP-CLM-SWAP", "courier_id": "C1",
                             "courier_name": "阿岭"})
            cl = r.json()["claim"]
            no = cl["claim_no"]
            self.assertEqual(cl["entrance_id"], "E-A")
            self.assertEqual(cl["house_number_at_claim"], "青梧巷3号")

            # 同一版内交换两个入口的号码；身份不变
            r = c.post(
                "/api/versions",
                json={
                    "operation_id": "OP-V2-SWAP", "operator": "x", "base_version": 1,
                    "entries": [
                        {"entrance_id": "E-A", "house_number": "青梧巷5号"},
                        {"entrance_id": "E-B", "house_number": "青梧巷3号"},
                    ],
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            v2 = c.get("/api/versions/2").json()
            m = {e["entrance_id"]: e["house_number"] for e in v2["entries"]}
            self.assertEqual(m, {"E-A": "青梧巷5号", "E-B": "青梧巷3号"})

            # 仅换号：送件员仍可在同一入口 E-A 签收；签收记录用 v2 现行门牌
            r = c.post(f"/api/claims/{no}/sign",
                        json={"operation_id": "OP-SIGN-SWAP", "scanned_entrance_id": "E-A"})
            self.assertEqual(r.status_code, 200, r.text)
            signed = r.json()["claim"]
            self.assertEqual(signed["status"], "signed")
            self.assertEqual(signed["sign_version"], 2)
            self.assertEqual(signed["sign_house_number"], "青梧巷5号")
            # 原领件信息不变
            self.assertEqual(signed["house_number_at_claim"], "青梧巷3号")
            self.assertEqual(signed["claim_version"], 1)


class IdempotencyAndRestartTests(unittest.TestCase):
    def test_replay_returns_first_result_tamper_rejected_and_restart_persists(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="delivery-restart-"))
        dbp = str(tmp / "restart.db")
        with client_at(dbp) as c:
            r = c.post("/api/versions", json={
                "operation_id": "OP-PUB-1", "operator": "clerk", "base_version": 0,
                "entries": [{"entrance_id": "E-1", "house_number": "青梧巷1号"}]})
            self.assertEqual(r.status_code, 200)
            first_seq = r.json()["seq"]

            r = c.post("/api/packages", json={
                "operation_id": "OP-IN-1", "package_no": "PKG-R-1",
                "paper_number": "青梧巷1号"})
            self.assertEqual(r.status_code, 200)

            r = c.post("/api/packages/PKG-R-1/claim", json={
                "operation_id": "OP-CLM-1", "courier_id": "COUR-A",
                "courier_name": "阿岭"})
            self.assertEqual(r.status_code, 200)
            claim_no = r.json()["claim"]["claim_no"]

            # 原样重放发布：首次结果 + replay 头 + 相同 seq
            r2 = c.post("/api/versions", json={
                "operation_id": "OP-PUB-1", "operator": "clerk", "base_version": 0,
                "entries": [{"entrance_id": "E-1", "house_number": "青梧巷1号"}]})
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.headers.get("x-idempotent-replay"), "true")
            self.assertEqual(r2.json()["seq"], first_seq)
            self.assertEqual(r2.json()["current_version"], 1)

            # 同编号改内容 -> 拒绝
            r3 = c.post("/api/versions", json={
                "operation_id": "OP-PUB-1", "operator": "clerk", "base_version": 0,
                "entries": [{"entrance_id": "E-2", "house_number": "别的号"}]})
            self.assertEqual(r3.status_code, 409)
            self.assertEqual(r3.json()["detail"]["code"], "operation_id_content_mismatch")

            # 受理顺序事件
            ev = c.get("/api/events?limit=50").json()["events"]
            seqs = [e["seq"] for e in ev]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual([e["op_type"] for e in ev],
                             ["publish_version", "intake_package", "claim_package"])

        # 模拟后端重启：新进程式的新 TestClient（新连接）打开同一个 SQLite 文件
        with client_at(dbp) as c2:
            h = c2.get("/health").json()
            self.assertEqual(h["current_version"], 1)
            ov = c2.get("/api/overview").json()
            self.assertEqual(ov["counts"]["claimed"], 1)
            self.assertEqual(ov["counts"]["signed"], 0)
            hand = ov["in_hand"][0]
            self.assertEqual(hand["package_no"], "PKG-R-1")
            self.assertEqual(hand["courier_id"], "COUR-A")
            self.assertEqual(hand["entrance_id"], "E-1")
            pkg = c2.get("/api/packages/PKG-R-1").json()
            self.assertEqual(pkg["status"], "claimed")
            self.assertEqual(pkg["claims"][0]["claim_no"], claim_no)
            self.assertEqual(pkg["claims"][0]["status"], "active")


if __name__ == "__main__":
    unittest.main(verbosity=2)
