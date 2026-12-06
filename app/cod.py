"""代收现金（货到付款）交班结账领域逻辑。

账本模型
--------
每张代收凭据（``cod_vouchers``）在 ``cod_ledger`` 上维护逐件流水：

* ``voucher`` 事件：签收发生，``delta = +代收额``（欠款产生）；
* ``payment`` 事件：缴款核销，``delta = -本次核销额``；
* ``reversal`` 事件：冲正恢复，``delta = +按原明细恢复额``。

因此：

* 凭据当前欠款 = 代收额 + 该凭据全部流水 delta 之和（恒满足 ``0 <= 欠款 <= 代收额``）；
* 某班次的**接手欠款** = 该班第一个现金事件受理序号之前，该送件员每张凭据的欠款；
* 某班次**交出去的欠款** = 封账时刻（``as_of_seq``）每张凭据的当前欠款。

交班单在封账时整体冻结为 JSON 快照：之后即使原缴款在更晚的班次被冲正，
封存的交班单仍显示当时的账；现账查询则额外标注冲正发生在哪班、各凭据还欠多少。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from typing import Any

from . import domain as D

# 班次状态
SHIFT_OPEN = "open"
SHIFT_SEALED = "sealed"

# 账本事件类型
LEDGER_VOUCHER = "voucher"
LEDGER_PAYMENT = "payment"
LEDGER_REVERSAL = "reversal"
# 开班边界：零增量流水，标定「接手时刻」；某班接手欠款 = 该边界 seq 之前的欠款。
LEDGER_SHIFT_BOUNDARY = "shift_boundary"


def new_shift_id() -> str:
    return "SHF-" + uuid.uuid4().hex[:12].upper()


def new_voucher_no() -> str:
    return "VCH-" + uuid.uuid4().hex[:12].upper()


def new_payment_no() -> str:
    return "PAY-" + uuid.uuid4().hex[:12].upper()


def new_reversal_no() -> str:
    return "REV-" + uuid.uuid4().hex[:12].upper()


def next_event_seq(conn: sqlite3.Connection) -> int:
    """预读下一个受理序号（仅在已取得 BEGIN IMMEDIATE 写锁的事务内调用）。"""
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM event_log").fetchone()
    return int(row["n"])


# ---------------------------------------------------------------------------
# 班次 / 凭据 / 缴款 查询
# ---------------------------------------------------------------------------

def get_shift_or_404(conn: sqlite3.Connection, shift_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM shifts WHERE shift_id=?", (shift_id,)).fetchone()
    if row is None:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=404,
            detail={"code": "shift_not_found", "message": f"班次 {shift_id} 不存在"},
        )
    return row


def get_open_shift(conn: sqlite3.Connection, courier_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM shifts WHERE courier_id=? AND status=?",
        (courier_id, SHIFT_OPEN),
    ).fetchone()


def require_open_shift_for_courier(
    conn: sqlite3.Connection, shift_id: str, courier_id: str
) -> sqlite3.Row:
    """取指定班次并校验：存在、未封账、且属于该送件员。失败抛 409。"""
    from fastapi import HTTPException

    row = get_shift_or_404(conn, shift_id)
    if row["status"] != SHIFT_OPEN:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "shift_not_open",
                "message": f"班次 {shift_id} 已封账，不能再登记代收、缴款或冲正",
                "shift_id": shift_id,
                "status": row["status"],
            },
        )
    if row["courier_id"] != courier_id:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "shift_courier_mismatch",
                "message": f"班次 {shift_id} 属于送件员 {row['courier_id']}，"
                f"不能用于送件员 {courier_id} 的现金业务",
                "shift_id": shift_id,
                "shift_courier_id": row["courier_id"],
                "requested_courier_id": courier_id,
            },
        )
    return row


def get_voucher_or_404(conn: sqlite3.Connection, voucher_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM cod_vouchers WHERE voucher_no=?", (voucher_no,)
    ).fetchone()
    if row is None:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=404,
            detail={"code": "voucher_not_found", "message": f"代收凭据 {voucher_no} 不存在"},
        )
    return row


def get_payment_or_404(conn: sqlite3.Connection, payment_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM cod_payments WHERE payment_no=?", (payment_no,)
    ).fetchone()
    if row is None:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=404,
            detail={"code": "payment_not_found", "message": f"缴款 {payment_no} 不存在"},
        )
    return row


# ---------------------------------------------------------------------------
# 流水账本与欠款
# ---------------------------------------------------------------------------

def voucher_outstanding_at(
    conn: sqlite3.Connection, voucher_no: str, as_of_seq: int | None = None
) -> int:
    """某凭据在指定受理序号（默认当前）的欠款（整数分）。

    欠款完全等于流水账本之和：voucher 事件 +代收额、payment 事件 -核销额、
    reversal 事件 +恢复额。凭据尚未产生（``as_of_seq`` 早于签收）时无流水，欠款为 0。
    """
    exists = conn.execute(
        "SELECT 1 FROM cod_vouchers WHERE voucher_no=?", (voucher_no,)
    ).fetchone()
    if exists is None:
        return 0
    if as_of_seq is None:
        drow = conn.execute(
            "SELECT COALESCE(SUM(delta_cents), 0) AS d FROM cod_ledger WHERE voucher_no=?",
            (voucher_no,),
        ).fetchone()
    else:
        drow = conn.execute(
            "SELECT COALESCE(SUM(delta_cents), 0) AS d FROM cod_ledger "
            "WHERE voucher_no=? AND seq<=?",
            (voucher_no, as_of_seq),
        ).fetchone()
    return int(drow["d"])


def courier_voucher_rows(conn: sqlite3.Connection, courier_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM cod_vouchers WHERE courier_id=? ORDER BY sign_seq, voucher_no",
        (courier_id,),
    ).fetchall()


def courier_cash_seq_bounds(conn: sqlite3.Connection, courier_id: str) -> tuple[int | None, int | None]:
    """该送件员全部现金事件的 (最小 seq, 最大 seq)；没有任何事件时为 (None, None)。"""
    row = conn.execute(
        "SELECT MIN(seq) AS lo, MAX(seq) AS hi FROM cod_ledger WHERE courier_id=?",
        (courier_id,),
    ).fetchone()
    lo = row["lo"]
    hi = row["hi"]
    return (int(lo) if lo is not None else None, int(hi) if hi is not None else None)


def append_ledger(
    conn: sqlite3.Connection,
    *,
    courier_id: str,
    voucher_no: str,
    event_kind: str,
    ref_no: str,
    shift_id: str,
    seq: int,
    delta_cents: int,
    now: str,
) -> None:
    conn.execute(
        "INSERT INTO cod_ledger(courier_id, voucher_no, event_kind, ref_no, shift_id, seq, "
        "delta_cents, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (courier_id, voucher_no, event_kind, ref_no, shift_id, seq, delta_cents, now),
    )


# ---------------------------------------------------------------------------
# 交班单（未结班次 = 实时构建；已封班次 = 读取冻结快照）
# ---------------------------------------------------------------------------

def _voucher_brief(v: sqlite3.Row) -> dict[str, Any]:
    return {
        "voucher_no": v["voucher_no"],
        "package_no": v["package_no"],
        "claim_no": v["claim_no"],
        "courier_id": v["courier_id"],
        "courier_name": v["courier_name"],
        "shift_id": v["shift_id"],
        "amount_cents": v["amount_cents"],
        "sign_seq": v["sign_seq"],
        "created_at": v["created_at"],
    }


def _payment_detail(conn: sqlite3.Connection, p: sqlite3.Row) -> dict[str, Any]:
    items = conn.execute(
        "SELECT voucher_no, amount_cents FROM cod_payment_items "
        "WHERE payment_no=? ORDER BY id",
        (p["payment_no"],),
    ).fetchall()
    rev = conn.execute(
        "SELECT reversal_no, shift_id, reason, reversal_seq, created_at "
        "FROM cod_reversals WHERE payment_no=?",
        (p["payment_no"],),
    ).fetchone()
    return {
        "payment_no": p["payment_no"],
        "shift_id": p["shift_id"],
        "total_cents": p["total_cents"],
        "operator": p["operator"],
        "pay_seq": p["pay_seq"],
        "created_at": p["created_at"],
        "items": [{"voucher_no": r["voucher_no"], "amount_cents": r["amount_cents"]} for r in items],
        "reversal": None
        if rev is None
        else {
            "reversal_no": rev["reversal_no"],
            "shift_id": rev["shift_id"],
            "reason": rev["reason"],
            "reversal_seq": rev["reversal_seq"],
            "created_at": rev["created_at"],
        },
    }


def _reversal_detail(conn: sqlite3.Connection, r: sqlite3.Row) -> dict[str, Any]:
    p = conn.execute(
        "SELECT payment_no, shift_id, total_cents FROM cod_payments WHERE payment_no=?",
        (r["payment_no"],),
    ).fetchone()
    items = conn.execute(
        "SELECT voucher_no, amount_cents FROM cod_payment_items "
        "WHERE payment_no=? ORDER BY id",
        (r["payment_no"],),
    ).fetchall()
    return {
        "reversal_no": r["reversal_no"],
        "payment_no": r["payment_no"],
        "original_payment_shift_id": p["shift_id"] if p is not None else None,
        "reversed_total_cents": p["total_cents"] if p is not None else None,
        "shift_id": r["shift_id"],
        "reason": r["reason"],
        "operator": r["operator"],
        "reversal_seq": r["reversal_seq"],
        "created_at": r["created_at"],
        "restored_items": [
            {"voucher_no": x["voucher_no"], "amount_cents": x["amount_cents"]} for x in items
        ],
    }


def bill_checksum(bill: dict[str, Any]) -> str:
    """对账单内容做规范化哈希；任何代收/缴款/冲正都会改变未结班次的校验值。"""
    canonical = json.dumps(
        bill, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return "chk-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def build_live_bill(conn: sqlite3.Connection, shift: sqlite3.Row) -> dict[str, Any]:
    """为一个未结班次构建实时账单（封账前的核对依据）。"""
    shift_id = shift["shift_id"]
    courier_id = shift["courier_id"]

    _, hi = courier_cash_seq_bounds(conn, courier_id)
    # 接手边界：开班事件在账本上的零增量流水（首班之前该送件员没有任何凭据）。
    boundary = conn.execute(
        "SELECT seq FROM cod_ledger WHERE courier_id=? AND event_kind=? "
        "AND shift_id=?",
        (courier_id, LEDGER_SHIFT_BOUNDARY, shift_id),
    ).fetchone()
    boundary_seq = int(boundary["seq"])
    as_of_seq = hi  # None 表示尚无现金事件

    vouchers = courier_voucher_rows(conn, courier_id)

    inherited: list[dict[str, Any]] = []
    for v in vouchers:
        # 接手时刻（开班边界 seq 之前）该凭据的欠款
        debt = voucher_outstanding_at(conn, v["voucher_no"], boundary_seq - 1)
        if debt > 0:
            brief = _voucher_brief(v)
            brief["outstanding_cents"] = debt
            inherited.append(brief)

    shift_vouchers = [
        _voucher_brief(v) for v in vouchers if v["shift_id"] == shift_id
    ]

    payment_rows = conn.execute(
        "SELECT * FROM cod_payments WHERE courier_id=? AND shift_id=? ORDER BY pay_seq",
        (courier_id, shift_id),
    ).fetchall()
    payments = [_payment_detail(conn, p) for p in payment_rows]

    reversal_rows = conn.execute(
        "SELECT * FROM cod_reversals WHERE courier_id=? AND shift_id=? ORDER BY reversal_seq",
        (courier_id, shift_id),
    ).fetchall()
    reversals = [_reversal_detail(conn, r) for r in reversal_rows]

    outgoing: list[dict[str, Any]] = []
    for v in vouchers:
        debt = voucher_outstanding_at(conn, v["voucher_no"], as_of_seq)
        if debt > 0:
            brief = _voucher_brief(v)
            brief["outstanding_cents"] = debt
            outgoing.append(brief)

    totals = {
        "inherited_debt_cents": sum(x["outstanding_cents"] for x in inherited),
        "shift_voucher_count": len(shift_vouchers),
        "shift_voucher_amount_cents": sum(x["amount_cents"] for x in shift_vouchers),
        "payment_count": len(payments),
        "payment_total_cents": sum(p["total_cents"] for p in payment_rows),
        "reversal_count": len(reversals),
        "reversal_total_cents": sum(
            (r["reversed_total_cents"] or 0) for r in reversals
        ),
        "outgoing_debt_cents": sum(x["outstanding_cents"] for x in outgoing),
    }

    bill = {
        "shift_id": shift_id,
        "courier_id": courier_id,
        "courier_name": shift["courier_name"],
        "status": SHIFT_OPEN,
        "opened_at": shift["opened_at"],
        "boundary_seq": boundary_seq,
        "as_of_seq": as_of_seq,
        "totals": totals,
        "inherited_items": inherited,
        "shift_vouchers": shift_vouchers,
        "payments": payments,
        "reversals": reversals,
        "outgoing_items": outgoing,
    }
    bill["bill_checksum"] = bill_checksum(bill)
    return bill


def build_sealed_bill(shift: sqlite3.Row) -> dict[str, Any]:
    """读取封账时冻结的交班单快照（始终显示当时的账）。"""
    return json.loads(shift["bill_snapshot_json"])


def shift_dict(conn: sqlite3.Connection, shift: sqlite3.Row) -> dict[str, Any]:
    base = {
        "shift_id": shift["shift_id"],
        "courier_id": shift["courier_id"],
        "courier_name": shift["courier_name"],
        "operator": shift["operator"],
        "status": shift["status"],
        "opened_at": shift["opened_at"],
        "sealed_at": shift["sealed_at"],
    }
    if shift["status"] == SHIFT_SEALED:
        base["bill"] = build_sealed_bill(shift)
    else:
        base["bill"] = build_live_bill(conn, shift)
    return base


def shift_summary(shift: sqlite3.Row) -> dict[str, Any]:
    """班次列表用的轻量摘要（不构建完整账单）。"""
    return {
        "shift_id": shift["shift_id"],
        "courier_id": shift["courier_id"],
        "courier_name": shift["courier_name"],
        "operator": shift["operator"],
        "status": shift["status"],
        "opened_at": shift["opened_at"],
        "sealed_at": shift["sealed_at"],
    }


# ---------------------------------------------------------------------------
# 现账：某送件员逐凭据欠款 + 冲正发生班次
# ---------------------------------------------------------------------------

def courier_account(conn: sqlite3.Connection, courier_id: str) -> dict[str, Any]:
    open_shift = get_open_shift(conn, courier_id)
    vouchers = courier_voucher_rows(conn, courier_id)
    voucher_items: list[dict[str, Any]] = []
    for v in vouchers:
        outstanding = voucher_outstanding_at(conn, v["voucher_no"])
        applied = int(v["amount_cents"]) - outstanding
        # 该凭据被哪些缴款核销过、其中是否已有缴款被冲正
        item_rows = conn.execute(
            "SELECT i.payment_no, i.amount_cents, p.shift_id AS payment_shift_id, p.pay_seq "
            "FROM cod_payment_items i JOIN cod_payments p ON p.payment_no=i.payment_no "
            "WHERE i.voucher_no=? ORDER BY p.pay_seq",
            (v["voucher_no"],),
        ).fetchall()
        applications = []
        for r in item_rows:
            rev = conn.execute(
                "SELECT reversal_no, shift_id AS reversal_shift_id, reversal_seq, reason "
                "FROM cod_reversals WHERE payment_no=?",
                (r["payment_no"],),
            ).fetchone()
            applications.append(
                {
                    "payment_no": r["payment_no"],
                    "payment_shift_id": r["payment_shift_id"],
                    "pay_seq": r["pay_seq"],
                    "amount_cents": r["amount_cents"],
                    "reversed": rev is not None,
                    "reversal": None
                    if rev is None
                    else {
                        "reversal_no": rev["reversal_no"],
                        "reversal_shift_id": rev["reversal_shift_id"],
                        "reversal_seq": rev["reversal_seq"],
                        "reason": rev["reason"],
                    },
                }
            )
        brief = _voucher_brief(v)
        brief.update(
            {
                "outstanding_cents": outstanding,
                "applied_cents": applied,
                "settled": outstanding == 0,
                "applications": applications,
            }
        )
        voucher_items.append(brief)

    total_outstanding = sum(x["outstanding_cents"] for x in voucher_items)
    total_amount = sum(x["amount_cents"] for x in voucher_items)
    return {
        "courier_id": courier_id,
        "open_shift_id": open_shift["shift_id"] if open_shift else None,
        "voucher_count": len(voucher_items),
        "total_amount_cents": total_amount,
        "total_outstanding_cents": total_outstanding,
        "vouchers": voucher_items,
    }


def voucher_dict(conn: sqlite3.Connection, v: sqlite3.Row) -> dict[str, Any]:
    outstanding = voucher_outstanding_at(conn, v["voucher_no"])
    out = _voucher_brief(v)
    out["outstanding_cents"] = outstanding
    out["applied_cents"] = int(v["amount_cents"]) - outstanding
    out["settled"] = outstanding == 0
    return out


def cod_overview(conn: sqlite3.Connection) -> dict[str, Any]:
    shift_rows = conn.execute(
        "SELECT * FROM shifts ORDER BY opened_at, shift_id"
    ).fetchall()
    open_shifts = [shift_summary(s) for s in shift_rows if s["status"] == SHIFT_OPEN]
    sealed_shifts = [shift_summary(s) for s in shift_rows if s["status"] == SHIFT_SEALED]

    rows = conn.execute(
        "SELECT courier_id, courier_name, COUNT(*) AS n, "
        "SUM(amount_cents) AS amount FROM cod_vouchers GROUP BY courier_id ORDER BY courier_id"
    ).fetchall()
    couriers = []
    for r in rows:
        acct = courier_account(conn, r["courier_id"])
        couriers.append(
            {
                "courier_id": r["courier_id"],
                "courier_name": r["courier_name"],
                "voucher_count": int(r["n"]),
                "total_amount_cents": int(r["amount"]),
                "total_outstanding_cents": acct["total_outstanding_cents"],
                "open_shift_id": acct["open_shift_id"],
            }
        )
    return {
        "open_shifts": open_shifts,
        "sealed_shifts": sealed_shifts,
        "couriers": couriers,
    }


def now() -> str:
    return D.now_iso()
