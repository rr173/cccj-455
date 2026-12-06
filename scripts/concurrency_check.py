#!/usr/bin/env python3
"""并发与受理顺序检查（只依赖标准库 + 本机 FastAPI/uvicorn）。

它会：
  A. 起一个独立临时库的后端，12 个线程同时领同一件 -> 恰好 1 个成功；
  B. 8 个线程用同一个写操作编号并发领件 -> 全部返回同一首次结果（幂等）；
  C. 连续 10 轮「发布分拆版本」与「旧单签收」并发交错，
     逐轮校验结果只能对应某种确定的受理顺序，不出现矛盾回执；
  D. 代收现金并发缴款 / 同编号幂等 / 封账×签收 5 轮交错；
  E. 水损案件：8 线程并发换同一张临签恰好 1 个赢家，
     以及「开案扣留 × 领件」交错只有两种可解释结局且扣留状态与赢家一致。

用法：
    python scripts/concurrency_check.py [--port 8012]
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = pathlib.Path(__file__).resolve().parent.parent


def http(method: str, url: str, body: dict | None = None, timeout: int = 30):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {}), resp.headers
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return e.code, payload, e.headers


def wait_health(base: str, proc: subprocess.Popen, timeout: float = 40) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn 提前退出 rc={proc.returncode}")
        try:
            st, _, _ = http("GET", base + "/health", timeout=2)
            if st == 200:
                return
        except (urllib.error.URLError, ConnectionError):
            time.sleep(0.25)
    raise TimeoutError("等待后端健康检查超时")


def start_server(port: int):
    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="delivery-conc-"))
    db_path = tmpdir / "conc.db"
    log_path = tmpdir / "uvicorn.log"
    log_f = open(log_path, "wb")
    env = os.environ.copy()
    env["DELIVERY_DB"] = str(db_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
    )
    try:
        wait_health(f"http://127.0.0.1:{port}", proc)
    except Exception:
        proc.terminate()
        print(log_path.read_text(errors="replace")[-3000:])
        raise
    return proc, log_f, log_path, db_path


def stop_server(proc: subprocess.Popen, log_f) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    log_f.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8012)
    args = parser.parse_args()
    base = f"http://127.0.0.1:{args.port}"

    failures: list[str] = []

    def expect(cond: bool, label: str) -> None:
        print(("  ✅ " if cond else "  ❌ ") + label)
        if not cond:
            failures.append(label)

    proc, log_f, log_path, db_path = start_server(args.port)
    try:
        # 初始版本
        st, r, _ = http("POST", base + "/api/versions", {
            "operation_id": "CONC-PUB-V1", "operator": "conc",
            "base_version": 0,
            "entries": [
                {"entrance_id": "E-RACE", "house_number": "青梧巷竞速1号"},
                *[
                    {"entrance_id": f"E-IT-{i}", "house_number": f"青梧巷交错{i}号"}
                    for i in range(10)
                ],
                {"entrance_id": "E-KEEP", "house_number": "青梧巷常号"},
            ],
        })
        assert st == 200, r
        print(f"初始 v1 已发布（{len(r['version']['entries'])} 个入口），DB={db_path}")

        # ---------------------------------------------------------------- A
        print("\n[A] 12 个线程同时领取同一件 PKG-RACE-1（不同操作编号）")
        st, r, _ = http("POST", base + "/api/packages", {
            "operation_id": "CONC-IN-RACE", "package_no": "PKG-RACE-1",
            "paper_number": "青梧巷竞速1号"})
        assert st == 200, r

        def claim_once(i: int):
            return http("POST", base + "/api/packages/PKG-RACE-1/claim", {
                "operation_id": f"CONC-CLM-RACE-{i}",
                "courier_id": f"COUR-RACE-{i}", "courier_name": f"竞速员{i}"})

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(claim_once, range(12)))
        wins = [x for x in results if x[0] == 200]
        conflicts = [x for x in results if x[0] == 409
                     and x[1].get("detail", {}).get("code") == "package_already_claimed"]
        print(f"    成功 {len(wins)}，争领冲突 {len(conflicts)}，其他 {12 - len(wins) - len(conflicts)}")
        expect(len(wins) == 1, "恰好一个领件请求成功")
        expect(len(conflicts) == 11, "其余 11 个得到 package_already_claimed")
        st, ov, _ = http("GET", base + "/api/overview")
        expect(ov["counts"]["claimed"] == 1 and len(ov["in_hand"]) == 1,
               "总览中该件只在一名送件员手上")

        # ---------------------------------------------------------------- B
        print("\n[B] 8 个线程用同一个 operation_id 并发领取 PKG-IDEM-1")
        st, r, _ = http("POST", base + "/api/packages", {
            "operation_id": "CONC-IN-IDEM", "package_no": "PKG-IDEM-1",
            "paper_number": "青梧巷常号"})
        assert st == 200, r

        barrier = threading.Barrier(8)

        def same_op_claim(_i: int):
            barrier.wait()
            return http("POST", base + "/api/packages/PKG-IDEM-1/claim", {
                "operation_id": "CONC-CLM-SAME-OP",
                "courier_id": "COUR-SAME", "courier_name": "同一写编号"})

        with ThreadPoolExecutor(max_workers=8) as pool:
            same_results = list(pool.map(same_op_claim, range(8)))
        seqs = {x[1].get("seq") for x in same_results if x[0] == 200}
        claim_nos = {x[1].get("claim", {}).get("claim_no") for x in same_results if x[0] == 200}
        replay_headers = sum(1 for x in same_results if x[2].get("X-Idempotent-Replay") == "true")
        print(f"    全部 200：{all(x[0] == 200 for x in same_results)}；"
              f"seq 集合={seqs}；领件单集合={claim_nos}；replay 响应数={replay_headers}")
        expect(all(x[0] == 200 for x in same_results), "同编号并发请求全部返回成功")
        expect(len(seqs) == 1 and len(claim_nos) == 1, "全部返回首次的同一 seq 与同一张领件单")
        expect(replay_headers == 7, "除首个受理外其余 7 个带幂等重放头")
        st, pkg, _ = http("GET", base + "/api/packages/PKG-IDEM-1")
        active = [c for c in pkg["claims"] if c["status"] == "active"]
        expect(len(active) == 1, "数据库中该件只有一张有效领件单")

        # ---------------------------------------------------------------- C
        print("\n[C] 10 轮「分拆发布 vs 旧单签收」并发交错")
        order_tally = {"sign_first": 0, "publish_first": 0, "other": 0}
        invariant_ok = True
        for i in range(10):
            st, cur, _ = http("GET", base + "/api/versions/current")
            assert st == 200, cur
            v = cur["version_num"]
            target = f"E-IT-{i}"
            tentry = next(e for e in cur["entries"] if e["entrance_id"] == target)
            tnum = tentry["house_number"]

            pkg_no = f"PKG-IT-{i}"
            st, r, _ = http("POST", base + "/api/packages", {
                "operation_id": f"CONC-IN-IT-{i}", "package_no": pkg_no,
                "paper_number": tnum})
            assert st == 200, r
            st, r, _ = http("POST", f"{base}/api/packages/{pkg_no}/claim", {
                "operation_id": f"CONC-CLM-IT-{i}", "courier_id": "COUR-IT",
                "courier_name": "交错员"})
            assert st == 200, r
            claim_no = r["claim"]["claim_no"]

            new_entries = [e for e in cur["entries"] if e["entrance_id"] != target]
            new_entries += [
                {"entrance_id": f"{target}-A", "house_number": tnum},
                {"entrance_id": f"{target}-B", "house_number": f"{tnum}附1号"},
            ]
            pub_body = {
                "operation_id": f"CONC-PUB-IT-{i}", "operator": "conc",
                "base_version": v,
                "entries": new_entries,
                "removals": [{"entrance_id": target,
                              "successor_ids": [f"{target}-A", f"{target}-B"]}],
            }
            sign_body = {
                "operation_id": f"CONC-SIGN-IT-{i}",
                "scanned_entrance_id": target,
            }
            bar = threading.Barrier(2)

            def do_pub():
                bar.wait()
                return http("POST", base + "/api/versions", pub_body)

            def do_sign():
                bar.wait()
                return http("POST", f"{base}/api/claims/{claim_no}/sign", sign_body)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_pub = pool.submit(do_pub)
                f_sign = pool.submit(do_sign)
                pub_st, pub_j, _ = f_pub.result()
                sign_st, sign_j, _ = f_sign.result()

            if pub_st != 200 or pub_j.get("current_version") != v + 1:
                invariant_ok = False
                print(f"    轮 {i}: 发布异常 {pub_st} {pub_j}")
                order_tally["other"] += 1
                continue

            if sign_st == 200 and sign_j["claim"]["sign_version"] == v:
                # 签收事务先提交：它看到的还是 v，旧入口仍是唯一去处
                order_tally["sign_first"] += 1
                ok = sign_j["claim"]["status"] == "signed"
            elif sign_st == 409 and sign_j.get("detail", {}).get("code") == "sign_destination_changed":
                # 发布先提交：v+1 已把目标拆成两处，旧单签收被拒
                order_tally["publish_first"] += 1
                ok = True
            else:
                order_tally["other"] += 1
                ok = False
                print(f"    轮 {i}: 无法解释的签收回执 {sign_st} {json.dumps(sign_j, ensure_ascii=False)[:400]}")
            invariant_ok = invariant_ok and ok
            print(f"    轮 {i} v{v}->v{v+1}: 发布=200；签收={sign_st} "
                  f"{'成功@v'+str(v) if sign_st==200 else sign_j.get('detail',{}).get('code')}")

        expect(invariant_ok, "10 轮交错的查询/回执都能对应唯一受理顺序，无矛盾")
        print(f"    受理顺序分布：{order_tally}")
        expect(order_tally["other"] == 0, "没有无法解释的交错结果")

        st, ev, _ = http("GET", base + "/api/events?limit=500")
        seqs = [e["seq"] for e in ev["events"]]
        expect(seqs == sorted(seqs), f"event_log seq 单调（共 {len(seqs)} 条受理事件）")

        # ---------------------------------------------------------------- D
        print("\n[D] 代收现金：并发缴款/冲正/封账交错，回执均可按同一受理顺序解释")
        # D0：再造一名送件员、一个未结班次与两张代收凭据
        st, r, _ = http("POST", base + "/api/cod/shifts", {
            "operation_id": "CONC-SHF-COD-1", "courier_id": "COUR-COD",
            "courier_name": "代收交错员"})
        assert st == 200, r
        cod_shift_1 = r["shift"]["shift_id"]
        voucher_nos = []
        for i, amt in enumerate((1000, 2000), start=1):
            pno = f"PKG-COD-RACE-{i}"
            st, r, _ = http("POST", base + "/api/packages", {
                "operation_id": f"CONC-COD-IN-{i}", "package_no": pno,
                "paper_number": "青梧巷竞速1号", "cod_amount_cents": amt})
            assert st == 200, r
            st, r, _ = http("POST", f"{base}/api/packages/{pno}/claim", {
                "operation_id": f"CONC-COD-CLM-{i}", "courier_id": "COUR-COD",
                "courier_name": "代收交错员"})
            assert st == 200, r
            claim_no = r["claim"]["claim_no"]
            st, r, _ = http("POST", f"{base}/api/claims/{claim_no}/sign", {
                "operation_id": f"CONC-COD-SIGN-{i}",
                "scanned_entrance_id": "E-RACE",
                "cash_collected_cents": amt, "shift_id": cod_shift_1})
            assert st == 200, r
            voucher_nos.append(r["cod_voucher"]["voucher_no"])
        v_a, v_b = voucher_nos

        # D1：6 个线程同时对同一班登记缴款（不同操作编号），各自核销同一批凭据。
        # 受不超缴约束：v_a 仅欠 1000，而每笔请求都要核销 v_a 300，
        # 因此最多 3 笔成功，其余必然收到 voucher_overpayment；
        # 成功笔数与最终逐件余额必须严格对应，不会出现超缴或负欠款。
        def cod_pay_once(i: int):
            return http("POST", base + "/api/cod/payments", {
                "operation_id": f"CONC-COD-PAY-{i}",
                "shift_id": cod_shift_1, "total_cents": 900,
                "items": [{"voucher_no": v_a, "amount_cents": 300},
                          {"voucher_no": v_b, "amount_cents": 600}]})

        with ThreadPoolExecutor(max_workers=6) as pool:
            pay_results = list(pool.map(cod_pay_once, range(6)))
        ok_pays = [x for x in pay_results if x[0] == 200]
        rejected = [x for x in pay_results
                    if x[0] == 422 and x[1].get("detail", {}).get("code")
                    in ("voucher_overpayment", "payment_total_mismatch")]
        print(f"    并发缴款：成功 {len(ok_pays)} 笔，超缴/总额拒绝 {len(rejected)} 笔，"
              f"其他 {6 - len(ok_pays) - len(rejected)} 笔")
        expect(len(ok_pays) + len(rejected) == 6, "所有并发缴款回执非成功即明确的超缴类拒绝")
        expect(1 <= len(ok_pays) <= 3, "受 v_a 欠款 1000 上限约束，成功笔数在 1..3 之间")
        expect(len(rejected) >= 3, "超出欠款上限的并发请求均被超缴拦截")
        st, acct, _ = http("GET", base + "/api/cod/couriers/COUR-COD/account")
        bals = {v["voucher_no"]: v["outstanding_cents"] for v in acct["vouchers"]}
        # 成功 k 笔 => v_a 欠 1000-300k、v_b 欠 2000-600k，均不得为负
        k = len(ok_pays)
        expect(bals == {v_a: 1000 - 300 * k, v_b: 2000 - 600 * k}
               and all(x >= 0 for x in bals.values()),
               f"最终逐件欠款与 {k} 笔成功缴款严格对应（{bals}），无超缴/负欠")

        # D2：8 个线程用同一 operation_id 并发登记同一笔缴款 -> 全部返回同一首次结果。
        # 核销 v_b（D1 后仍有充足欠款），避免与 D1 的余额耦合。
        barrier = threading.Barrier(8)

        def same_op_pay(_i: int):
            barrier.wait()
            return http("POST", base + "/api/cod/payments", {
                "operation_id": "CONC-COD-PAY-SAME",
                "shift_id": cod_shift_1, "total_cents": 100,
                "items": [{"voucher_no": v_b, "amount_cents": 100}]})

        with ThreadPoolExecutor(max_workers=8) as pool:
            same_results = list(pool.map(same_op_pay, range(8)))
        seqs_pay = {x[1].get("seq") for x in same_results if x[0] == 200}
        pay_nos = {x[1].get("payment", {}).get("payment_no")
                   for x in same_results if x[0] == 200}
        replay_n = sum(1 for x in same_results if x[2].get("X-Idempotent-Replay") == "true")
        expect(all(x[0] == 200 for x in same_results), "同编号并发缴款全部 200")
        expect(len(seqs_pay) == 1 and len(pay_nos) == 1,
               "同编号并发缴款返回同一 seq 与同一缴款编号")
        expect(replay_n == 7, "除首个受理外其余 7 个带幂等重放头")
        st, vb_detail, _ = http("GET", base + f"/api/cod/vouchers/{v_b}")
        expect(vb_detail["applied_cents"] == 600 * k + 100,
               "幂等并发只核销一次，applied 金额不重复累计")

        # D3：封账 vs 新增代收签收 并发交错，跑 5 轮，每轮回执必须能对应唯一顺序
        for i in range(5):
            st, sh, _ = http("GET", base + f"/api/cod/shifts/{cod_shift_1}")
            if sh["status"] == "sealed":
                # 上一轮封账先提交 -> 开新班继续
                st, r, _ = http("POST", base + "/api/cod/shifts", {
                    "operation_id": f"CONC-SHF-COD-NEXT-{i}", "courier_id": "COUR-COD",
                    "courier_name": "代收交错员"})
                assert st == 200, r
                cod_shift_1 = r["shift"]["shift_id"]
                st, sh, _ = http("GET", base + f"/api/cod/shifts/{cod_shift_1}")
            assert sh["status"] == "open"
            checksum = sh["bill"]["bill_checksum"]
            # 再准备一件可签收的代收件，让「新增代收」也参与交错
            pno = f"PKG-COD-IT-{i}"
            st, _, _ = http("POST", base + "/api/packages", {
                "operation_id": f"CONC-COD-IT-IN-{i}", "package_no": pno,
                "paper_number": "青梧巷竞速1号", "cod_amount_cents": 500})
            assert st == 200
            st, r, _ = http("POST", f"{base}/api/packages/{pno}/claim", {
                "operation_id": f"CONC-COD-IT-CLM-{i}", "courier_id": "COUR-COD",
                "courier_name": "代收交错员"})
            assert st == 200
            it_claim = r["claim"]["claim_no"]
            seal_body = {
                "operation_id": f"CONC-COD-SEAL-{i}",
                "expected_bill_checksum": checksum,
            }
            sign_body = {
                "operation_id": f"CONC-COD-IT-SIGN-{i}",
                "scanned_entrance_id": "E-RACE",
                "cash_collected_cents": 500,
                "shift_id": cod_shift_1,
            }
            bar = threading.Barrier(2)

            def do_seal():
                bar.wait()
                return http("POST", f"{base}/api/cod/shifts/{cod_shift_1}/seal", seal_body)

            def do_sign():
                bar.wait()
                return http("POST", f"{base}/api/claims/{it_claim}/sign", sign_body)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_seal = pool.submit(do_seal)
                f_sign = pool.submit(do_sign)
                seal_st, seal_j, _ = f_seal.result()
                sign_st, sign_j, _ = f_sign.result()

            explainable = False
            if seal_st == 200 and sign_st == 200:
                # 不可能同时成立（封账后班次不可再签收），除非签收先提交且其改变了
                # 账单 -> 封账应 409；两者都 200 说明逻辑有误
                explainable = False
            elif seal_st == 200 and sign_st == 409 \
                    and sign_j.get("detail", {}).get("code") == "shift_not_open":
                explainable = True  # 封账先提交：签收落在已封班次
            elif (seal_st == 409 and sign_st == 200
                  and seal_j.get("detail", {}).get("code")
                  == "shift_bill_changed_recheck_required"):
                explainable = True  # 签收先提交：账单变化，封账被要求重新核对
            print(f"    轮 {i}: 封账={seal_st} 签收={sign_st} "
                  f"{'可解释' if explainable else '不可解释'}")
            expect(explainable,
                   f"轮 {i} 封账/签收交错回执对应唯一受理顺序 "
                   f"(seal={seal_st} {seal_j.get('detail', {}).get('code')}, "
                   f"sign={sign_st} {sign_j.get('detail', {}).get('code')})")

        # 最终不变量：所有凭据欠款在 [0, 代收额] 内；event_log 仍单调
        st, acct, _ = http("GET", base + "/api/cod/couriers/COUR-COD/account")
        invariant = all(0 <= v["outstanding_cents"] <= v["amount_cents"]
                        for v in acct["vouchers"])
        expect(invariant, "交错后每张凭据 0 <= 欠款 <= 代收额，无超缴")
        st, ev, _ = http("GET", base + "/api/events?limit=800")
        seqs = [e["seq"] for e in ev["events"]]
        expect(seqs == sorted(seqs), f"event_log seq 仍单调（共 {len(seqs)} 条）")

        # ---------------------------------------------------------------- E
        print("\n[E] 水损案件：并发换签唯一赢家 + 开案×领件交错可解释")
        st, r, _ = http("POST", base + "/api/packages", {
            "operation_id": "CONC-INC-IN-1", "package_no": "PKG-INC-C1",
            "paper_number": "青梧巷常号"})
        assert st == 200, r
        st, r, _ = http("POST", base + "/api/packages", {
            "operation_id": "CONC-INC-IN-2", "package_no": "PKG-INC-C2",
            "paper_number": "青梧巷竞速1号"})
        assert st == 200, r
        st, r, _ = http("POST", base + "/api/incidents", {
            "operation_id": "CONC-INC-OPEN", "incident_no": "AC-CONC-INC",
            "operator": "conc", "note": "并发检查案件",
            "package_nos": ["PKG-INC-C1", "PKG-INC-C2"],
            "tags": [
                {"tag_no": "LT-CI-1",
                 "candidate_package_nos": ["PKG-INC-C1", "PKG-INC-C2"]},
                {"tag_no": "LT-CI-2", "candidate_package_nos": ["PKG-INC-C2"]},
            ]})
        assert st == 200, r

        def inc_swap_once(i: int):
            return http("POST", base + "/api/incidents/AC-CONC-INC/swaps", {
                "operation_id": f"CONC-INC-SWAP-{i}",
                "tag_no": "LT-CI-1", "package_no": "PKG-INC-C1"})

        with ThreadPoolExecutor(max_workers=8) as pool:
            inc_results = list(pool.map(inc_swap_once, range(8)))
        inc_wins = [x for x in inc_results if x[0] == 200]
        inc_locked = [x for x in inc_results
                      if x[0] == 409
                      and x[1].get("detail", {}).get("code") == "tag_already_swapped"]
        print(f"    并发换签 LT-CI-1：成功 {len(inc_wins)}，已换锁定 {len(inc_locked)}，"
              f"其他 {8 - len(inc_wins) - len(inc_locked)}")
        expect(len(inc_wins) == 1, "8 线程并发换同一临签恰好 1 个成功")
        expect(len(inc_locked) == 7, "其余 7 个得到 tag_already_swapped")
        st, inc, _ = http("GET", base + "/api/incidents/AC-CONC-INC")
        expect(len(inc["swaps"]) == 1
               and inc["swaps"][0]["package_no"] == "PKG-INC-C1",
               "案件中只有一条换签且配对正确")
        st, det, _ = http("GET", base + "/api/packages/PKG-INC-C1/detention")
        expect(det["detained"] is False, "赢家换签后 C1 解除扣留")
        st, det2, _ = http("GET", base + "/api/packages/PKG-INC-C2/detention")
        expect(det2["detained"] is True, "同组未换的 C2 继续扣留")

        # E2：开案扣留与领件并发交错（单件案件）：两种结局互斥且与扣留状态一致。
        st, r, _ = http("POST", base + "/api/packages", {
            "operation_id": "CONC-INC-IN-RACE", "package_no": "PKG-INC-RACE",
            "paper_number": "青梧巷常号"})
        assert st == 200, r
        race_bar = threading.Barrier(2)
        race_out: dict[str, tuple] = {}

        def race_open():
            race_bar.wait()
            race_out["open"] = http("POST", base + "/api/incidents", {
                "operation_id": "CONC-INC-RACE-OPEN", "incident_no": "AC-CONC-RACE",
                "package_nos": ["PKG-INC-RACE"],
                "tags": [{"tag_no": "LT-CR",
                          "candidate_package_nos": ["PKG-INC-RACE"]}]})

        def race_claim():
            race_bar.wait()
            race_out["claim"] = http("POST", base + "/api/packages/PKG-INC-RACE/claim", {
                "operation_id": "CONC-INC-RACE-CLAIM",
                "courier_id": "COUR-INC", "courier_name": "案件竞速员"})

        t1 = threading.Thread(target=race_open)
        t2 = threading.Thread(target=race_claim)
        t1.start(); t2.start(); t1.join(); t2.join()
        os_, oj, _ = race_out["open"]
        cs, cj, _ = race_out["claim"]
        st, det_race, _ = http("GET", base + "/api/packages/PKG-INC-RACE/detention")
        if os_ == 200:
            explainable = (cs == 409
                           and cj.get("detail", {}).get("code")
                           == "package_detained_by_incident"
                           and det_race["detained"] is True)
            print(f"    开案×领件：开案先提交 open=200；领件={cs} "
                  f"{cj.get('detail', {}).get('code')}；当前扣留={det_race['detained']}")
        else:
            ocode = oj.get("detail", {}).get("code")
            explainable = (cs == 200
                           and ocode in ("package_not_in_cabinet",
                                         "package_has_active_claim")
                           and det_race["detained"] is False)
            print(f"    开案×领件：领件先提交 claim=200；开案={os_} {ocode}；"
                  f"当前扣留={det_race['detained']}")
        expect(explainable,
               "开案×领件交错只有两种可解释结局，且扣留状态与先提交的赢家一致")

    finally:
        stop_server(proc, log_f)

    print("\n" + ("=" * 70))
    if failures:
        print(f"并发检查失败 {len(failures)} 项：")
        for f in failures:
            print(" -", f)
        print(f"服务器日志：{log_path}")
        return 1
    print("✅ 并发与受理顺序检查全部通过（争领唯一赢家、同编号幂等、交错可解释、"
          "代收并发约束、水损换签唯一赢家与开案×领件互斥结局）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
