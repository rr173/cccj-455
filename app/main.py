"""FastAPI 本地送件后端。

运行：
    DELIVERY_DB=data/delivery.db python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

所有写接口都要求请求体带 ``operation_id``：
* 同一编号原样重送 -> 返回首次成功结果（响应头 ``X-Idempotent-Replay: true``）；
* 同一编号但内容不同 -> 409 ``operation_id_content_mismatch``。
每个成功写操作在同一个 SQLite 事务内追加 ``event_log``，响应中的 ``seq``
即该次受理在全局提交顺序中的序号。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from . import db, domain as D
from . import cod as C
from . import reservations as R
from . import incidents as I
from . import serializers as S
from .domain import PublishError
from .schemas import (
    CandidateCorrectionIn,
    ClaimIn,
    ConfirmIn,
    IncidentOpenIn,
    IntakeIn,
    PaymentIn,
    PublishIn,
    ReversalIn,
    ReservationCancelIn,
    ReservationClaimIn,
    ReservationCreateIn,
    ReturnIn,
    ServiceConfigIn,
    ShiftOpenIn,
    ShiftSealIn,
    SignIn,
    TagSwapIn,
)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> Iterator[None]:
    db.init_db()
    yield


app = FastAPI(
    title="街道门牌换牌 · 本地送件后端",
    description="Python + FastAPI + SQLite；虚构门牌与件号；含代收现金交班结账、"
    "预约承诺/派件运力核算与面单水损事故（临签换正式件号）身份核对案件。",
    version="1.3.0",
    lifespan=lifespan,
)


def get_conn() -> Iterator[sqlite3.Connection]:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(PublishError)
async def handle_publish_error(_request: Request, exc: PublishError) -> JSONResponse:
    """发布校验失败：整批已在事务中回滚，现行表保持原样。"""
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": exc.message, **exc.extra}},
    )


# ---------------------------------------------------------------------------
# 写事务 / 幂等基础设施
# ---------------------------------------------------------------------------

def _idempotent_replay(
    conn: sqlite3.Connection, operation_id: str, op_type: str, payload: dict[str, Any]
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT request_hash, response_json FROM write_ops WHERE operation_id=?",
        (operation_id,),
    ).fetchone()
    if row is None:
        return None
    if row["request_hash"] != D.payload_hash(op_type, payload):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "operation_id_content_mismatch",
                "message": f"写操作编号 {operation_id} 已用于不同内容的请求；"
                "原样重送才返回首次结果，改内容请更换新的操作编号。",
                "operation_id": operation_id,
                "op_type": op_type,
            },
        )
    return json.loads(row["response_json"])


def _record_success(
    conn: sqlite3.Connection,
    operation_id: str,
    op_type: str,
    payload: dict[str, Any],
    response: dict[str, Any],
) -> dict[str, Any]:
    now = D.now_iso()
    detail = response.pop("event_detail", {"ok": True})
    cur = conn.execute(
        "INSERT INTO event_log(at, op_type, operation_id, detail) VALUES (?, ?, ?, ?)",
        (now, op_type, operation_id, json.dumps(detail, ensure_ascii=False)),
    )
    seq = int(cur.lastrowid)
    response["seq"] = seq
    response["operation_id"] = operation_id
    conn.execute(
        "INSERT INTO write_ops(operation_id, op_type, request_hash, response_json, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            operation_id,
            op_type,
            D.payload_hash(op_type, payload),
            json.dumps(response, ensure_ascii=False),
            now,
        ),
    )
    conn.commit()
    return response


def execute_write(
    conn: sqlite3.Connection,
    *,
    operation_id: str,
    op_type: str,
    payload: dict[str, Any],
    handler: Callable[[sqlite3.Connection], dict[str, Any]],
):
    """在一个 IMMEDIATE 事务内执行写业务，统一处理幂等、回滚与受理序号。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        cached = _idempotent_replay(conn, operation_id, op_type, payload)
        if cached is not None:
            conn.commit()
            return JSONResponse(
                cached,
                headers={
                    "X-Idempotent-Replay": "true",
                    "X-Accept-Seq": str(cached.get("seq", "")),
                },
            )
        result = handler(conn)
        return _record_success(conn, operation_id, op_type, payload, result)
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------------------
# 业务处理函数（在写事务内调用）
# ---------------------------------------------------------------------------

def do_publish(conn: sqlite3.Connection, body: PublishIn) -> dict[str, Any]:
    new_num = D.validate_publish(conn, body)
    now = D.now_iso()
    conn.execute(
        "INSERT INTO versions(version_num, base_version, operator, note, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (new_num, body.base_version, body.operator, body.note, now),
    )

    for e in body.entries:
        eid = e.entrance_id.strip()
        num = e.house_number.strip()
        conn.execute(
            "INSERT INTO version_entries(version_num, entrance_id, house_number) "
            "VALUES (?, ?, ?)",
            (new_num, eid, num),
        )
        # 实体身份登记：新入口首次出现；已存在的在用入口保持身份不变（换号）。
        conn.execute(
            "INSERT INTO entrances(entrance_id, first_version, retired_version) "
            "VALUES (?, ?, NULL) "
            "ON CONFLICT(entrance_id) DO UPDATE SET entrance_id=excluded.entrance_id",
            (eid, new_num),
        )

    for r in body.removals:
        rid = r.entrance_id.strip()
        conn.execute(
            "INSERT INTO version_removals(version_num, entrance_id) VALUES (?, ?)",
            (new_num, rid),
        )
        conn.execute(
            "UPDATE entrances SET retired_version=? WHERE entrance_id=?",
            (new_num, rid),
        )
        successors = list(dict.fromkeys(s.strip() for s in r.successor_ids if s.strip()))
        for sid in successors:
            conn.execute(
                "INSERT INTO succession_edges"
                "(version_num, removed_entrance_id, successor_entrance_id) "
                "VALUES (?, ?, ?)",
                (new_num, rid, sid),
            )

    recompute = D.recompute_cabinet_packages(conn, now)
    # 门牌版联动预约：入口失去唯一去处的未领预约取消并释放；已领取的固定时段保留。
    reservation_invalidations = R.on_version_published(conn, now, new_num)
    return {
        "current_version": new_num,
        "version": S.version_summary(conn, new_num),
        "package_status_recompute": recompute,
        "reservation_invalidations": reservation_invalidations,
        "event_detail": {
            "op": "publish_version",
            "version_num": new_num,
            "base_version": body.base_version,
            "entry_count": len(body.entries),
            "removal_count": len(body.removals),
            "reservation_invalidation_count": len(reservation_invalidations),
        },
    }


def do_intake(conn: sqlite3.Connection, body: IntakeIn) -> dict[str, Any]:
    current = D.latest_version_num(conn)
    if current == 0:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "no_version",
                "message": "尚未发布任何门牌表版本，无法核清纸单门牌，请先发布首版",
            },
        )

    paper = body.paper_number.strip()
    if body.version is not None:
        vrow = conn.execute(
            "SELECT version_num FROM versions WHERE version_num=?", (body.version,)
        ).fetchone()
        if vrow is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "version_not_found",
                    "message": f"纸单注明的版本 {body.version} 不存在",
                },
            )
        matches = conn.execute(
            "SELECT entrance_id, version_num FROM version_entries "
            "WHERE version_num=? AND house_number=?",
            (body.version, paper),
        ).fetchall()
        scope_version = body.version
    else:
        # 查入柜时已发布的各版（<= 当前最新版）；同号在多版出现会保存为多个原入口。
        matches = conn.execute(
            "SELECT entrance_id, version_num FROM version_entries "
            "WHERE house_number=? AND version_num<=? ORDER BY version_num",
            (paper, current),
        ).fetchall()
        scope_version = current

    if conn.execute(
        "SELECT 1 FROM packages WHERE package_no=?", (body.package_no,)
    ).fetchone():
        raise HTTPException(
            status_code=409,
            detail={
                "code": "package_exists",
                "message": f"件号 {body.package_no} 已入柜，不能重复建件",
                "package_no": body.package_no,
            },
        )

    origin_pairs = [(m["entrance_id"], m["version_num"]) for m in matches]
    roots = sorted({eid for eid, _ in origin_pairs})
    res = D.resolve(conn, roots)
    status = D.PKG_READY if res.auto_claimable() else D.PKG_AWAIT
    now = D.now_iso()

    conn.execute(
        "INSERT INTO packages(package_no, paper_number, specified_version, intake_version, "
        "operator, status, anchor_entrance_id, cod_amount_cents, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
        (
            body.package_no,
            paper,
            body.version,
            scope_version,
            body.operator,
            status,
            body.cod_amount_cents,
            now,
            now,
        ),
    )
    for eid, vnum in origin_pairs:
        conn.execute(
            "INSERT OR IGNORE INTO package_origins(package_no, entrance_id, found_version) "
            "VALUES (?, ?, ?)",
            (body.package_no, eid, vnum),
        )

    prow = S.get_package_or_404(conn, body.package_no)
    return {
        "package": S.package_dict(conn, prow),
        "event_detail": {
            "op": "intake_package",
            "package_no": body.package_no,
            "paper_number": paper,
            "scope_version": scope_version,
            "origin_count": len(roots),
            "status": status,
            "cod_amount_cents": body.cod_amount_cents,
        },
    }


def _trace_roots_for_package(conn: sqlite3.Connection, prow: sqlite3.Row) -> list[str]:
    if prow["anchor_entrance_id"]:
        return [prow["anchor_entrance_id"]]
    return [
        r["entrance_id"]
        for r in conn.execute(
            "SELECT DISTINCT entrance_id FROM package_origins WHERE package_no=?",
            (prow["package_no"],),
        ).fetchall()
    ]


def do_confirm(
    conn: sqlite3.Connection, package_no: str, body: ConfirmIn
) -> dict[str, Any]:
    prow = S.get_package_or_404(conn, package_no)
    if prow["status"] != D.PKG_AWAIT:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "package_not_awaiting_confirmation",
                "message": f"件 {package_no} 当前状态为 {prow['status']}，"
                "只有存在多个去处或缺去处、待确认的件才能柜员指定入口",
                "current_status": prow["status"],
            },
        )

    eid = body.entrance_id.strip()
    cur_v = D.latest_version_num(conn)
    vmap = D.version_map(conn, cur_v)
    if eid not in vmap:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "entrance_not_active",
                "message": f"指定入口 {eid} 不在现行第 {cur_v} 版门牌表中",
                "entrance_id": eid,
                "current_version": cur_v,
            },
        )

    res = D.resolve(conn, _trace_roots_for_package(conn, prow))
    candidates = res.destinations
    candidate_view = D.resolution_view(conn, res)

    # 候选完整（无缺口）而只是多于一个：只能在候选中选。
    if res.complete and len(candidates) > 1 and eid not in candidates:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "outside_candidates",
                "message": "候选路径完整且仅为多个去处，柜员只能在列出的候选入口中选择；"
                "若存在链路缺口，才可凭独立确认指定任意在用入口并填写说明。",
                "candidates": candidate_view["destinations"],
                "requested_entrance_id": eid,
                "resolution": candidate_view,
            },
        )

    now = D.now_iso()
    conn.execute(
        "INSERT INTO confirmations(package_no, entrance_id, note, operator, version_num, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (package_no, eid, body.note.strip(), body.operator, cur_v, now),
    )
    conn.execute(
        "UPDATE packages SET anchor_entrance_id=?, status=?, updated_at=? WHERE package_no=?",
        (eid, D.PKG_READY, now, package_no),
    )
    prow = S.get_package_or_404(conn, package_no)
    return {
        "package": S.package_dict(conn, prow),
        "event_detail": {
            "op": "confirm_package",
            "package_no": package_no,
            "entrance_id": eid,
            "candidate_count": len(candidates),
            "complete": res.complete,
        },
    }


def do_claim(
    conn: sqlite3.Connection, package_no: str, body: ClaimIn
) -> dict[str, Any]:
    prow = S.get_package_or_404(conn, package_no)
    # 水损案件扣留闸门：开案后整组件停止领取，只有换签解扣的件才能走到这里。
    I.assert_not_detained(conn, package_no)
    active = conn.execute(
        "SELECT * FROM claims WHERE package_no=? AND status=?",
        (package_no, D.CLAIM_ACTIVE),
    ).fetchone()
    if active is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "package_already_claimed",
                "message": f"件 {package_no} 已有有效领件单 {active['claim_no']} "
                f"（送件员 {active['courier_id']} {active['courier_name']}）；"
                "不能直接派给第二人，请先按原领件单登记实物退回。",
                "active_claim_no": active["claim_no"],
                "courier_id": active["courier_id"],
            },
        )

    # 预约件不能走省略预约安排的旧领件入口：有有效预约（未取消）的件必须
    # 走 /api/reservations/{no}/claim，在固定本人与具体分钟并通过全局复核后发单。
    reserved = conn.execute(
        "SELECT reservation_no, status FROM reservations "
        "WHERE package_no=? AND status IN (?, ?, ?) ORDER BY created_at",
        (package_no, R.RSV_BOOKED, R.RSV_FIXED, R.RSV_SIGNED),
    ).fetchone()
    if reserved is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "package_has_reservation_use_scheduled_claim",
                "message": f"件 {package_no} 有有效预约 {reserved['reservation_no']}"
                f"（{reserved['status']}），不能走旧领件入口；预约件须由送件员选择本人与"
                "计划中的具体上门起始分钟，经全部预约运力复核后通过预约领件接口领取。",
                "reservation_no": reserved["reservation_no"],
                "reservation_status": reserved["status"],
                "scheduled_claim_path": f"/api/reservations/{reserved['reservation_no']}/claim",
            },
        )

    if prow["status"] == D.PKG_SIGNED:
        raise HTTPException(
            status_code=409,
            detail={"code": "package_signed", "message": f"件 {package_no} 已签收，不能再领"},
        )

    res = D.resolve(conn, _trace_roots_for_package(conn, prow))
    if not res.auto_claimable():
        # 发布可能已使在柜件的去处发生变化：顺手把持久化状态校正为待确认。
        if prow["status"] == D.PKG_READY:
            conn.execute(
                "UPDATE packages SET status=?, updated_at=? WHERE package_no=?",
                (D.PKG_AWAIT, D.now_iso(), package_no),
            )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "not_claimable",
                "message": "该件当前不能自动领取：存在多个去处或缺少去处，需柜员先确认",
                "resolution": D.resolution_view(conn, res),
            },
        )

    target = res.unique_destination
    cur_v = D.latest_version_num(conn)
    number = D.version_map(conn, cur_v)[target]
    claim_no = D.new_claim_no()
    now = D.now_iso()
    conn.execute(
        "INSERT INTO claims(claim_no, package_no, courier_id, courier_name, operator, "
        "status, entrance_id, house_number_at_claim, claim_version, claimed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            claim_no,
            package_no,
            body.courier_id.strip(),
            body.courier_name.strip(),
            body.operator,
            D.CLAIM_ACTIVE,
            target,
            number,
            cur_v,
            now,
        ),
    )
    conn.execute(
        "UPDATE packages SET status=?, updated_at=? WHERE package_no=?",
        (D.PKG_HELD, now, package_no),
    )
    crow = S.get_claim_or_404(conn, claim_no)
    return {
        "claim": S.claim_dict(conn, crow),
        "event_detail": {
            "op": "claim_package",
            "claim_no": claim_no,
            "package_no": package_no,
            "courier_id": body.courier_id,
            "entrance_id": target,
            "claim_version": cur_v,
        },
    }


def do_sign(conn: sqlite3.Connection, claim_no: str, body: SignIn) -> dict[str, Any]:
    crow = S.get_claim_or_404(conn, claim_no)
    if crow["status"] == D.CLAIM_SIGNED:
        raise HTTPException(
            status_code=409,
            detail={"code": "claim_already_signed", "message": f"领件单 {claim_no} 已签收"},
        )
    if crow["status"] == D.CLAIM_RETURNED:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "claim_returned",
                "message": f"领件单 {claim_no} 已登记实物退回并失效，不能再签收",
            },
        )

    # 防御性扣留闸门：任何成功签收对应的实物在受理当时必须未被案件扣留。
    I.assert_not_detained(conn, crow["package_no"])

    scanned = body.scanned_entrance_id.strip()
    # 条件 2：扫到的入口必须就是领件时确定的入口（仅换号时入口身份不变）。
    if scanned != crow["entrance_id"]:
        res = D.resolve(conn, [crow["entrance_id"]])
        raise HTTPException(
            status_code=409,
            detail={
                "code": "scan_entrance_mismatch",
                "message": "现场扫到的入口与领件单确定的入口不一致；"
                "旧领件单不能拿去别处签收。若入口已分拆/合并/撤除，"
                "请先按原领件单登记实物退回，再按新去处重新领取。",
                "claim_entrance_id": crow["entrance_id"],
                "scanned_entrance_id": scanned,
                "resolution": D.resolution_view(conn, res),
            },
        )

    # 条件 3：领件入口当前仍是这件唯一可送达的去处（纯换号时仍落在自身）。
    res = D.resolve(conn, [crow["entrance_id"]])
    if not (res.complete and res.unique_destination == crow["entrance_id"]):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "sign_destination_changed",
                "message": "领件时确定的入口已不再是该件当前唯一可送达的去处"
                "（可能已分拆、合并或撤除）；旧单不能签收，请先登记实物退回再重新领取。",
                "claim_entrance_id": crow["entrance_id"],
                "scanned_entrance_id": scanned,
                "resolution": D.resolution_view(conn, res),
                "required_next_step": f"POST /api/claims/{claim_no}/return",
            },
        )

    cur_v = D.latest_version_num(conn)
    current_number = D.version_map(conn, cur_v).get(crow["entrance_id"])
    if current_number is None:  # 理论上被上面的判定排除
        raise HTTPException(
            status_code=409,
            detail={"code": "entrance_not_active", "message": "领件入口已不在现行表中"},
        )

    # 代收现金规则：只登记实收现金，金额为整数分，必须等于入柜固定代收额；
    # 零元件不涉及现金，不得填班次。
    prow = S.get_package_or_404(conn, crow["package_no"])
    cod_amount = int(prow["cod_amount_cents"])
    cash = body.cash_collected_cents
    shift_id = (body.shift_id or "").strip() or None
    if cod_amount > 0:
        if cash is None or shift_id is None:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "cod_cash_or_shift_missing",
                    "message": f"代收件 {crow['package_no']} 固定代收额为 {cod_amount} 分，"
                    "签收时必须填报等额实收现金 cash_collected_cents 并指定领件员本人当前的未结班次",
                    "package_no": crow["package_no"],
                    "cod_amount_cents": cod_amount,
                },
            )
        if cash != cod_amount:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "cod_cash_amount_mismatch",
                    "message": f"实收现金 {cash} 分与该件固定代收额 {cod_amount} 分不一致，"
                    "代收签收须等额；请核对后重报。",
                    "cod_amount_cents": cod_amount,
                    "cash_collected_cents": cash,
                },
            )
        shift = C.require_open_shift_for_courier(conn, shift_id, crow["courier_id"])
    else:
        if cash is not None or shift_id is not None:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "zero_cod_takes_no_cash",
                    "message": "该件代收额为零（零元件照常办理），签收不得填报实收现金或班次",
                    "package_no": crow["package_no"],
                },
            )
        shift = None

    now = D.now_iso()
    seq = C.next_event_seq(conn)
    conn.execute(
        "UPDATE claims SET status=?, sign_scanned_entrance_id=?, sign_version=?, "
        "sign_house_number=?, signed_at=? WHERE claim_no=?",
        (
            D.CLAIM_SIGNED,
            scanned,
            cur_v,
            current_number,
            now,
            claim_no,
        ),
    )
    conn.execute(
        "UPDATE packages SET status=?, updated_at=? WHERE package_no=?",
        (D.PKG_SIGNED, now, crow["package_no"]),
    )

    voucher: dict[str, Any] | None = None
    if cod_amount > 0:
        # 一次有效代收签收恰好产生一张代收凭据；签收失败已在上面拦截，不会走到这里。
        voucher_no = C.new_voucher_no()
        conn.execute(
            "INSERT INTO cod_vouchers(voucher_no, package_no, claim_no, courier_id, "
            "courier_name, shift_id, amount_cents, sign_seq, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                voucher_no,
                crow["package_no"],
                claim_no,
                crow["courier_id"],
                crow["courier_name"],
                shift["shift_id"],
                cod_amount,
                seq,
                now,
            ),
        )
        C.append_ledger(
            conn,
            courier_id=crow["courier_id"],
            voucher_no=voucher_no,
            event_kind=C.LEDGER_VOUCHER,
            ref_no=voucher_no,
            shift_id=shift["shift_id"],
            seq=seq,
            delta_cents=cod_amount,
            now=now,
        )
        vrow = C.get_voucher_or_404(conn, voucher_no)
        voucher = C.voucher_dict(conn, vrow)

    # 预约件签收：把预约置为 signed；所占用的十分钟与固定路线入口继续保留
    # 在当日派程中（固定任务），供本日其他预约继续安排。
    reservation = R.on_claim_signed(conn, claim_no, now)

    crow = S.get_claim_or_404(conn, claim_no)
    return {
        "claim": S.claim_dict(conn, crow),
        "cod_voucher": voucher,
        "reservation": reservation,
        "event_detail": {
            "op": "sign_claim",
            "claim_no": claim_no,
            "package_no": crow["package_no"],
            "scanned_entrance_id": scanned,
            "sign_version": cur_v,
            "sign_house_number": current_number,
            "cod_amount_cents": cod_amount,
            "voucher_no": None if voucher is None else voucher["voucher_no"],
            "shift_id": None if shift is None else shift["shift_id"],
            "reservation_no": None if reservation is None else reservation["reservation_no"],
        },
    }


def do_return(conn: sqlite3.Connection, claim_no: str, body: ReturnIn) -> dict[str, Any]:
    crow = S.get_claim_or_404(conn, claim_no)
    if crow["status"] == D.CLAIM_SIGNED:
        raise HTTPException(
            status_code=409,
            detail={"code": "claim_already_signed", "message": "已签收的领件单不能登记退回"},
        )
    if crow["status"] == D.CLAIM_RETURNED:
        raise HTTPException(
            status_code=409,
            detail={"code": "claim_already_returned", "message": f"领件单 {claim_no} 已登记退回"},
        )

    now = D.now_iso()
    reason = (body.reason or "").strip() or "送件员按原领件单登记实物退回"
    conn.execute(
        "UPDATE claims SET status=?, return_reason=?, returned_at=? WHERE claim_no=?",
        (D.CLAIM_RETURNED, reason, now, claim_no),
    )
    # 退回后以原领件单确定的入口为新追查起点，沿历次接替找新去处。
    conn.execute(
        "UPDATE packages SET anchor_entrance_id=?, updated_at=? WHERE package_no=?",
        (crow["entrance_id"], now, crow["package_no"]),
    )
    res = D.resolve(conn, [crow["entrance_id"]])
    new_status = D.PKG_READY if res.auto_claimable() else D.PKG_AWAIT
    conn.execute(
        "UPDATE packages SET status=?, updated_at=? WHERE package_no=?",
        (new_status, now, crow["package_no"]),
    )

    # 若该领件单来自预约固定领取：解除固定安排并取消预约、释放当日占用。
    reservation = R.on_claim_returned(conn, claim_no, reason, now)

    crow = S.get_claim_or_404(conn, claim_no)
    prow = S.get_package_or_404(conn, crow["package_no"])
    return {
        "claim": S.claim_dict(conn, crow),
        "package": S.package_dict(conn, prow),
        "reservation": reservation,
        "event_detail": {
            "op": "return_claim",
            "claim_no": claim_no,
            "package_no": crow["package_no"],
            "new_status": new_status,
            "destinations": res.destinations,
            "reservation_no": None if reservation is None else reservation["reservation_no"],
            "reservation_cancelled": reservation is not None
            and reservation["status"] == R.RSV_CANCELLED,
        },
    }


# ---------------------------------------------------------------------------
# 代收现金：班次、缴款、冲正、封账
# ---------------------------------------------------------------------------

def do_shift_open(conn: sqlite3.Connection, body: ShiftOpenIn) -> dict[str, Any]:
    courier_id = body.courier_id.strip()
    courier_name = body.courier_name.strip()
    existing = C.get_open_shift(conn, courier_id)
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "shift_already_open",
                "message": f"送件员 {courier_id} 已有未结班次 {existing['shift_id']}，"
                "同一送件员同一时刻只能有一个未结班次；请先封账再开新班。",
                "courier_id": courier_id,
                "open_shift_id": existing["shift_id"],
            },
        )
    shift_id = C.new_shift_id()
    now = D.now_iso()
    seq = C.next_event_seq(conn)
    conn.execute(
        "INSERT INTO shifts(shift_id, courier_id, courier_name, operator, status, "
        "opened_at, sealed_at, bill_snapshot_json) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)",
        (shift_id, courier_id, courier_name, body.operator, C.SHIFT_OPEN, now),
    )
    # 开班边界（零增量流水）：标定接手时刻，供交班单计算「接手欠款」。
    C.append_ledger(
        conn,
        courier_id=courier_id,
        voucher_no="-",
        event_kind=C.LEDGER_SHIFT_BOUNDARY,
        ref_no=shift_id,
        shift_id=shift_id,
        seq=seq,
        delta_cents=0,
        now=now,
    )
    srow = C.get_shift_or_404(conn, shift_id)
    return {
        "shift": C.shift_dict(conn, srow),
        "event_detail": {
            "op": "open_shift",
            "shift_id": shift_id,
            "courier_id": courier_id,
        },
    }


def do_payment(conn: sqlite3.Connection, body: PaymentIn) -> dict[str, Any]:
    shift_id = body.shift_id.strip()
    # 先按班次确定送件员（班次必须未结）；明细中的凭据必须属于同一送件员。
    shift = C.get_shift_or_404(conn, shift_id)
    if shift["status"] != C.SHIFT_OPEN:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "shift_not_open",
                "message": f"班次 {shift_id} 已封账，不能再登记缴款",
                "shift_id": shift_id,
            },
        )
    courier_id = shift["courier_id"]

    # 明细校验：凭据不重复、金额为正、属于同一送件员、不超缴。
    seen: set[str] = set()
    allocations: list[tuple[sqlite3.Row, int]] = []
    for item in body.items:
        vno = item.voucher_no.strip()
        if vno in seen:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "duplicate_voucher_in_payment",
                    "message": f"同一笔缴款里凭据 {vno} 出现了多次，请合并为一条明细",
                    "voucher_no": vno,
                },
            )
        seen.add(vno)
        if item.amount_cents <= 0:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "non_positive_allocation",
                    "message": "每条核销金额必须是正数",
                    "voucher_no": vno,
                    "amount_cents": item.amount_cents,
                },
            )
        vrow = C.get_voucher_or_404(conn, vno)
        if vrow["courier_id"] != courier_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "voucher_courier_mismatch",
                    "message": f"凭据 {vno} 属于送件员 {vrow['courier_id']}，"
                    f"不能在送件员 {courier_id} 的班次 {shift_id} 中核销",
                    "voucher_no": vno,
                    "voucher_courier_id": vrow["courier_id"],
                    "shift_courier_id": courier_id,
                },
            )
        outstanding = C.voucher_outstanding_at(conn, vno)
        if item.amount_cents > outstanding:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "voucher_overpayment",
                    "message": f"凭据 {vno} 当前欠款 {outstanding} 分，"
                    f"本次分配 {item.amount_cents} 分构成超缴，任一凭据都不能超缴",
                    "voucher_no": vno,
                    "outstanding_cents": outstanding,
                    "requested_cents": item.amount_cents,
                },
            )
        allocations.append((vrow, item.amount_cents))

    allocated = sum(amt for _, amt in allocations)
    if allocated != body.total_cents:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "payment_total_mismatch",
                "message": f"核销明细总和 {allocated} 分不等于实收总额 {body.total_cents} 分；"
                "缴款只登记实收现金，分配金额总和必须与实收一致。",
                "total_cents": body.total_cents,
                "allocated_cents": allocated,
            },
        )

    now = D.now_iso()
    seq = C.next_event_seq(conn)
    payment_no = C.new_payment_no()
    conn.execute(
        "INSERT INTO cod_payments(payment_no, courier_id, courier_name, shift_id, "
        "total_cents, operator, pay_seq, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            payment_no,
            courier_id,
            shift["courier_name"],
            shift_id,
            body.total_cents,
            body.operator,
            seq,
            now,
        ),
    )
    for vrow, amt in allocations:
        conn.execute(
            "INSERT INTO cod_payment_items(payment_no, voucher_no, amount_cents) "
            "VALUES (?, ?, ?)",
            (payment_no, vrow["voucher_no"], amt),
        )
        C.append_ledger(
            conn,
            courier_id=courier_id,
            voucher_no=vrow["voucher_no"],
            event_kind=C.LEDGER_PAYMENT,
            ref_no=payment_no,
            shift_id=shift_id,
            seq=seq,
            delta_cents=-amt,
            now=now,
        )

    srow = C.get_shift_or_404(conn, shift_id)
    return {
        "payment": C._payment_detail(conn, C.get_payment_or_404(conn, payment_no)),
        "bill_checksum": C.build_live_bill(conn, srow)["bill_checksum"],
        "event_detail": {
            "op": "register_cod_payment",
            "payment_no": payment_no,
            "shift_id": shift_id,
            "courier_id": courier_id,
            "total_cents": body.total_cents,
            "voucher_count": len(allocations),
        },
    }


def do_reversal(conn: sqlite3.Connection, body: ReversalIn) -> dict[str, Any]:
    shift_id = body.shift_id.strip()
    shift = C.get_shift_or_404(conn, shift_id)
    if shift["status"] != C.SHIFT_OPEN:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "shift_not_open",
                "message": f"班次 {shift_id} 已封账，不能再办理冲正",
                "shift_id": shift_id,
            },
        )
    payment = C.get_payment_or_404(conn, body.payment_no.strip())
    if payment["courier_id"] != shift["courier_id"]:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "reversal_courier_mismatch",
                "message": f"缴款 {payment['payment_no']} 属于送件员 {payment['courier_id']}，"
                f"不能在送件员 {shift['courier_id']} 的班次中冲正",
                "payment_no": payment["payment_no"],
                "payment_courier_id": payment["courier_id"],
                "shift_courier_id": shift["courier_id"],
            },
        )
    already = conn.execute(
        "SELECT reversal_no FROM cod_reversals WHERE payment_no=?",
        (payment["payment_no"],),
    ).fetchone()
    if already is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "payment_already_reversed",
                "message": f"缴款 {payment['payment_no']} 已由冲正 {already['reversal_no']} "
                "全笔冲正过，每笔缴款只能冲正一次",
                "payment_no": payment["payment_no"],
                "reversal_no": already["reversal_no"],
            },
        )

    items = conn.execute(
        "SELECT voucher_no, amount_cents FROM cod_payment_items "
        "WHERE payment_no=? ORDER BY id",
        (payment["payment_no"],),
    ).fetchall()

    now = D.now_iso()
    seq = C.next_event_seq(conn)
    reversal_no = C.new_reversal_no()
    conn.execute(
        "INSERT INTO cod_reversals(reversal_no, payment_no, courier_id, shift_id, reason, "
        "operator, reversal_seq, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            reversal_no,
            payment["payment_no"],
            shift["courier_id"],
            shift_id,
            body.reason.strip(),
            body.operator,
            seq,
            now,
        ),
    )
    # 按原明细恢复各件欠款（冲正流水与被冲正缴款的核销额一一对应）。
    for it in items:
        C.append_ledger(
            conn,
            courier_id=shift["courier_id"],
            voucher_no=it["voucher_no"],
            event_kind=C.LEDGER_REVERSAL,
            ref_no=reversal_no,
            shift_id=shift_id,
            seq=seq,
            delta_cents=int(it["amount_cents"]),
            now=now,
        )

    rrow = conn.execute(
        "SELECT * FROM cod_reversals WHERE reversal_no=?", (reversal_no,)
    ).fetchone()
    srow = C.get_shift_or_404(conn, shift_id)
    return {
        "reversal": C._reversal_detail(conn, rrow),
        "bill_checksum": C.build_live_bill(conn, srow)["bill_checksum"],
        "event_detail": {
            "op": "reverse_cod_payment",
            "reversal_no": reversal_no,
            "payment_no": payment["payment_no"],
            "original_payment_shift_id": payment["shift_id"],
            "shift_id": shift_id,
            "courier_id": shift["courier_id"],
            "reversed_total_cents": payment["total_cents"],
            "reason": body.reason.strip(),
        },
    }


def do_seal_shift(conn: sqlite3.Connection, shift_id: str, body: ShiftSealIn) -> dict[str, Any]:
    shift = C.get_shift_or_404(conn, shift_id)
    if shift["status"] != C.SHIFT_OPEN:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "shift_not_open",
                "message": f"班次 {shift_id} 已封账，不能重复封账",
                "shift_id": shift_id,
                "status": shift["status"],
            },
        )

    # 乐观核对：柜员必须拿着刚核对过的账单校验值来封账；期间若该班新增代收、
    # 缴款或冲正，校验值会变化 -> 拒绝并返回最新账单要求重新核对。
    live_bill = C.build_live_bill(conn, shift)
    if live_bill["bill_checksum"] != body.expected_bill_checksum.strip():
        raise HTTPException(
            status_code=409,
            detail={
                "code": "shift_bill_changed_recheck_required",
                "message": "班次账单自上次核对后又发生了代收、缴款或冲正，"
                "请按返回的最新账单重新核对后再封账。",
                "shift_id": shift_id,
                "expected_bill_checksum": body.expected_bill_checksum,
                "latest_bill": live_bill,
            },
        )

    now = D.now_iso()
    sealed_bill = dict(live_bill)
    sealed_bill["status"] = C.SHIFT_SEALED
    sealed_bill["sealed_at"] = now
    snapshot = json.dumps(sealed_bill, ensure_ascii=False)
    conn.execute(
        "UPDATE shifts SET status=?, sealed_at=?, bill_snapshot_json=? WHERE shift_id=?",
        (C.SHIFT_SEALED, now, snapshot, shift_id),
    )
    srow = C.get_shift_or_404(conn, shift_id)
    return {
        "shift": C.shift_dict(conn, srow),
        "event_detail": {
            "op": "seal_shift",
            "shift_id": shift_id,
            "courier_id": shift["courier_id"],
            "outgoing_debt_cents": sealed_bill["totals"]["outgoing_debt_cents"],
            "bill_checksum": sealed_bill["bill_checksum"],
        },
    }


# ---------------------------------------------------------------------------
# 查询路由
# ---------------------------------------------------------------------------

@app.get("/health", tags=["meta"])
def health(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "street-address-delivery",
        "db": str(db.db_path()),
        "current_version": D.latest_version_num(conn),
        "time": D.now_iso(),
    }


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "street-address-delivery",
        "docs": "/docs",
        "health": "/health",
        "overview": "/api/overview",
        "guide": "见 README.md（HTTP 调用说明与可复跑示例）",
    }


@app.get("/api/overview", tags=["query"])
def overview(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    return S.overview(conn)


@app.get("/api/events", tags=["query"])
def list_events(
    limit: int = Query(default=100, ge=1, le=1000),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    return {"events": S.event_list(conn, limit)}


@app.get("/api/versions", tags=["versions"])
def list_versions(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    nums = [
        r["version_num"]
        for r in conn.execute("SELECT version_num FROM versions ORDER BY version_num").fetchall()
    ]
    return {"versions": [S.version_summary(conn, n) for n in nums]}


@app.get("/api/versions/current", tags=["versions"])
def current_version(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    v = D.latest_version_num(conn)
    if v == 0:
        raise HTTPException(
            status_code=404,
            detail={"code": "no_version", "message": "尚未发布任何门牌表版本"},
        )
    return S.version_summary(conn, v)


@app.get("/api/versions/{version_num}", tags=["versions"])
def get_version(
    version_num: int, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    detail = S.version_summary(conn, version_num)
    if detail is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "version_not_found", "message": f"门牌表版本 {version_num} 不存在"},
        )
    return detail


@app.get("/api/packages", tags=["packages"])
def list_packages(
    status: str | None = Query(default=None),
    courier_id: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    sql = "SELECT * FROM packages WHERE 1=1"
    params: list[Any] = []
    if status:
        if status not in {D.PKG_AWAIT, D.PKG_READY, D.PKG_HELD, D.PKG_SIGNED}:
            raise HTTPException(
                status_code=422,
                detail={"code": "bad_status", "message": f"未知状态 {status}"},
            )
        sql += " AND status=?"
        params.append(status)
    if courier_id:
        sql += (
            " AND EXISTS (SELECT 1 FROM claims c WHERE c.package_no=packages.package_no "
            "AND c.courier_id=?)"
        )
        params.append(courier_id)
    sql += " ORDER BY created_at, package_no"
    rows = conn.execute(sql, params).fetchall()
    return {"packages": [S.package_dict(conn, r) for r in rows]}


@app.get("/api/packages/{package_no}", tags=["packages"])
def get_package(
    package_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    row = S.get_package_or_404(conn, package_no)
    return S.package_dict(conn, row)


@app.get("/api/claims/{claim_no}", tags=["claims"])
def get_claim(
    claim_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    row = S.get_claim_or_404(conn, claim_no)
    return S.claim_dict(conn, row)


# ---------------------------------------------------------------------------
# 预约承诺与派件安排查询路由
# ---------------------------------------------------------------------------

@app.get("/api/service-days", tags=["reservations"])
def list_service_days_route(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    return {"service_days": R.list_service_days(conn)}


@app.get("/api/service-days/{service_date}", tags=["reservations"])
def get_service_day_route(
    service_date: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    """服务日配置（出勤日程、有向路程、冻结状态、预约计数）+ 当前可行派程。"""
    view = R.config_view(conn, service_date)
    plan = R.day_plan(conn, service_date)
    view["plan"] = plan["plan"]
    return view


@app.get("/api/service-days/{service_date}/plan", tags=["reservations"])
def get_service_day_plan_route(
    service_date: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    """柜员查询具体可行的派送计划：每人各件顺序与上门起止分钟。"""
    return R.day_plan(conn, service_date)


@app.get("/api/reservations", tags=["reservations"])
def list_reservations_route(
    service_date: str | None = Query(default=None),
    package_no: str | None = Query(default=None),
    status: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    sql = "SELECT * FROM reservations WHERE 1=1"
    params: list[Any] = []
    if service_date:
        R.validate_service_date(service_date)
        sql += " AND service_date=?"
        params.append(service_date.strip())
    if package_no:
        sql += " AND package_no=?"
        params.append(package_no.strip())
    if status:
        if status not in {R.RSV_BOOKED, R.RSV_FIXED, R.RSV_SIGNED, R.RSV_CANCELLED}:
            raise HTTPException(
                status_code=422,
                detail={"code": "bad_reservation_status", "message": f"未知预约状态 {status}"},
            )
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY created_at, reservation_no"
    rows = conn.execute(sql, params).fetchall()
    return {"reservations": [R.reservation_dict(conn, r) for r in rows]}


@app.get("/api/reservations/{reservation_no}", tags=["reservations"])
def get_reservation_route(
    reservation_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    row = R.get_reservation_or_404(conn, reservation_no)
    return R.reservation_dict(conn, row)


# ---------------------------------------------------------------------------
# 代收现金查询路由
# ---------------------------------------------------------------------------

@app.get("/api/cod/overview", tags=["cod"])
def cod_overview_route(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    """代收总览：未结/已封班次清单 + 各送件员凭据数与当前欠款。"""
    return C.cod_overview(conn)


@app.get("/api/cod/shifts", tags=["cod"])
def list_shifts(
    status: str | None = Query(default=None),
    courier_id: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    if status is not None and status not in {C.SHIFT_OPEN, C.SHIFT_SEALED}:
        raise HTTPException(
            status_code=422,
            detail={"code": "bad_shift_status", "message": f"未知班次状态 {status}"},
        )
    sql = "SELECT * FROM shifts WHERE 1=1"
    params: list[Any] = []
    if status:
        sql += " AND status=?"
        params.append(status)
    if courier_id:
        sql += " AND courier_id=?"
        params.append(courier_id)
    sql += " ORDER BY opened_at, shift_id"
    rows = conn.execute(sql, params).fetchall()
    return {"shifts": [C.shift_summary(r) for r in rows]}


@app.get("/api/cod/shifts/open", tags=["cod"])
def list_open_shifts(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM shifts WHERE status=? ORDER BY opened_at, shift_id",
        (C.SHIFT_OPEN,),
    ).fetchall()
    return {"shifts": [C.shift_summary(r) for r in rows]}


@app.get("/api/cod/shifts/{shift_id}", tags=["cod"])
def get_shift_route(
    shift_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    """班次详情：未结班返回实时账单（带最新校验值）；已封班返回冻结交班单。"""
    row = C.get_shift_or_404(conn, shift_id)
    return C.shift_dict(conn, row)


@app.get("/api/cod/couriers/{courier_id}/account", tags=["cod"])
def courier_account_route(
    courier_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    """现账：该送件员每张凭据现在还欠多少，以及冲正发生在哪班。"""
    return C.courier_account(conn, courier_id)


@app.get("/api/cod/vouchers", tags=["cod"])
def list_vouchers(
    courier_id: str | None = Query(default=None),
    outstanding_only: bool = Query(default=False),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    sql = "SELECT * FROM cod_vouchers WHERE 1=1"
    params: list[Any] = []
    if courier_id:
        sql += " AND courier_id=?"
        params.append(courier_id)
    sql += " ORDER BY sign_seq, voucher_no"
    rows = conn.execute(sql, params).fetchall()
    vouchers = [C.voucher_dict(conn, r) for r in rows]
    if outstanding_only:
        vouchers = [v for v in vouchers if v["outstanding_cents"] > 0]
    return {"vouchers": vouchers}


@app.get("/api/cod/vouchers/{voucher_no}", tags=["cod"])
def get_voucher_route(
    voucher_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    row = C.get_voucher_or_404(conn, voucher_no)
    return C.voucher_dict(conn, row)


@app.get("/api/cod/payments/{payment_no}", tags=["cod"])
def get_payment_route(
    payment_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    row = C.get_payment_or_404(conn, payment_no)
    return C._payment_detail(conn, row)


# ---------------------------------------------------------------------------
# 写路由（显式签名，FastAPI 正常注入 body / 路径参数 / 连接）
# ---------------------------------------------------------------------------

@app.post("/api/versions", tags=["versions"])
def post_publish(
    body: PublishIn, conn: sqlite3.Connection = Depends(get_conn)
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="publish_version",
        payload=body.model_dump(),
        handler=lambda c: do_publish(c, body),
    )


@app.post("/api/packages", tags=["packages"])
def post_intake(
    body: IntakeIn, conn: sqlite3.Connection = Depends(get_conn)
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="intake_package",
        payload=body.model_dump(),
        handler=lambda c: do_intake(c, body),
    )


@app.post("/api/packages/{package_no}/confirm", tags=["packages"])
def post_confirm(
    package_no: str,
    body: ConfirmIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="confirm_package",
        payload=body.model_dump(),
        handler=lambda c: do_confirm(c, package_no, body),
    )


@app.post("/api/packages/{package_no}/claim", tags=["claims"])
def post_claim(
    package_no: str,
    body: ClaimIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="claim_package",
        payload=body.model_dump(),
        handler=lambda c: do_claim(c, package_no, body),
    )


@app.post("/api/claims/{claim_no}/sign", tags=["claims"])
def post_sign(
    claim_no: str,
    body: SignIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="sign_claim",
        payload=body.model_dump(),
        handler=lambda c: do_sign(c, claim_no, body),
    )


@app.post("/api/claims/{claim_no}/return", tags=["claims"])
def post_return(
    claim_no: str,
    body: ReturnIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="return_claim",
        payload=body.model_dump(),
        handler=lambda c: do_return(c, claim_no, body),
    )


# ---------------------------------------------------------------------------
# 预约承诺与派件安排写路由（同样走 operation_id 幂等与 IMMEDIATE 串行受理）
# ---------------------------------------------------------------------------

@app.post("/api/service-days/{service_date}/config", tags=["reservations"])
def post_service_config(
    service_date: str,
    body: ServiceConfigIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="save_service_config",
        payload={"service_date": service_date, **body.model_dump()},
        handler=lambda c: R.save_config(c, service_date, body),
    )


@app.post("/api/reservations", tags=["reservations"])
def post_reservation(
    body: ReservationCreateIn, conn: sqlite3.Connection = Depends(get_conn)
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="create_reservation",
        payload=body.model_dump(),
        handler=lambda c: R.create_reservation(c, body),
    )


@app.post("/api/reservations/{reservation_no}/cancel", tags=["reservations"])
def post_reservation_cancel(
    reservation_no: str,
    body: ReservationCancelIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="cancel_reservation",
        payload={"reservation_no": reservation_no, **body.model_dump()},
        handler=lambda c: R.cancel_reservation(c, reservation_no, body),
    )


@app.post("/api/reservations/{reservation_no}/claim", tags=["reservations"])
def post_reservation_claim(
    reservation_no: str,
    body: ReservationClaimIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="claim_reservation",
        payload={"reservation_no": reservation_no, **body.model_dump()},
        handler=lambda c: R.claim_reservation(c, reservation_no, body),
    )


# ---------------------------------------------------------------------------
# 代收现金写路由（同样沿用 operation_id 重送约定与 IMMEDIATE 串行受理）
# ---------------------------------------------------------------------------

@app.post("/api/cod/shifts", tags=["cod"])
def post_shift_open(
    body: ShiftOpenIn, conn: sqlite3.Connection = Depends(get_conn)
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="open_shift",
        payload=body.model_dump(),
        handler=lambda c: do_shift_open(c, body),
    )


@app.post("/api/cod/payments", tags=["cod"])
def post_payment(
    body: PaymentIn, conn: sqlite3.Connection = Depends(get_conn)
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="register_cod_payment",
        payload=body.model_dump(),
        handler=lambda c: do_payment(c, body),
    )


@app.post("/api/cod/reversals", tags=["cod"])
def post_reversal(
    body: ReversalIn, conn: sqlite3.Connection = Depends(get_conn)
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="reverse_cod_payment",
        payload=body.model_dump(),
        handler=lambda c: do_reversal(c, body),
    )


@app.post("/api/cod/shifts/{shift_id}/seal", tags=["cod"])
def post_shift_seal(
    shift_id: str,
    body: ShiftSealIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="seal_shift",
        payload={"shift_id": shift_id, **body.model_dump()},
        handler=lambda c: do_seal_shift(c, shift_id, body),
    )


# ---------------------------------------------------------------------------
# 面单水损事故：开案 / 候选更正 / 换签 / 案件与按件扣留查询
# ---------------------------------------------------------------------------

@app.get("/api/incidents", tags=["incidents"])
def list_incidents_route(
    package_no: str | None = Query(default=None),
    status: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    """案件列表；可按件号（该案全集含此件）或状态 active/completed 过滤。"""
    return {"incidents": I.list_incidents(conn, package_no=package_no, status=status)}


@app.get("/api/incidents/{incident_no}", tags=["incidents"])
def get_incident_route(
    incident_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    """案件详情：每组临签的当前候选与「可出现在完整对应中」的件号、
    强制配对、候选更正留痕、已完成换签、开案取消的预约与审计序列。"""
    inc = I.get_incident_or_404(conn, incident_no)
    return I.incident_dict(conn, inc)


@app.get("/api/packages/{package_no}/detention", tags=["incidents"])
def get_package_detention_route(
    package_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    """按件查当前是否扣留、对应案件，以及该件参与过的全部案件组内位置。"""
    S.get_package_or_404(conn, package_no)
    return I.package_incident_view(conn, package_no)


@app.post("/api/incidents", tags=["incidents"])
def post_open_incident(
    body: IncidentOpenIn, conn: sqlite3.Connection = Depends(get_conn)
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="open_incident",
        payload=body.model_dump(),
        handler=lambda c: I.open_incident(c, body),
    )


@app.post("/api/incidents/{incident_no}/candidate-corrections", tags=["incidents"])
def post_correct_candidates(
    incident_no: str,
    body: CandidateCorrectionIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="correct_incident_candidates",
        payload={"incident_no": incident_no, **body.model_dump()},
        handler=lambda c: I.correct_candidates(c, incident_no, body),
    )


@app.post("/api/incidents/{incident_no}/swaps", tags=["incidents"])
def post_swap_tag(
    incident_no: str,
    body: TagSwapIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return execute_write(
        conn,
        operation_id=body.operation_id,
        op_type="swap_incident_tag",
        payload={"incident_no": incident_no, **body.model_dump()},
        handler=lambda c: I.swap_tag(c, incident_no, body),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=False)
