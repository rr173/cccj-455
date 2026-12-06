"""把数据库行序列化为 API 响应字典（含实时去处判定）。"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import domain as D


def version_summary(conn: sqlite3.Connection, num: int) -> dict[str, Any] | None:
    v = conn.execute("SELECT * FROM versions WHERE version_num=?", (num,)).fetchone()
    if v is None:
        return None
    entry_rows = conn.execute(
        "SELECT entrance_id, house_number FROM version_entries "
        "WHERE version_num=? ORDER BY entrance_id",
        (num,),
    ).fetchall()
    removal_rows = conn.execute(
        "SELECT entrance_id FROM version_removals WHERE version_num=? ORDER BY entrance_id",
        (num,),
    ).fetchall()
    removals: list[dict[str, Any]] = []
    for r in removal_rows:
        succs = [
            x["successor_entrance_id"]
            for x in conn.execute(
                "SELECT successor_entrance_id FROM succession_edges "
                "WHERE version_num=? AND removed_entrance_id=? ORDER BY id",
                (num, r["entrance_id"]),
            ).fetchall()
        ]
        removals.append({"entrance_id": r["entrance_id"], "successor_ids": succs})
    return {
        "version_num": v["version_num"],
        "base_version": v["base_version"],
        "operator": v["operator"],
        "note": v["note"],
        "created_at": v["created_at"],
        "entries": [
            {"entrance_id": e["entrance_id"], "house_number": e["house_number"]}
            for e in entry_rows
        ],
        "removals": removals,
    }


def claim_dict(conn: sqlite3.Connection, c: sqlite3.Row) -> dict[str, Any]:
    """领件单详情；附带按领件入口实时追查的结果与当前可签性。"""
    res = D.resolve(conn, [c["entrance_id"]])
    check = D.resolution_view(conn, res)
    signable_now = (
        c["status"] == D.CLAIM_ACTIVE
        and res.complete
        and res.unique_destination == c["entrance_id"]
    )
    return {
        "claim_no": c["claim_no"],
        "package_no": c["package_no"],
        "courier_id": c["courier_id"],
        "courier_name": c["courier_name"],
        "operator": c["operator"],
        "status": c["status"],
        "entrance_id": c["entrance_id"],
        "house_number_at_claim": c["house_number_at_claim"],
        "claim_version": c["claim_version"],
        "claimed_at": c["claimed_at"],
        "sign_scanned_entrance_id": c["sign_scanned_entrance_id"],
        "sign_version": c["sign_version"],
        "sign_house_number": c["sign_house_number"],
        "signed_at": c["signed_at"],
        "return_reason": c["return_reason"],
        "returned_at": c["returned_at"],
        "current_check": check,
        "signable_now": signable_now,
    }


def package_dict(conn: sqlite3.Connection, p: sqlite3.Row) -> dict[str, Any]:
    origin_rows = conn.execute(
        "SELECT entrance_id, found_version FROM package_origins "
        "WHERE package_no=? ORDER BY found_version, entrance_id",
        (p["package_no"],),
    ).fetchall()
    grouped: dict[str, list[int]] = {}
    for r in origin_rows:
        grouped.setdefault(r["entrance_id"], []).append(r["found_version"])
    origins = [
        {"entrance_id": eid, "found_versions": sorted(vers)}
        for eid, vers in sorted(grouped.items())
    ]

    if p["anchor_entrance_id"]:
        roots = [p["anchor_entrance_id"]]
        root_source = "confirmed_or_return_anchor"
    else:
        roots = sorted(grouped.keys())
        root_source = "intake_origins"

    res = D.resolve(conn, roots)
    resolution = D.resolution_view(conn, res)

    confirm_rows = conn.execute(
        "SELECT id, package_no, entrance_id, note, operator, version_num, created_at "
        "FROM confirmations WHERE package_no=? ORDER BY id",
        (p["package_no"],),
    ).fetchall()
    claim_rows = conn.execute(
        "SELECT * FROM claims WHERE package_no=? ORDER BY claimed_at, rowid",
        (p["package_no"],),
    ).fetchall()

    voucher_row = conn.execute(
        "SELECT * FROM cod_vouchers WHERE package_no=?", (p["package_no"],)
    ).fetchone()
    cod_voucher = None
    if voucher_row is not None:
        from . import cod as C

        cod_voucher = C.voucher_dict(conn, voucher_row)

    # 该件的全部预约记录（含状态/固定安排/审计）；预约运力是独立核算，
    # 但件详情与既有领件单一样把预约历史一并带出。
    from . import reservations as R

    reservation_rows = conn.execute(
        "SELECT * FROM reservations WHERE package_no=? ORDER BY created_at, reservation_no",
        (p["package_no"],),
    ).fetchall()
    reservations = [R.reservation_dict(conn, r) for r in reservation_rows]

    # 水损案件当前扣留状态（null = 未被任何案件扣留）；完整案件参与历史见
    # GET /api/packages/{package_no}/detention。
    from . import incidents as INC

    detention = INC.current_detention(conn, p["package_no"])
    incident_detention = None
    if detention is not None:
        incident_detention = {
            "incident_no": detention["incident_no"],
            "incident_status": detention["incident_status"],
            "opened_at": detention["opened_at"],
            "note": detention["incident_note"],
        }

    return {
        "package_no": p["package_no"],
        "paper_number": p["paper_number"],
        "specified_version": p["specified_version"],
        "intake_version": p["intake_version"],
        "operator": p["operator"],
        "status": p["status"],
        "anchor_entrance_id": p["anchor_entrance_id"],
        "cod_amount_cents": p["cod_amount_cents"],
        "cod_voucher": cod_voucher,
        "reservations": reservations,
        "incident_detention": incident_detention,
        "created_at": p["created_at"],
        "updated_at": p["updated_at"],
        "origins": origins,
        "trace_roots": roots,
        "trace_root_source": root_source,
        "resolution": resolution,
        "confirmations": [dict(r) for r in confirm_rows],
        "claims": [claim_dict(conn, c) for c in claim_rows],
    }


def get_package_or_404(conn: sqlite3.Connection, package_no: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM packages WHERE package_no=?", (package_no,)).fetchone()
    if row is None:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=404,
            detail={"code": "package_not_found", "message": f"件号 {package_no} 不存在"},
        )
    return row


def get_claim_or_404(conn: sqlite3.Connection, claim_no: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM claims WHERE claim_no=?", (claim_no,)).fetchone()
    if row is None:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=404,
            detail={"code": "claim_not_found", "message": f"领件单 {claim_no} 不存在"},
        )
    return row


def overview(conn: sqlite3.Connection) -> dict[str, Any]:
    current = D.latest_version_num(conn)
    pkg_rows = conn.execute("SELECT * FROM packages ORDER BY created_at, package_no").fetchall()
    packages = [package_dict(conn, p) for p in pkg_rows]

    counts = {"total": len(packages)}
    for st in (D.PKG_AWAIT, D.PKG_READY, D.PKG_HELD, D.PKG_SIGNED):
        counts[st] = sum(1 for p in packages if p["status"] == st)

    active_claims = conn.execute(
        "SELECT * FROM claims WHERE status=? ORDER BY claimed_at", (D.CLAIM_ACTIVE,)
    ).fetchall()
    in_hand = []
    for c in active_claims:
        p = conn.execute("SELECT package_no, paper_number FROM packages WHERE package_no=?",
                         (c["package_no"],)).fetchone()
        in_hand.append(
            {
                "claim_no": c["claim_no"],
                "package_no": c["package_no"],
                "paper_number": p["paper_number"] if p else None,
                "courier_id": c["courier_id"],
                "courier_name": c["courier_name"],
                "entrance_id": c["entrance_id"],
                "house_number_at_claim": c["house_number_at_claim"],
                "claim_version": c["claim_version"],
                "claimed_at": c["claimed_at"],
                "signable_now": claim_dict(conn, c)["signable_now"],
            }
        )

    return {
        "current_version": current,
        "counts": counts,
        "in_cabinet": [
            p for p in packages if p["status"] in (D.PKG_AWAIT, D.PKG_READY)
        ],
        "in_hand": in_hand,
        "signed": [p for p in packages if p["status"] == D.PKG_SIGNED],
        "awaiting_confirmation": [p for p in packages if p["status"] == D.PKG_AWAIT],
    }


def event_list(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, at, op_type, operation_id, detail FROM event_log "
        "ORDER BY seq DESC LIMIT ?",
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        detail = r["detail"]
        try:
            detail = json_loads(detail)
        except Exception:
            pass
        out.append(
            {
                "seq": r["seq"],
                "at": r["at"],
                "op_type": r["op_type"],
                "operation_id": r["operation_id"],
                "detail": detail,
            }
        )
    return out[::-1]


def json_loads(s: str) -> Any:
    import json

    return json.loads(s)
