"""预约承诺与派件安排的业务层：配置登记、预约受理、固定领件、取消与门牌版联动。

所有写函数都在 ``main.execute_write`` 开启的 ``BEGIN IMMEDIATE`` 事务内调用，
因此并发的预约受理与固定领件会按 SQLite 写锁排成唯一顺序，且每个动作都在
同一事务内重新求解「当天全部有效预约」的可行性，守住已受理的承诺。

状态机::

    create -> booked --(reservation claim: 人+分钟固定)--> fixed
                   \\-- clerk cancel --------------------> cancelled(clerk)
                     \\-- 门牌版使入口失去唯一去处 --------> cancelled(address_changed)
    fixed -- 原领件单签收 -------------------------------> signed（占用永久保留）
    fixed -- 原领件单实物退回 ----------------------------> cancelled(returned)
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import date as date_cls
from typing import Any

from fastapi import HTTPException

from . import domain as D
from . import scheduling as S

# 预约状态
RSV_BOOKED = "booked"          # 承诺成立、未领走（可重排）
RSV_FIXED = "fixed"            # 已固定送件员 + 具体起始分钟，领件单已发
RSV_SIGNED = "signed"          # 已签收（十分钟占用保留）
RSV_CANCELLED = "cancelled"    # 已取消（任何原因）

CANCEL_CLERK = "clerk"
CANCEL_RETURNED = "returned"
CANCEL_ADDRESS = "address_changed"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------------------
# 编号 / 审计 / 行序列化
# ---------------------------------------------------------------------------

def new_reservation_no() -> str:
    return "RSV-" + uuid.uuid4().hex[:12].upper()


def audit(conn: sqlite3.Connection, reservation_no: str, op: str, detail: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO reservation_audit(reservation_no, at, op, detail_json) VALUES (?, ?, ?, ?)",
        (reservation_no, D.now_iso(), op, json.dumps(detail, ensure_ascii=False)),
    )


def get_reservation_or_404(conn: sqlite3.Connection, reservation_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM reservations WHERE reservation_no=?", (reservation_no,)
    ).fetchone()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "reservation_not_found",
                "message": f"预约 {reservation_no} 不存在",
                "reservation_no": reservation_no,
            },
        )
    return row


def validate_service_date(service_date: str) -> str:
    d = (service_date or "").strip()
    if not DATE_RE.match(d):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "bad_service_date",
                "message": "service_date 必须是 YYYY-MM-DD 形式的合法日期",
                "service_date": service_date,
            },
        )
    try:
        date_cls.fromisoformat(d)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "bad_service_date",
                "message": f"service_date {d} 不是合法日历日期",
                "service_date": d,
            },
        )
    return d


def validate_window(window_start: int, window_end: int) -> None:
    if not (0 <= window_start <= S.DAY_MINUTES and 0 <= window_end <= S.DAY_MINUTES):
        raise HTTPException(
            status_code=422,
            detail={"code": "window_out_of_day", "message": "上门时间范围必须在当天 0..1440 分钟内"},
        )
    if window_end - window_start < S.VISIT_MINUTES:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "window_too_short",
                "message": f"居民接受的时间范围长度至少 {S.VISIT_MINUTES} 分钟，"
                "才能完整容纳一次十分钟上门",
                "window_start_min": window_start,
                "window_end_min": window_end,
                "required_minutes": S.VISIT_MINUTES,
            },
        )


def reservation_dict(conn: sqlite3.Connection, r: sqlite3.Row) -> dict[str, Any]:
    claim = None
    if r["claim_no"]:
        crow = conn.execute(
            "SELECT claim_no, status, courier_id, courier_name, entrance_id, "
            "sign_scanned_entrance_id, signed_at, returned_at FROM claims WHERE claim_no=?",
            (r["claim_no"],),
        ).fetchone()
        if crow is not None:
            claim = dict(crow)
    audits = [
        {"at": a["at"], "op": a["op"], "detail": _loads(a["detail_json"])}
        for a in conn.execute(
            "SELECT at, op, detail_json FROM reservation_audit "
            "WHERE reservation_no=? ORDER BY id",
            (r["reservation_no"],),
        ).fetchall()
    ]
    return {
        "reservation_no": r["reservation_no"],
        "package_no": r["package_no"],
        "service_date": r["service_date"],
        "entrance_id": r["entrance_id"],
        "window_start_min": r["window_start_min"],
        "window_end_min": r["window_end_min"],
        "window_start_clock": S.clock(r["window_start_min"]),
        "window_end_clock": S.clock(r["window_end_min"]),
        "status": r["status"],
        "cancel_kind": r["cancel_kind"],
        "cancel_reason_code": r["cancel_reason_code"],
        "cancel_reason": r["cancel_reason"],
        "cancelled_at": r["cancelled_at"],
        "claim_no": r["claim_no"],
        "claim": claim,
        "fixed_courier_id": r["fixed_courier_id"],
        "fixed_courier_name": r["fixed_courier_name"],
        "fixed_start_min": r["fixed_start_min"],
        "fixed_start_clock": S.clock(r["fixed_start_min"]),
        "fixed_at": r["fixed_at"],
        "address_status": r["address_status"],
        "address_reason_code": r["address_reason_code"],
        "address_reason": r["address_reason"],
        "address_checked_version": r["address_checked_version"],
        "address_notice_at": r["address_notice_at"],
        "signed_at": r["signed_at"],
        "operator": r["operator"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
        "audit": audits,
    }


def _loads(s: str | None) -> Any:
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        return s


# ---------------------------------------------------------------------------
# 服务日配置：出勤日程 + 有向路程
# ---------------------------------------------------------------------------

def is_frozen(conn: sqlite3.Connection, service_date: str) -> bool:
    row = conn.execute(
        "SELECT config_frozen FROM service_days WHERE service_date=?", (service_date,)
    ).fetchone()
    return bool(row is not None and row["config_frozen"])


def load_couriers(conn: sqlite3.Connection, service_date: str) -> list[S.CourierConfig]:
    # 按登记（插入）顺序返回：求解器在多种合规计划中取第一个 witness 时，
    # 使结果与柜台登记送件员的先后一致、可解释；rowid 即当批插入顺序。
    rows = conn.execute(
        "SELECT courier_id, courier_name, start_min, end_min, "
        "depart_counter_id, return_counter_id "
        "FROM service_courier_schedules WHERE service_date=? ORDER BY rowid",
        (service_date,),
    ).fetchall()
    return [
        S.CourierConfig(
            courier_id=r["courier_id"],
            courier_name=r["courier_name"],
            start_min=int(r["start_min"]),
            end_min=int(r["end_min"]),
            depart_counter_id=r["depart_counter_id"],
            return_counter_id=r["return_counter_id"],
        )
        for r in rows
    ]


def load_travel(conn: sqlite3.Connection, service_date: str) -> dict[tuple[str, str], int]:
    rows = conn.execute(
        "SELECT from_node, to_node, minutes FROM travel_times WHERE service_date=?",
        (service_date,),
    ).fetchall()
    return {(r["from_node"], r["to_node"]): int(r["minutes"]) for r in rows}


def config_view(conn: sqlite3.Connection, service_date: str) -> dict[str, Any]:
    d = validate_service_date(service_date)
    frozen = is_frozen(conn, d)
    day_row = conn.execute(
        "SELECT * FROM service_days WHERE service_date=?", (d,)
    ).fetchone()
    couriers = [dict(r) for r in conn.execute(
        "SELECT courier_id, courier_name, start_min, end_min, depart_counter_id, "
        "return_counter_id, operator, updated_at "
        "FROM service_courier_schedules WHERE service_date=? ORDER BY courier_id",
        (d,),
    ).fetchall()]
    for c in couriers:
        c["start_clock"] = S.clock(c["start_min"])
        c["end_clock"] = S.clock(c["end_min"])
    travels = [dict(r) for r in conn.execute(
        "SELECT from_node AS from_node, to_node AS to_node, minutes, updated_at "
        "FROM travel_times WHERE service_date=? ORDER BY from_node, to_node",
        (d,),
    ).fetchall()]
    counts = {
        st: int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM reservations WHERE service_date=? AND status=?",
                (d, st),
            ).fetchone()["n"]
        )
        for st in (RSV_BOOKED, RSV_FIXED, RSV_SIGNED, RSV_CANCELLED)
    }
    return {
        "service_date": d,
        "config_frozen": frozen,
        "freeze": {
            "frozen": frozen,
            "first_reservation_no": day_row["first_reservation_no"] if day_row else None,
            "first_reservation_seq": day_row["first_reservation_seq"] if day_row else None,
            "frozen_at": day_row["frozen_at"] if day_row else None,
            "rule": "当日首张预约受理前可调整日程与路程；受理后固定",
        },
        "couriers": couriers,
        "travels": travels,
        "reservation_counts": counts,
    }


def list_service_days(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    days = [
        r["service_date"]
        for r in conn.execute(
            "SELECT DISTINCT service_date FROM service_days "
            "UNION SELECT DISTINCT service_date FROM service_courier_schedules "
            "UNION SELECT DISTINCT service_date FROM travel_times "
            "UNION SELECT DISTINCT service_date FROM reservations ORDER BY 1"
        ).fetchall()
    ]
    return [config_view(conn, d) for d in days]


def save_config(conn: sqlite3.Connection, service_date: str, body: Any) -> dict[str, Any]:
    """整批替换某服务日的出勤日程与路程登记（仅在首张预约前允许）。"""
    d = validate_service_date(service_date)
    if is_frozen(conn, d):
        first = conn.execute(
            "SELECT first_reservation_no, frozen_at FROM service_days WHERE service_date=?",
            (d,),
        ).fetchone()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "service_config_frozen",
                "message": f"服务日 {d} 已受理首张预约"
                f"（{first['first_reservation_no'] if first else '?'}），"
                "当日日程与路程已固定，不能再调整",
                "service_date": d,
                "first_reservation_no": first["first_reservation_no"] if first else None,
                "frozen_at": first["frozen_at"] if first else None,
            },
        )

    # 校验送件员出勤段
    seen_couriers: set[str] = set()
    courier_rows: list[dict[str, Any]] = []
    for c in body.couriers:
        cid = c.courier_id.strip()
        name = c.courier_name.strip()
        dep = c.depart_counter_id.strip()
        ret = c.return_counter_id.strip()
        if not cid or not name or not dep or not ret:
            raise HTTPException(
                status_code=422,
                detail={"code": "blank_config_field", "message": "送件员编号/姓名/出发与返回柜台均不能为空"},
            )
        if cid in seen_couriers:
            raise HTTPException(
                status_code=422,
                detail={"code": "duplicate_courier_schedule",
                        "message": f"服务日 {d} 送件员 {cid} 登记了多段出勤；同一天每人仅一段",
                        "courier_id": cid},
            )
        seen_couriers.add(cid)
        if c.start_min < 0 or c.end_min > S.DAY_MINUTES or c.start_min >= c.end_min:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "bad_attendance_window",
                    "message": "出勤起止必须是当天 0..1440 的整数分钟且起点早于终点（不跨日）",
                    "courier_id": cid,
                    "start_min": c.start_min,
                    "end_min": c.end_min,
                },
            )
        courier_rows.append(
            {"cid": cid, "name": name, "start": c.start_min, "end": c.end_min,
             "dep": dep, "ret": ret}
        )

    # 校验有向路程
    seen_legs: set[tuple[str, str]] = set()
    travel_rows: list[tuple[str, str, int]] = []
    for t in body.travels:
        a = t.from_node.strip()
        b = t.to_node.strip()
        if not a or not b:
            raise HTTPException(
                status_code=422, detail={"code": "blank_travel_node", "message": "路程起终点不能为空"}
            )
        if a == b:
            raise HTTPException(
                status_code=422,
                detail={"code": "self_travel_not_allowed",
                        "message": f"路程登记的起点与终点不能相同（{a}）；同点移动为 0 无需登记",
                        "node": a},
            )
        leg = (a, b)
        if leg in seen_legs:
            raise HTTPException(
                status_code=422,
                detail={"code": "duplicate_travel_leg",
                        "message": f"有向路程 {a} -> {b} 重复登记，请合并为一条",
                        "from_node": a, "to_node": b},
            )
        seen_legs.add(leg)
        if t.minutes < 0:
            raise HTTPException(
                status_code=422, detail={"code": "negative_travel", "message": "路程分钟数必须非负"}
            )
        travel_rows.append((a, b, int(t.minutes)))

    now = D.now_iso()
    # 该日尚无预约（冻结标志未置），整批替换是安全的。
    conn.execute("DELETE FROM service_courier_schedules WHERE service_date=?", (d,))
    conn.execute("DELETE FROM travel_times WHERE service_date=?", (d,))
    conn.execute(
        "INSERT INTO service_days(service_date, config_frozen, first_reservation_no, "
        "first_reservation_seq, frozen_at) VALUES (?, 0, NULL, NULL, NULL) "
        "ON CONFLICT(service_date) DO NOTHING",
        (d,),
    )
    for c in courier_rows:
        conn.execute(
            "INSERT INTO service_courier_schedules(service_date, courier_id, courier_name, "
            "start_min, end_min, depart_counter_id, return_counter_id, operator, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (d, c["cid"], c["name"], c["start"], c["end"], c["dep"], c["ret"],
             body.operator, now),
        )
    for a, b, mins in travel_rows:
        conn.execute(
            "INSERT INTO travel_times(service_date, from_node, to_node, minutes, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (d, a, b, mins, now),
        )

    return {
        "service_date": d,
        "config": config_view(conn, d),
        "event_detail": {
            "op": "save_service_config",
            "service_date": d,
            "courier_count": len(courier_rows),
            "travel_leg_count": len(travel_rows),
            "frozen": False,
        },
    }


# ---------------------------------------------------------------------------
# 任务装载与计划视图
# ---------------------------------------------------------------------------

def tasks_for_day(
    conn: sqlite3.Connection,
    service_date: str,
    pin: tuple[str, str, int] | None = None,
) -> list[S.Task]:
    """装载当日所有有效预约为求解任务。

    ``pin=(reservation_no, courier_id, start_min)`` 用于固定领件校验：
    把该件（DB 中仍为 booked）临时当作硬固定任务。
    """
    rows = conn.execute(
        "SELECT * FROM reservations WHERE service_date=? AND status IN (?, ?, ?) "
        "ORDER BY reservation_no",
        (service_date, RSV_BOOKED, RSV_FIXED, RSV_SIGNED),
    ).fetchall()
    pin_no, pin_cid, pin_start = pin if pin is not None else (None, None, None)
    tasks: list[S.Task] = []
    for r in rows:
        if r["reservation_no"] == pin_no:
            tasks.append(
                S.Task(
                    reservation_no=r["reservation_no"],
                    package_no=r["package_no"],
                    entrance_id=r["entrance_id"],
                    window_start=int(r["window_start_min"]),
                    window_end=int(r["window_end_min"]),
                    kind=S.TASK_FIXED,
                    fixed_courier_id=pin_cid,
                    fixed_start=int(pin_start),
                )
            )
            continue
        if r["status"] == RSV_BOOKED:
            tasks.append(
                S.Task(
                    reservation_no=r["reservation_no"],
                    package_no=r["package_no"],
                    entrance_id=r["entrance_id"],
                    window_start=int(r["window_start_min"]),
                    window_end=int(r["window_end_min"]),
                    kind=S.TASK_FLEX,
                )
            )
        else:
            # fixed / signed：硬固定占用（含门牌失效但仍在手中的 fixed）。
            tasks.append(
                S.Task(
                    reservation_no=r["reservation_no"],
                    package_no=r["package_no"],
                    entrance_id=r["entrance_id"],
                    window_start=int(r["window_start_min"]),
                    window_end=int(r["window_end_min"]),
                    kind=S.TASK_FIXED,
                    fixed_courier_id=r["fixed_courier_id"],
                    fixed_start=int(r["fixed_start_min"]),
                )
            )
    return tasks


def build_plan_dict(
    conn: sqlite3.Connection,
    service_date: str,
    result: S.PlanResult,
    *,
    pin: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = config_view(conn, service_date)
    return {
        "service_date": service_date,
        "feasible": result.feasible,
        "reason": result.reason,
        "pin": pin,
        "plan": result.to_dict(),
        "config_frozen": cfg["config_frozen"],
        "reservations": [
            reservation_dict(conn, r)
            for r in conn.execute(
                "SELECT * FROM reservations WHERE service_date=? "
                "ORDER BY created_at, reservation_no",
                (service_date,),
            ).fetchall()
        ],
    }


def day_plan(conn: sqlite3.Connection, service_date: str, pin: tuple[str, str, int] | None = None
             ) -> dict[str, Any]:
    d = validate_service_date(service_date)
    couriers = load_couriers(conn, d)
    travel = load_travel(conn, d)
    tasks = tasks_for_day(conn, d, pin=pin)
    result = S.solve_day(couriers, travel, tasks)
    pin_view = None
    if pin is not None:
        pin_view = {"reservation_no": pin[0], "courier_id": pin[1], "start_min": pin[2],
                    "start_clock": S.clock(pin[2])}
    return build_plan_dict(conn, d, result, pin=pin_view)


def _trace_roots(conn: sqlite3.Connection, prow: sqlite3.Row) -> list[str]:
    if prow["anchor_entrance_id"]:
        return [prow["anchor_entrance_id"]]
    return [
        r["entrance_id"]
        for r in conn.execute(
            "SELECT DISTINCT entrance_id FROM package_origins WHERE package_no=?",
            (prow["package_no"],),
        ).fetchall()
    ]


def _require_unique_deliverable(conn: sqlite3.Connection, prow: sqlite3.Row) -> str:
    """预约资格：当前有唯一可送达入口且在柜未签收。返回该入口编号。"""
    res = D.resolve(conn, _trace_roots(conn, prow))
    if not res.auto_claimable():
        raise HTTPException(
            status_code=409,
            detail={
                "code": "reservation_entrance_not_unique",
                "message": "只有当前有唯一可送达入口的在柜件才能办理预约；"
                "多去处/缺去处的件请先由柜员确认或补齐门牌链路",
                "package_no": prow["package_no"],
                "resolution": D.resolution_view(conn, res),
            },
        )
    return res.unique_destination  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# 受理预约（承诺成立）
# ---------------------------------------------------------------------------

def create_reservation(conn: sqlite3.Connection, body: Any) -> dict[str, Any]:
    d = validate_service_date(body.service_date)
    validate_window(body.window_start_min, body.window_end_min)

    prow = S_get_package_or_404(conn, body.package_no.strip())
    # 水损案件扣留期间停止新建上门预约（开案已取消旧的未领取预约并释放运力）。
    from . import incidents as INC

    INC.assert_not_detained(conn, prow["package_no"])
    if prow["status"] == D.PKG_SIGNED:
        raise HTTPException(
            status_code=409,
            detail={"code": "package_signed", "message": f"件 {prow['package_no']} 已签收，不能预约"},
        )
    if prow["status"] == D.PKG_HELD:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "package_not_in_cabinet",
                "message": f"件 {prow['package_no']} 已被领走（在送件员手上），不是在柜件，不能办理预约",
                "current_status": prow["status"],
            },
        )
    if prow["status"] != D.PKG_READY:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "reservation_package_awaiting_confirmation",
                "message": "该件去处尚未唯一确定（多去处或链路缺口），需柜员先确认后才能预约",
                "current_status": prow["status"],
            },
        )

    entrance = _require_unique_deliverable(conn, prow)

    existing = conn.execute(
        "SELECT reservation_no, status FROM reservations WHERE package_no=? "
        "AND status IN (?, ?, ?) ORDER BY created_at",
        (prow["package_no"], RSV_BOOKED, RSV_FIXED, RSV_SIGNED),
    ).fetchone()
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "reservation_already_exists",
                "message": f"件 {prow['package_no']} 已有有效预约 {existing['reservation_no']}"
                f"（状态 {existing['status']}）；同件至多一张有效预约",
                "reservation_no": existing["reservation_no"],
                "status": existing["status"],
            },
        )

    couriers = load_couriers(conn, d)
    if not couriers:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "service_schedule_missing",
                "message": f"服务日 {d} 尚未登记任何可出勤送件员的出勤日程，无法受理预约；"
                "请先 POST /api/service-days/{date}/config",
                "service_date": d,
            },
        )
    travel = load_travel(conn, d)

    # 求解「当天所有已承诺件 + 新件」。
    tasks = tasks_for_day(conn, d)
    new_task = S.Task(
        reservation_no="(new)",  # 求解期占位，结果不依赖编号以外的信息
        package_no=prow["package_no"],
        entrance_id=entrance,
        window_start=int(body.window_start_min),
        window_end=int(body.window_end_min),
        kind=S.TASK_FLEX,
    )
    tasks.append(new_task)
    result = S.solve_day(couriers, travel, tasks)
    if not result.feasible:
        missing_universe = S.diagnose_missing_universe(couriers, travel, tasks)
        code = "reservation_route_not_registered" if (
            result.missing_pairs or missing_universe
        ) and _looks_like_missing_travel(result, missing_universe) else "reservation_capacity_unavailable"
        # 旧承诺集合本身的可行计划（供柜台参考重排）。
        existing_plan = day_plan(conn, d)
        raise HTTPException(
            status_code=409,
            detail={
                "code": code,
                "message": _reject_message(code, d, prow["package_no"]),
                "service_date": d,
                "package_no": prow["package_no"],
                "new_reservation": {
                    "entrance_id": entrance,
                    "window_start_min": body.window_start_min,
                    "window_end_min": body.window_end_min,
                },
                "solver_reason": result.reason,
                "missing_travel_pairs": result.to_dict()["missing_travel_pairs"],
                "unregistered_possible_legs": missing_universe,
                "existing_plan": existing_plan.get("plan"),
            },
        )

    now = D.now_iso()
    reservation_no = new_reservation_no()
    seq_row = conn.execute("SELECT COALESCE(MAX(seq),0)+1 AS n FROM event_log").fetchone()
    next_seq = int(seq_row["n"])
    conn.execute(
        "INSERT INTO reservations(reservation_no, package_no, service_date, entrance_id, "
        "window_start_min, window_end_min, status, address_status, operator, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'ok', ?, ?, ?)",
        (
            reservation_no, prow["package_no"], d, entrance,
            body.window_start_min, body.window_end_min, RSV_BOOKED,
            body.operator or "counter-01", now, now,
        ),
    )
    audit(conn, reservation_no, "create_reservation", {
        "package_no": prow["package_no"],
        "service_date": d,
        "entrance_id": entrance,
        "window_start_min": body.window_start_min,
        "window_end_min": body.window_end_min,
        "initial_plan_assignments": result.assignments,
        "accept_seq_preview": next_seq,
    })
    # 当日首张预约受理 -> 冻结日程与路程配置。
    conn.execute(
        "INSERT INTO service_days(service_date, config_frozen, first_reservation_no, "
        "first_reservation_seq, frozen_at) VALUES (?, 1, ?, ?, ?) "
        "ON CONFLICT(service_date) DO UPDATE SET config_frozen=1, "
        "first_reservation_no=COALESCE(service_days.first_reservation_no, excluded.first_reservation_no), "
        "first_reservation_seq=COALESCE(service_days.first_reservation_seq, excluded.first_reservation_seq), "
        "frozen_at=COALESCE(service_days.frozen_at, excluded.frozen_at)",
        (d, reservation_no, next_seq, now),
    )

    rrow = get_reservation_or_404(conn, reservation_no)
    plan = day_plan(conn, d)
    return {
        "reservation": reservation_dict(conn, rrow),
        "plan": plan["plan"],
        "commitment": "committed",
        "config_frozen": True,
        "event_detail": {
            "op": "create_reservation",
            "reservation_no": reservation_no,
            "package_no": prow["package_no"],
            "service_date": d,
            "entrance_id": entrance,
            "window_start_min": body.window_start_min,
            "window_end_min": body.window_end_min,
            "first_of_day": True,
            "plan_assignments": plan["plan"]["assignments"],
        },
    }


def _looks_like_missing_travel(
    result: S.PlanResult, missing_universe: list[dict[str, str]]
) -> bool:
    # 求解过程中实际遇到缺腿，或候选节点对中存在未登记路程且求解器归因于路程。
    return bool(result.missing_pairs) or result.reason == "travel_leg_not_registered_or_unreachable"


def _reject_message(code: str, d: str, package_no: str) -> str:
    if code == "reservation_route_not_registered":
        return (
            f"服务日 {d} 缺少件 {package_no} 所需入口/柜台之间的有向路程登记，"
            "无法核算派件路线，该件当天不可约；请先补登记路程（首张预约受理前可调整配置）。"
        )
    return (
        f"服务日 {d} 当天所有已承诺预约连同件 {package_no} 无法在出勤时段、"
        "十分钟办理与路程约束下一起履行；为守住旧承诺，本次新承诺不予受理，"
        "旧预约与既有安排不受影响。"
    )


# ---------------------------------------------------------------------------
# 柜员取消尚未领走的预约
# ---------------------------------------------------------------------------

def cancel_reservation(conn: sqlite3.Connection, reservation_no: str, body: Any) -> dict[str, Any]:
    rrow = get_reservation_or_404(conn, reservation_no)
    if rrow["status"] == RSV_CANCELLED:
        raise HTTPException(
            status_code=409,
            detail={"code": "reservation_already_cancelled",
                    "message": f"预约 {reservation_no} 已取消",
                    "cancel_kind": rrow["cancel_kind"],
                    "cancel_reason": rrow["cancel_reason"]},
        )
    if rrow["status"] == RSV_SIGNED:
        raise HTTPException(
            status_code=409,
            detail={"code": "reservation_signed",
                    "message": "预约对应的件已签收，不能取消；签收占用按规则保留"},
        )
    if rrow["status"] == RSV_FIXED:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "reservation_already_fixed",
                "message": "该预约已由送件员按本人与具体时刻领取并发出领件单，"
                "柜员不能直接取消；如实物退回，请按原领件单登记退回"
                f"（POST /api/claims/{rrow['claim_no']}/return），系统会解除固定安排并取消预约",
                "claim_no": rrow["claim_no"],
                "fixed_courier_id": rrow["fixed_courier_id"],
                "fixed_start_min": rrow["fixed_start_min"],
            },
        )

    now = D.now_iso()
    reason = (getattr(body, "reason", None) or "").strip() or "柜员取消尚未领走的预约"
    conn.execute(
        "UPDATE reservations SET status=?, cancel_kind=?, cancel_reason_code=?, cancel_reason=?, "
        "cancelled_at=?, updated_at=? WHERE reservation_no=?",
        (RSV_CANCELLED, CANCEL_CLERK, "clerk_cancelled", reason, now, now, reservation_no),
    )
    audit(conn, reservation_no, "clerk_cancel", {"reason": reason, "operator": body.operator})
    rrow = get_reservation_or_404(conn, reservation_no)
    plan = day_plan(conn, rrow["service_date"])
    return {
        "reservation": reservation_dict(conn, rrow),
        "plan": plan["plan"],
        "event_detail": {
            "op": "cancel_reservation",
            "reservation_no": reservation_no,
            "service_date": rrow["service_date"],
            "cancel_kind": CANCEL_CLERK,
        },
    }


# ---------------------------------------------------------------------------
# 送件员按「本人 + 具体上门起始分钟」领取预约件（固定 + 全局复核）
# ---------------------------------------------------------------------------

def claim_reservation(conn: sqlite3.Connection, reservation_no: str, body: Any) -> dict[str, Any]:
    rrow = get_reservation_or_404(conn, reservation_no)
    if rrow["status"] == RSV_CANCELLED:
        raise HTTPException(
            status_code=409,
            detail={"code": "reservation_cancelled",
                    "message": f"预约 {reservation_no} 已取消（{rrow['cancel_kind']}），不能领取；"
                    "居民若仍需上门请重新办理预约",
                    "cancel_reason": rrow["cancel_reason"]},
        )
    if rrow["status"] == RSV_SIGNED:
        raise HTTPException(
            status_code=409, detail={"code": "reservation_signed", "message": "该预约件已签收"}
        )
    if rrow["status"] == RSV_FIXED:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "reservation_already_fixed",
                "message": f"预约 {reservation_no} 已固定给 {rrow['fixed_courier_id']} "
                f"于 {S.clock(rrow['fixed_start_min'])} 并已发领件单 {rrow['claim_no']}",
                "claim_no": rrow["claim_no"],
            },
        )

    d = rrow["service_date"]
    start = int(body.start_min)
    ws, we = int(rrow["window_start_min"]), int(rrow["window_end_min"])
    if start < ws or start + S.VISIT_MINUTES > we:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "fixed_start_outside_window",
                "message": f"选择的上门起始 {S.clock(start)} 使十分钟办理 "
                f"[{S.clock(start)}–{S.clock(start + S.VISIT_MINUTES)}] 未完整落在居民接受范围 "
                f"[{S.clock(ws)}–{S.clock(we)}] 内",
                "window_start_min": ws, "window_end_min": we,
                "requested_start_min": start,
            },
        )

    couriers = load_couriers(conn, d)
    courier = next((c for c in couriers if c.courier_id == body.courier_id.strip()), None)
    if courier is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "courier_not_on_duty",
                "message": f"送件员 {body.courier_id} 在服务日 {d} 没有出勤段登记，"
                "不能作为该预约的固定送件员",
                "service_date": d,
                "courier_id": body.courier_id,
                "on_duty_courier_ids": [c.courier_id for c in couriers],
            },
        )
    # 固定时刻还须落在该员出勤区间内（路线求解会做完整校验，这里给更直接的错误）。
    if start < courier.start_min or start + S.VISIT_MINUTES > courier.end_min:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "fixed_start_outside_shift",
                "message": f"选择的上门时刻 {S.clock(start)} 不在送件员 {courier.courier_name} "
                f"出勤区间 [{S.clock(courier.start_min)}–{S.clock(courier.end_min)}] 内",
                "shift_start_min": courier.start_min,
                "shift_end_min": courier.end_min,
                "requested_start_min": start,
            },
        )

    prow = S_get_package_or_404(conn, rrow["package_no"])
    # 并发兜底：即使预约在开案前已存在，固定领件发单前也必须确认实物当时未被扣留
    # （开案事务通常已把 booked 预约取消；这里守住「成功派件必对应未扣留实物」）。
    from . import incidents as INC

    INC.assert_not_detained(conn, prow["package_no"])
    if prow["status"] == D.PKG_SIGNED:
        raise HTTPException(status_code=409, detail={"code": "package_signed", "message": "件已签收"})
    active = conn.execute(
        "SELECT claim_no FROM claims WHERE package_no=? AND status=?",
        (prow["package_no"], D.CLAIM_ACTIVE),
    ).fetchone()
    if active is not None:
        raise HTTPException(
            status_code=409,
            detail={"code": "package_already_claimed",
                    "message": f"件 {prow['package_no']} 已有有效领件单 {active['claim_no']}"},
        )
    # 防御性复核：预约入口当前仍须是该件唯一可送达去处（门牌版联动通常已取消失效预约）。
    res = D.resolve(conn, [rrow["entrance_id"]])
    if not (res.complete and res.unique_destination == rrow["entrance_id"]):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "reservation_entrance_changed",
                "message": "预约的实体入口已失去「唯一去处且身份相同」条件，该预约承诺应已被取消；"
                "请刷新预约列表后重新办理",
                "resolution": D.resolution_view(conn, res),
            },
        )

    travel = load_travel(conn, d)
    pin = (reservation_no, body.courier_id.strip(), start)
    tasks = tasks_for_day(conn, d, pin=pin)
    result = S.solve_day(couriers, travel, tasks)
    if not result.feasible:
        # 未固定前的当前可行计划（不含本次钉选），供柜员/送件员改选合规分钟。
        current = day_plan(conn, d)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "scheduled_claim_displaces_commitments",
                "message": "把这件固定给该送件员并固定在该起始时刻后，剩余所有有效预约"
                "无法一起履行；为守住已受理承诺，本次领件不予发出，且不改变任何既有安排。"
                "请改选计划中的其他送件员/起始分钟。",
                "reservation_no": reservation_no,
                "pin": {
                    "courier_id": body.courier_id.strip(),
                    "courier_name": body.courier_name.strip(),
                    "start_min": start,
                    "start_clock": S.clock(start),
                },
                "solver_reason": result.reason,
                "missing_travel_pairs": result.to_dict()["missing_travel_pairs"],
                "current_plan": current.get("plan"),
            },
        )

    # 全部复核通过：沿用现有领件单口径创建 claims 行（绑定预约固定的路线入口）。
    now = D.now_iso()
    cur_v = D.latest_version_num(conn)
    number = D.version_map(conn, cur_v).get(rrow["entrance_id"])
    if number is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "entrance_not_active", "message": "预约入口不在现行门牌表中"},
        )
    claim_no = D.new_claim_no()
    cid = body.courier_id.strip()
    cname = body.courier_name.strip()
    conn.execute(
        "INSERT INTO claims(claim_no, package_no, courier_id, courier_name, operator, "
        "status, entrance_id, house_number_at_claim, claim_version, claimed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (claim_no, prow["package_no"], cid, cname, body.operator,
         D.CLAIM_ACTIVE, rrow["entrance_id"], number, cur_v, now),
    )
    conn.execute(
        "UPDATE packages SET status=?, updated_at=? WHERE package_no=?",
        (D.PKG_HELD, now, prow["package_no"]),
    )
    conn.execute(
        "UPDATE reservations SET status=?, claim_no=?, fixed_courier_id=?, fixed_courier_name=?, "
        "fixed_start_min=?, fixed_at=?, updated_at=? WHERE reservation_no=?",
        (RSV_FIXED, claim_no, cid, cname, start, now, now, reservation_no),
    )
    audit(conn, reservation_no, "fixed_claim", {
        "claim_no": claim_no,
        "courier_id": cid,
        "courier_name": cname,
        "fixed_start_min": start,
        "entrance_id": rrow["entrance_id"],
        "claim_version": cur_v,
        "plan_assignments_after_pin": result.assignments,
    })

    crow = S_get_claim_or_404(conn, claim_no)
    rrow = get_reservation_or_404(conn, reservation_no)
    plan = day_plan(conn, d, pin=pin)
    from . import serializers as SER

    return {
        "claim": SER.claim_dict(conn, crow),
        "reservation": reservation_dict(conn, rrow),
        "plan": plan["plan"],
        "event_detail": {
            "op": "claim_reservation",
            "reservation_no": reservation_no,
            "claim_no": claim_no,
            "package_no": prow["package_no"],
            "courier_id": cid,
            "fixed_start_min": start,
            "entrance_id": rrow["entrance_id"],
        },
    }


# ---------------------------------------------------------------------------
# 与既有领件/签收/退回流程的挂钩
# ---------------------------------------------------------------------------

def on_claim_signed(conn: sqlite3.Connection, claim_no: str, now: str) -> dict[str, Any] | None:
    """签收成功后：把关联预约置为 signed；十分钟占用与固定入口继续保留在排程中。"""
    r = conn.execute(
        "SELECT * FROM reservations WHERE claim_no=?", (claim_no,)
    ).fetchone()
    if r is None:
        return None
    if r["status"] == RSV_FIXED:
        conn.execute(
            "UPDATE reservations SET status=?, signed_at=?, updated_at=? WHERE reservation_no=?",
            (RSV_SIGNED, now, now, r["reservation_no"]),
        )
        audit(conn, r["reservation_no"], "signed", {
            "claim_no": claim_no,
            "fixed_courier_id": r["fixed_courier_id"],
            "fixed_start_min": r["fixed_start_min"],
            "entrance_id": r["entrance_id"],
            "retained_occupancy_minutes": S.VISIT_MINUTES,
        })
    return reservation_dict(conn, get_reservation_or_404(conn, r["reservation_no"]))


def on_claim_returned(
    conn: sqlite3.Connection, claim_no: str, reason: str, now: str
) -> dict[str, Any] | None:
    """预约件领取后实物退回：解除该次固定安排并取消预约（释放占用）。"""
    r = conn.execute(
        "SELECT * FROM reservations WHERE claim_no=?", (claim_no,)
    ).fetchone()
    if r is None:
        return None
    if r["status"] == RSV_CANCELLED:
        return reservation_dict(conn, r)
    full_reason = f"领件单 {claim_no} 登记实物退回，固定安排解除、预约取消：{reason}"
    conn.execute(
        "UPDATE reservations SET status=?, cancel_kind=?, cancel_reason_code=?, cancel_reason=?, "
        "cancelled_at=?, updated_at=? WHERE reservation_no=?",
        (RSV_CANCELLED, CANCEL_RETURNED, "physical_return", full_reason, now, now,
         r["reservation_no"]),
    )
    audit(conn, r["reservation_no"], "cancelled_by_return", {
        "claim_no": claim_no,
        "reason": reason,
        "released_fixed_courier_id": r["fixed_courier_id"],
        "released_fixed_start_min": r["fixed_start_min"],
    })
    return reservation_dict(conn, get_reservation_or_404(conn, r["reservation_no"]))


# ---------------------------------------------------------------------------
# 门牌版发布后的预约联动
# ---------------------------------------------------------------------------

def on_version_published(conn: sqlite3.Connection, now: str, version_num: int) -> list[dict[str, Any]]:
    """新版门牌表提交后重估所有未终结预约。

    * 原预约入口仍是「唯一可送达去处且身份相同」（入口 id 不变、纯换号也算）：
      预约继续有效；
    * 失去该条件且尚未领走（booked）：取消承诺、说明原因、立即释放占用；
    * 已领取（fixed，领件单仍 active）：不取消手中实物的原领/退回条件，
      但原固定十分钟安排继续保留，不能把那段时间再承诺给别人；
    * 已签收（signed）：占用不因门牌版改变而释放（本函数不处理）。
    """
    rows = conn.execute(
        "SELECT * FROM reservations WHERE status IN (?, ?) ORDER BY reservation_no",
        (RSV_BOOKED, RSV_FIXED),
    ).fetchall()
    invalidations: list[dict[str, Any]] = []
    for r in rows:
        res = D.resolve(conn, [r["entrance_id"]])
        still_ok = res.complete and res.unique_destination == r["entrance_id"]
        if still_ok:
            continue
        view = D.resolution_view(conn, res)
        reason = (
            f"门牌表发布至第 {version_num} 版后，预约实体入口 {r['entrance_id']} "
            "不再是该件当前唯一可送达去处（可能已分拆/合并/撤除或被新链路替代），"
            "预约承诺取消。"
        )
        if r["status"] == RSV_BOOKED:
            conn.execute(
                "UPDATE reservations SET status=?, cancel_kind=?, cancel_reason_code=?, "
                "cancel_reason=?, cancelled_at=?, address_status='lost', "
                "address_reason_code=?, address_reason=?, address_checked_version=?, "
                "address_notice_at=?, updated_at=? WHERE reservation_no=?",
                (RSV_CANCELLED, CANCEL_ADDRESS, "entrance_no_longer_unique", reason, now,
                 "entrance_no_longer_unique", reason, version_num, now, now,
                 r["reservation_no"]),
            )
            audit(conn, r["reservation_no"], "address_changed_cancel", {
                "version_num": version_num,
                "entrance_id": r["entrance_id"],
                "resolution": view,
                "action": "commitment_cancelled_occupancy_released",
            })
            invalidations.append({
                "reservation_no": r["reservation_no"],
                "package_no": r["package_no"],
                "service_date": r["service_date"],
                "entrance_id": r["entrance_id"],
                "previous_status": RSV_BOOKED,
                "action": "cancelled_commitment_released",
                "reason_code": "entrance_no_longer_unique",
                "reason": reason,
                "resolution": view,
            })
        else:
            # 已在送件员手上：固定安排与时间段保留，等原领件单签收/退回。
            notice = reason + " 该件已领取，原固定上门安排在实物退回前继续保留，" \
                              "该十分钟时段不会再承诺给其他预约。"
            conn.execute(
                "UPDATE reservations SET address_status='lost', address_reason_code=?, "
                "address_reason=?, address_checked_version=?, address_notice_at=?, updated_at=? "
                "WHERE reservation_no=?",
                ("entrance_no_longer_unique_held", notice, version_num, now, now,
                 r["reservation_no"]),
            )
            audit(conn, r["reservation_no"], "address_changed_held", {
                "version_num": version_num,
                "entrance_id": r["entrance_id"],
                "claim_no": r["claim_no"],
                "fixed_courier_id": r["fixed_courier_id"],
                "fixed_start_min": r["fixed_start_min"],
                "resolution": view,
                "action": "fixed_slot_retained_until_return",
            })
            invalidations.append({
                "reservation_no": r["reservation_no"],
                "package_no": r["package_no"],
                "service_date": r["service_date"],
                "entrance_id": r["entrance_id"],
                "previous_status": RSV_FIXED,
                "claim_no": r["claim_no"],
                "fixed_courier_id": r["fixed_courier_id"],
                "fixed_start_min": r["fixed_start_min"],
                "action": "fixed_arrangement_retained_until_return",
                "reason_code": "entrance_no_longer_unique_held",
                "reason": notice,
                "resolution": view,
            })
    return invalidations


# 延迟导入以复用 serializers 中已有的 404 辅助（避免模块顶层循环依赖）。
def S_get_package_or_404(conn: sqlite3.Connection, package_no: str) -> sqlite3.Row:
    from . import serializers as SER

    return SER.get_package_or_404(conn, package_no)


def S_get_claim_or_404(conn: sqlite3.Connection, claim_no: str) -> sqlite3.Row:
    from . import serializers as SER

    return SER.get_claim_or_404(conn, claim_no)
