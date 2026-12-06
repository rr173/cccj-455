"""面单水损事故：临签 <-> 正式件号 的身份核对案件。

业务模型
--------
一次事故登记：事故编号、受影响正式件号全集（``packages.package_no``）、
等量且互不重复的临签（``incident_tags.tag_no``），以及每张临签按残存线索
给出的候选件号清单。组内实物与入柜记录确为同一批，只有对应关系未知，
因此任意时刻的状态都必须能扩展成**组内每个件号恰好用一次**的完整一一对应
（二分图完美匹配）。

关键规则
~~~~~~~~
* 开案 / 成批更正只有在候选图（连同已完成换签）仍存在至少一种完整对应时才生效；
* 查询时每张未换临签只列出「能出现在至少一种完整对应中」的件号——
  简单出现在原始候选清单里并不足够（:func:`possible_partners_map`）；
* 换签是强判定：柜员提交 ``(临签, 正式件号)`` 时，只有当前**所有**完整对应
  都把这两者配成同一对（该边是残图中唯一可能的伙伴）才登记，随后解除该件扣留；
* 已登记换签是完成的实物动作：临签置 ``swapped``、组内件位置置 ``released``，
  后续更正不能改写或重用它占据的位置；
* 开案事务内取消组内全部 ``booked`` 未领取预约（新取消口径
  ``case_detention / water_label_incident_hold``），运力随预约取消自动释放；
* 扣留由 ``incident_packages.hold_state='detained'`` 表达，领件 / 新建预约 /
  预约固定领件在各自写事务内调用 :func:`assert_not_detained` 拦截；
  门牌发布重算与去处确认不拦截，扣留期间照常办理。

所有写函数都在 ``main.execute_write`` 的 ``BEGIN IMMEDIATE`` 事务内调用，
并发的开案 / 更正 / 换签 / 领件由 SQLite 写锁排成唯一提交顺序，且每个动作
都在事务内重读最新状态后再判定。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import HTTPException

from . import domain as D
from . import reservations as R

INC_ACTIVE = "active"                # 尚有未换临签
INC_COMPLETED = "completed"          # 全部临签已换回

TAG_OPEN = "open"
TAG_SWAPPED = "swapped"

HOLD_DETAINED = "detained"
HOLD_RELEASED = "released"

# 开案取消未领取预约的新状态口径（reservations.cancel_kind / cancel_reason_code）。
CANCEL_CASE_HOLD = "case_detention"
HOLD_CANCEL_CODE = "water_label_incident_hold"


# ---------------------------------------------------------------------------
# 二分图完美匹配
# ---------------------------------------------------------------------------

def has_perfect_matching(
    left: list[str],
    right: list[str],
    adjacency: dict[str, list[str]],
) -> bool:
    """``left`` 与 ``right`` 等量时，是否存在覆盖全部左右点的完美匹配。

    用 Kuhn 增广路；本业务组规模很小（一次水损事故通常几件到几十件），
    递归深度不超过组数。邻接表中不在 ``right`` 集合内的边自动忽略。
    """
    if len(left) != len(right):
        return False
    right_set = set(right)
    match_right: dict[str, str] = {}  # 右点 -> 已配对左点

    def augment(t: str, seen: set[str]) -> bool:
        for p in adjacency.get(t, ()):  # 保留候选顺序，结果确定性
            if p not in right_set or p in seen:
                continue
            seen.add(p)
            owner = match_right.get(p)
            if owner is None or augment(owner, seen):
                match_right[p] = t
                return True
        return False

    for t in left:
        if not augment(t, set()):
            return False
    return True


def edge_in_some_perfect_matching(
    tag: str,
    package: str,
    tags: list[str],
    packages: list[str],
    candidates: dict[str, list[str]],
) -> bool:
    """强制边 ``(tag, package)`` 后，剩余残图是否仍有完美匹配。

    等价于该边出现在至少一种完整对应中。
    """
    if package not in candidates.get(tag, ()):
        return False
    rem_tags = [t for t in tags if t != tag]
    rem_packages = [p for p in packages if p != package]
    rem_set = set(rem_packages)
    adj = {
        t: [p for p in candidates.get(t, ()) if p in rem_set]
        for t in rem_tags
    }
    return has_perfect_matching(rem_tags, rem_packages, adj)


def possible_partners_map(
    tags: list[str],
    packages: list[str],
    candidates: dict[str, list[str]],
) -> dict[str, list[str]]:
    """每张临签「能出现在至少一种完整对应中」的件号（保持候选清单顺序）。"""
    result: dict[str, list[str]] = {}
    pkg_set = set(packages)
    for t in tags:
        partners = [
            p
            for p in candidates.get(t, ())
            if p in pkg_set
            and edge_in_some_perfect_matching(t, p, tags, packages, candidates)
        ]
        result[t] = partners
    return result


def forced_package_for(partners: list[str]) -> str | None:
    """该临签在所有完整对应中是否都配同一件；是则返回该件号。"""
    return partners[0] if len(partners) == 1 else None


# ---------------------------------------------------------------------------
# 读取 / 状态装载
# ---------------------------------------------------------------------------

def _loads(s: str | None) -> Any:
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        return s


def get_incident_or_404(conn: sqlite3.Connection, incident_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM incidents WHERE incident_no=?", (incident_no,)
    ).fetchone()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "incident_not_found",
                "message": f"事故案件 {incident_no} 不存在",
                "incident_no": incident_no,
            },
        )
    return row


def current_detention(conn: sqlite3.Connection, package_no: str) -> sqlite3.Row | None:
    """该件当前是否被某个案件扣留（``incident_packages.hold_state='detained'``）。

    返回 join 了案件主表的行；同一 package 至多一行 detained（部分唯一索引保证）。
    """
    return conn.execute(
        """
        SELECT ip.incident_no, ip.package_no, ip.ordinal, ip.hold_state,
               ip.swapped_tag_no, ip.swap_seq, ip.swapped_at,
               i.status AS incident_status, i.note AS incident_note,
               i.operator AS incident_operator, i.opened_at, i.completed_at
        FROM incident_packages ip
        JOIN incidents i ON i.incident_no = ip.incident_no
        WHERE ip.package_no=? AND ip.hold_state=?
        LIMIT 1
        """,
        (package_no, HOLD_DETAINED),
    ).fetchone()


def assert_not_detained(conn: sqlite3.Connection, package_no: str) -> None:
    """领件 / 新建预约 / 预约固定领件前的扣留闸门；命中即 409。"""
    det = current_detention(conn, package_no)
    if det is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "package_detained_by_incident",
                "message": f"件 {package_no} 正被水损事故案件 {det['incident_no']} 扣留核对身份，"
                "停止领取与新建上门预约；待临签换回正式件号、该件解除扣留后再按现有规则办理。",
                "package_no": package_no,
                "incident_no": det["incident_no"],
                "incident_status": det["incident_status"],
                "opened_at": det["opened_at"],
            },
        )


def load_residual(
    conn: sqlite3.Connection,
    incident_no: str,
    candidate_overrides: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """装载案件当前残图：未换临签 × 仍扣留件 × 当前（可覆盖）候选。

    已换签的临签 / 已释放的件位置从残图中移除——它们是不可改写的实物动作，
    完整对应 = 已登记换签（固定对）+ 残图的一种完美匹配。
    """
    pkg_rows = conn.execute(
        "SELECT package_no FROM incident_packages WHERE incident_no=? ORDER BY ordinal, rowid",
        (incident_no,),
    ).fetchall()
    all_packages = [r["package_no"] for r in pkg_rows]
    detained_packages = [
        r["package_no"]
        for r in conn.execute(
            "SELECT package_no FROM incident_packages "
            "WHERE incident_no=? AND hold_state=? ORDER BY ordinal, rowid",
            (incident_no, HOLD_DETAINED),
        ).fetchall()
    ]
    tag_rows = conn.execute(
        "SELECT tag_no, state, candidates_json FROM incident_tags "
        "WHERE incident_no=? ORDER BY ordinal, rowid",
        (incident_no,),
    ).fetchall()
    open_tags = [r["tag_no"] for r in tag_rows if r["state"] == TAG_OPEN]
    candidates: dict[str, list[str]] = {}
    for r in tag_rows:
        if r["state"] != TAG_OPEN:
            continue
        cands = _loads(r["candidates_json"]) or []
        candidates[r["tag_no"]] = [str(c) for c in cands]
    if candidate_overrides:
        candidates.update(candidate_overrides)
    return {
        "all_packages": all_packages,
        "packages": detained_packages,
        "tags": open_tags,
        "candidates": candidates,
    }


def audit(conn: sqlite3.Connection, incident_no: str, op: str, detail: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO incident_audit(incident_no, at, op, detail_json) VALUES (?, ?, ?, ?)",
        (incident_no, D.now_iso(), op, json.dumps(detail, ensure_ascii=False)),
    )


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def incident_dict(conn: sqlite3.Connection, inc: sqlite3.Row) -> dict[str, Any]:
    no = inc["incident_no"]
    pkg_rows = conn.execute(
        "SELECT * FROM incident_packages WHERE incident_no=? ORDER BY ordinal, rowid",
        (no,),
    ).fetchall()
    tag_rows = conn.execute(
        "SELECT * FROM incident_tags WHERE incident_no=? ORDER BY ordinal, rowid",
        (no,),
    ).fetchall()
    swap_rows = conn.execute(
        "SELECT * FROM incident_swaps WHERE incident_no=? ORDER BY id",
        (no,),
    ).fetchall()
    audit_rows = conn.execute(
        "SELECT at, op, detail_json FROM incident_audit WHERE incident_no=? ORDER BY id",
        (no,),
    ).fetchall()

    residual = load_residual(conn, no)
    possible = possible_partners_map(
        residual["tags"], residual["packages"], residual["candidates"]
    ) if residual["tags"] else {}
    complete = (
        has_perfect_matching(residual["tags"], residual["packages"], residual["candidates"])
        if residual["tags"]
        else True
    )

    packages_out: list[dict[str, Any]] = []
    for p in pkg_rows:
        prow = conn.execute(
            "SELECT status, paper_number FROM packages WHERE package_no=?",
            (p["package_no"],),
        ).fetchone()
        packages_out.append(
            {
                "package_no": p["package_no"],
                "ordinal": p["ordinal"],
                "hold_state": p["hold_state"],
                "detained": p["hold_state"] == HOLD_DETAINED,
                "swapped_tag_no": p["swapped_tag_no"],
                "swap_seq": p["swap_seq"],
                "swapped_at": p["swapped_at"],
                "package_status": prow["status"] if prow else None,
                "paper_number": prow["paper_number"] if prow else None,
            }
        )

    tags_out: list[dict[str, Any]] = []
    for t in tag_rows:
        cands = [str(c) for c in (_loads(t["candidates_json"]) or [])]
        revisions = [
            {
                "revision": r["revision"],
                "candidate_package_nos": [str(c) for c in (_loads(r["candidates_json"]) or [])],
                "reason": r["reason"],
                "operator": r["operator"],
                "seq": r["seq"],
                "created_at": r["created_at"],
            }
            for r in conn.execute(
                "SELECT revision, candidates_json, reason, operator, seq, created_at "
                "FROM incident_candidate_revisions WHERE incident_no=? AND tag_no=? "
                "ORDER BY revision",
                (no, t["tag_no"]),
            ).fetchall()
        ]
        partners = possible.get(t["tag_no"], []) if t["state"] == TAG_OPEN else []
        tags_out.append(
            {
                "tag_no": t["tag_no"],
                "ordinal": t["ordinal"],
                "state": t["state"],
                "candidate_package_nos": cands,
                "clue_note": t["clue_note"],
                # 查询口径：只含能出现在至少一种完整对应中的件号。
                "possible_package_nos": partners,
                "forced_package_no": forced_package_for(partners),
                "swapped_package_no": t["swapped_package_no"],
                "swap_seq": t["swap_seq"],
                "swapped_at": t["swapped_at"],
                "revisions": revisions,
                "created_at": t["created_at"],
                "updated_at": t["updated_at"],
            }
        )

    swaps_out = [
        {
            "tag_no": s["tag_no"],
            "package_no": s["package_no"],
            "operation_id": s["operation_id"],
            "operator": s["operator"],
            "note": s["note"],
            "seq": s["seq"],
            "created_at": s["created_at"],
        }
        for s in swap_rows
    ]

    # 开案时按新口径取消的未领取预约（历史可查，原因记明案件编号）。
    pkg_nos = [p["package_no"] for p in pkg_rows]
    cancelled_reservations: list[dict[str, Any]] = []
    if pkg_nos:
        placeholders = ",".join("?" for _ in pkg_nos)
        for r in conn.execute(
            f"SELECT reservation_no, package_no, service_date, status, cancel_kind, "
            f"cancel_reason_code, cancel_reason, cancelled_at FROM reservations "
            f"WHERE cancel_kind=? AND package_no IN ({placeholders}) "
            f"ORDER BY cancelled_at, reservation_no",
            (CANCEL_CASE_HOLD, *pkg_nos),
        ).fetchall():
            cancelled_reservations.append(dict(r))

    return {
        "incident_no": no,
        "operator": inc["operator"],
        "note": inc["note"],
        "status": inc["status"],
        "group_size": inc["group_size"],
        "open_seq": inc["open_seq"],
        "opened_at": inc["opened_at"],
        "completed_at": inc["completed_at"],
        "matching": {
            "complete_one_to_one": complete,
            "open_tag_count": len(residual["tags"]),
            "detained_package_count": len(residual["packages"]),
            "swapped_count": len(swap_rows),
        },
        "package_nos": [p["package_no"] for p in pkg_rows],
        "packages": packages_out,
        "tags": tags_out,
        "swaps": swaps_out,
        "cancelled_reservations": cancelled_reservations,
        "audit": [
            {"at": a["at"], "op": a["op"], "detail": _loads(a["detail_json"])}
            for a in audit_rows
        ],
    }


def list_incidents(
    conn: sqlite3.Connection,
    package_no: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM incidents WHERE 1=1"
    params: list[Any] = []
    if status:
        if status not in (INC_ACTIVE, INC_COMPLETED):
            raise HTTPException(
                status_code=422,
                detail={"code": "bad_incident_status", "message": f"未知案件状态 {status}"},
            )
        sql += " AND status=?"
        params.append(status)
    if package_no:
        sql += " AND incident_no IN (SELECT incident_no FROM incident_packages WHERE package_no=?)"
        params.append(package_no.strip())
    sql += " ORDER BY open_seq, incident_no"
    rows = conn.execute(sql, params).fetchall()
    return [incident_dict(conn, r) for r in rows]


def package_incident_view(conn: sqlite3.Connection, package_no: str) -> dict[str, Any]:
    """按件查：当前是否扣留、对应哪个案件，以及该件在各案件中的组内位置历史。"""
    det = current_detention(conn, package_no)
    memberships = [
        {
            "incident_no": r["incident_no"],
            "hold_state": r["hold_state"],
            "detained": r["hold_state"] == HOLD_DETAINED,
            "swapped_tag_no": r["swapped_tag_no"],
            "swap_seq": r["swap_seq"],
            "swapped_at": r["swapped_at"],
            "incident_status": r["incident_status"],
            "opened_at": r["opened_at"],
            "completed_at": r["completed_at"],
        }
        for r in conn.execute(
            """
            SELECT ip.incident_no, ip.hold_state, ip.swapped_tag_no, ip.swap_seq,
                   ip.swapped_at, i.status AS incident_status, i.opened_at, i.completed_at
            FROM incident_packages ip JOIN incidents i ON i.incident_no=ip.incident_no
            WHERE ip.package_no=? ORDER BY i.open_seq, ip.ordinal
            """,
            (package_no,),
        ).fetchall()
    ]
    return {
        "package_no": package_no,
        "detained": det is not None,
        "current_detention": dict(det) if det is not None else None,
        "incident_memberships": memberships,
    }


# ---------------------------------------------------------------------------
# 开案
# ---------------------------------------------------------------------------

def _normalize_candidate_list(raw: list[str], *, tag_no: str) -> list[str]:
    cands = [c.strip() for c in raw if c is not None and str(c).strip()]
    if not cands:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "empty_candidate_list",
                "message": f"临签 {tag_no} 的候选件号清单不能为空；至少给出一条残存线索对应的件号",
                "tag_no": tag_no,
            },
        )
    if len(set(cands)) != len(cands):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "duplicate_candidate_package",
                "message": f"临签 {tag_no} 的候选清单里有重复件号，请去重后再登记",
                "tag_no": tag_no,
                "candidate_package_nos": cands,
            },
        )
    return cands


def cancel_booked_reservations_for_group(
    conn: sqlite3.Connection,
    incident_no: str,
    package_nos: list[str],
    now: str,
    seq: int,
) -> list[dict[str, Any]]:
    """开案事务内取消组内全部「未领取（booked）」预约并释放运力、记明原因。

    fixed/signed 预约对应已被领走 / 已签收的件，而开案资格要求件仍在柜，
    故组内不可能存在这类有效预约；这里只处理 booked。
    """
    if not package_nos:
        return []
    placeholders = ",".join("?" for _ in package_nos)
    rows = conn.execute(
        f"SELECT * FROM reservations WHERE package_no IN ({placeholders}) AND status=?",
        (*package_nos, R.RSV_BOOKED),
    ).fetchall()
    cancelled: list[dict[str, Any]] = []
    reason = (
        f"水损事故 {incident_no} 开案：整组实物扣留核对临签与正式件号对应关系，"
        f"原未领取上门预约取消、运力释放（开案受理 seq={seq}）；旧预约不恢复，"
        "身份核清换回后如需上门请按届时去处重新预约。"
    )
    for r in rows:
        conn.execute(
            "UPDATE reservations SET status=?, cancel_kind=?, cancel_reason_code=?, "
            "cancel_reason=?, cancelled_at=?, updated_at=? WHERE reservation_no=?",
            (R.RSV_CANCELLED, CANCEL_CASE_HOLD, HOLD_CANCEL_CODE, reason, now, now,
             r["reservation_no"]),
        )
        R.audit(
            conn,
            r["reservation_no"],
            "cancelled_by_incident_hold",
            {
                "incident_no": incident_no,
                "package_no": r["package_no"],
                "service_date": r["service_date"],
                "previous_status": R.RSV_BOOKED,
                "reason_code": HOLD_CANCEL_CODE,
                "reason": reason,
                "open_seq": seq,
                "action": "commitment_cancelled_capacity_released",
            },
        )
        cancelled.append(
            {
                "reservation_no": r["reservation_no"],
                "package_no": r["package_no"],
                "service_date": r["service_date"],
                "entrance_id": r["entrance_id"],
                "window_start_min": r["window_start_min"],
                "window_end_min": r["window_end_min"],
                "status": R.RSV_CANCELLED,
                "cancel_kind": CANCEL_CASE_HOLD,
                "cancel_reason_code": HOLD_CANCEL_CODE,
                "cancel_reason": reason,
                "cancelled_at": now,
            }
        )
    return cancelled


def open_incident(conn: sqlite3.Connection, body: Any) -> dict[str, Any]:
    inc_no = body.incident_no.strip()
    if not inc_no:
        raise HTTPException(
            status_code=422, detail={"code": "blank_incident_no", "message": "事故编号不能为空"}
        )
    if conn.execute(
        "SELECT 1 FROM incidents WHERE incident_no=?", (inc_no,)
    ).fetchone() is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "incident_exists",
                "message": f"事故编号 {inc_no} 已开案；同一事故请用原 operation_id 重放，"
                "或使用新的事故编号登记新事故。",
                "incident_no": inc_no,
            },
        )

    package_nos = [p.strip() for p in body.package_nos]
    if len(set(package_nos)) != len(package_nos):
        raise HTTPException(
            status_code=422,
            detail={"code": "duplicate_case_package", "message": "受影响正式件号全集内不能重复"},
        )
    tag_nos = [t.tag_no.strip() for t in body.tags]
    if len(set(tag_nos)) != len(tag_nos):
        raise HTTPException(
            status_code=422,
            detail={"code": "duplicate_tag", "message": "本批临签编号必须互不重复"},
        )
    if len(package_nos) != len(tag_nos):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "tag_package_count_mismatch",
                "message": f"正式件号全集有 {len(package_nos)} 件，临签登记了 {len(tag_nos)} 张；"
                "组内等量且一一对应，两者数量必须相等",
                "package_count": len(package_nos),
                "tag_count": len(tag_nos),
            },
        )

    # 临签编号全局唯一：实物临签不跨案件复用。
    for tn in tag_nos:
        owner = conn.execute(
            "SELECT incident_no FROM incident_tags WHERE tag_no=?", (tn,)
        ).fetchone()
        if owner is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "incident_tag_reused",
                    "message": f"临签编号 {tn} 已用于案件 {owner['incident_no']}；"
                    "请为新事故使用新的临签编号",
                    "tag_no": tn,
                    "existing_incident_no": owner["incident_no"],
                },
            )

    pkg_set = set(package_nos)
    tag_specs: list[tuple[str, list[str], str | None]] = []
    candidates_map: dict[str, list[str]] = {}
    for t in body.tags:
        tn = t.tag_no.strip()
        cands = _normalize_candidate_list(t.candidate_package_nos, tag_no=tn)
        outside = [c for c in cands if c not in pkg_set]
        if outside:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "candidate_not_in_case_package_set",
                    "message": f"临签 {tn} 的候选件号 {outside} 不在本案登记的受影响正式件号全集内；"
                    "组内实物与入柜记录为同一批，候选只能来自该全集",
                    "tag_no": tn,
                    "outside_candidate_package_nos": outside,
                    "case_package_nos": package_nos,
                },
            )
        clue = (t.clue or "").strip() or None
        tag_specs.append((tn, cands, clue))
        candidates_map[tn] = cands

    # 入案资格：件存在、仍在柜（待确认/可领）、未签收、无有效领件单、未被其他案件扣留。
    from . import serializers as SER

    eligibility: list[dict[str, Any]] = []
    for pno in package_nos:
        prow = SER.get_package_or_404(conn, pno)
        if prow["status"] == D.PKG_SIGNED:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "package_signed_not_eligible",
                    "message": f"件 {pno} 已签收，不能纳入水损案件",
                    "package_no": pno,
                    "current_status": prow["status"],
                },
            )
        if prow["status"] == D.PKG_HELD:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "package_not_in_cabinet",
                    "message": f"件 {pno} 当前在送件员手上（已领取），不是仍在柜件，不能纳入本案",
                    "package_no": pno,
                    "current_status": prow["status"],
                },
            )
        if prow["status"] not in (D.PKG_AWAIT, D.PKG_READY):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "package_not_in_cabinet",
                    "message": f"件 {pno} 当前状态 {prow['status']}，只有仍在柜、未签收的件可入案",
                    "package_no": pno,
                    "current_status": prow["status"],
                },
            )
        active_claim = conn.execute(
            "SELECT claim_no, courier_id FROM claims WHERE package_no=? AND status=?",
            (pno, D.CLAIM_ACTIVE),
        ).fetchone()
        if active_claim is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "package_has_active_claim",
                    "message": f"件 {pno} 已有有效领件单 {active_claim['claim_no']}"
                    f"（{active_claim['courier_id']}），实物不在柜内，不能纳入案件",
                    "package_no": pno,
                    "active_claim_no": active_claim["claim_no"],
                },
            )
        det = current_detention(conn, pno)
        if det is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "package_detained_by_another_incident",
                    "message": f"件 {pno} 已被案件 {det['incident_no']} 扣留；"
                    "只能纳入当前未被其他案件扣留的件",
                    "package_no": pno,
                    "existing_incident_no": det["incident_no"],
                },
            )
        eligibility.append({"package_no": pno, "status": prow["status"]})

    # 核心生效条件：初始候选图必须存在完整一一对应。
    if not has_perfect_matching(tag_nos, package_nos, candidates_map):
        possible = possible_partners_map(tag_nos, package_nos, candidates_map)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "incident_no_complete_matching",
                "message": "登记的候选清单无法在「每个正式件号恰好用一次」下构成完整一一对应；"
                "开案不生效、未写入任何案件。请按残存线索补全/更正候选后用新操作编号重试。",
                "incident_no": inc_no,
                "tag_count": len(tag_nos),
                "package_count": len(package_nos),
                "candidates": [
                    {"tag_no": tn, "candidate_package_nos": cands,
                     "possible_package_nos": possible.get(tn, [])}
                    for tn, cands, _ in tag_specs
                ],
            },
        )

    now = D.now_iso()
    seq = _next_seq(conn)
    conn.execute(
        "INSERT INTO incidents(incident_no, operator, note, group_size, status, open_seq, "
        "opened_at, completed_at) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
        (inc_no, body.operator or "counter-01", (body.note or "").strip() or None,
         len(package_nos), INC_ACTIVE, seq, now),
    )
    for i, pno in enumerate(package_nos):
        conn.execute(
            "INSERT INTO incident_packages(incident_no, package_no, ordinal, hold_state, "
            "swapped_tag_no, swap_seq, swapped_at) VALUES (?, ?, ?, ?, NULL, NULL, NULL)",
            (inc_no, pno, i, HOLD_DETAINED),
        )
    for i, (tn, cands, clue) in enumerate(tag_specs):
        conn.execute(
            "INSERT INTO incident_tags(incident_no, tag_no, ordinal, state, candidates_json, "
            "clue_note, swapped_package_no, swap_seq, swapped_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)",
            (inc_no, tn, i, TAG_OPEN, json.dumps(cands, ensure_ascii=False), clue, now, now),
        )
        # revision 0：开案初始候选清单与线索。
        conn.execute(
            "INSERT INTO incident_candidate_revisions(incident_no, tag_no, revision, "
            "candidates_json, reason, operator, seq, created_at) VALUES (?, ?, 0, ?, ?, ?, ?, ?)",
            (inc_no, tn, json.dumps(cands, ensure_ascii=False),
             clue or "开案时按残存线索登记初始候选清单", body.operator or "counter-01", seq, now),
        )

    cancelled = cancel_booked_reservations_for_group(conn, inc_no, package_nos, now, seq)
    audit(
        conn, inc_no, "open_incident",
        {
            "incident_no": inc_no,
            "package_nos": package_nos,
            "tags": [
                {"tag_no": tn, "candidate_package_nos": cands, "clue": clue}
                for tn, cands, clue in tag_specs
            ],
            "open_seq": seq,
            "cancelled_reservation_nos": [c["reservation_no"] for c in cancelled],
            "eligibility": eligibility,
        },
    )

    inc_row = get_incident_or_404(conn, inc_no)
    return {
        "incident": incident_dict(conn, inc_row),
        "cancelled_reservations": cancelled,
        "event_detail": {
            "op": "open_incident",
            "incident_no": inc_no,
            "group_size": len(package_nos),
            "cancelled_reservation_count": len(cancelled),
            "open_seq": seq,
        },
    }


# ---------------------------------------------------------------------------
# 成批更正候选清单
# ---------------------------------------------------------------------------

def correct_candidates(conn: sqlite3.Connection, incident_no: str, body: Any) -> dict[str, Any]:
    inc = get_incident_or_404(conn, incident_no)

    items = body.corrections
    seen_tags: set[str] = set()
    overrides: dict[str, list[str]] = {}
    normalized: list[tuple[str, list[str], str]] = []
    for item in items:
        tn = item.tag_no.strip()
        if tn in seen_tags:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "duplicate_correction_tag",
                    "message": f"同一批更正里临签 {tn} 出现了多次，请合并为一条",
                    "tag_no": tn,
                },
            )
        seen_tags.add(tn)
        tag_row = conn.execute(
            "SELECT * FROM incident_tags WHERE incident_no=? AND tag_no=?",
            (incident_no, tn),
        ).fetchone()
        if tag_row is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "incident_tag_not_found",
                    "message": f"案件 {incident_no} 下没有临签 {tn}",
                    "incident_no": incident_no,
                    "tag_no": tn,
                },
            )
        if tag_row["state"] == TAG_SWAPPED:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "tag_already_swapped_candidates_locked",
                    "message": f"临签 {tn} 已换回正式件号 {tag_row['swapped_package_no']}，"
                    "换签是已完成的实物动作，候选清单冻结、不能再更正；"
                    "它占据的组内位置也不能被后续更正重用。",
                    "tag_no": tn,
                    "swapped_package_no": tag_row["swapped_package_no"],
                    "swap_seq": tag_row["swap_seq"],
                },
            )
        cands = _normalize_candidate_list(item.candidate_package_nos, tag_no=tn)
        reason = item.reason.strip()
        if len(reason) < 2:
            raise HTTPException(
                status_code=422,
                detail={"code": "correction_reason_required",
                        "message": "每条候选更正都必须填写线索或更正原因（至少 2 个字符）"},
            )
        case_pkgs = {
            r["package_no"]
            for r in conn.execute(
                "SELECT package_no FROM incident_packages WHERE incident_no=?",
                (incident_no,),
            ).fetchall()
        }
        outside = [c for c in cands if c not in case_pkgs]
        if outside:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "candidate_not_in_case_package_set",
                    "message": f"临签 {tn} 的候选件号 {outside} 不在本案正式件号全集内",
                    "tag_no": tn,
                    "outside_candidate_package_nos": outside,
                },
            )
        # 已被先前换签占据的组内位置不能出现在新候选里。
        released = {
            r["package_no"]
            for r in conn.execute(
                "SELECT package_no FROM incident_packages "
                "WHERE incident_no=? AND hold_state=?",
                (incident_no, HOLD_RELEASED),
            ).fetchall()
        }
        reused = [c for c in cands if c in released]
        if reused:
            swap = conn.execute(
                "SELECT tag_no, seq FROM incident_swaps WHERE incident_no=? AND package_no=?",
                (incident_no, reused[0]),
            ).fetchone()
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "correction_reuses_swapped_position",
                    "message": f"更正候选包含 {reused}，这些件号位置已由完成的换签"
                    f"（临签 {swap['tag_no'] if swap else '?'}，受理 seq="
                    f"{swap['seq'] if swap else '?'}）占据，不能改写或重用。",
                    "tag_no": tn,
                    "reused_package_nos": reused,
                    "occupied_by_tag_no": swap["tag_no"] if swap else None,
                },
            )
        overrides[tn] = cands
        normalized.append((tn, cands, reason))

    # 用「更正后候选 + 既有换签固定对」重算完整对应可行性。
    residual = load_residual(conn, incident_no, candidate_overrides=overrides)
    if not has_perfect_matching(residual["tags"], residual["packages"], residual["candidates"]):
        proposed_possible = possible_partners_map(
            residual["tags"], residual["packages"], residual["candidates"]
        )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "candidate_correction_no_complete_matching",
                "message": "本次成批更正后，连同已完成换签在内不再存在完整的一一对应；"
                "更正整批不生效，原候选清单与留痕保持不变。请调整候选或补充线索后重试。",
                "incident_no": incident_no,
                "proposed": [
                    {"tag_no": tn, "candidate_package_nos": cands,
                     "possible_package_nos": proposed_possible.get(tn, [])}
                    for tn, cands, _ in normalized
                ],
                "residual_open_tags": residual["tags"],
                "residual_packages": residual["packages"],
            },
        )

    # 落库更正，逐张追加候选版本留痕。
    now = D.now_iso()
    seq = _next_seq(conn)
    corrected: list[dict[str, Any]] = []
    for tn, cands, reason in normalized:
        prev = conn.execute(
            "SELECT COALESCE(MAX(revision), -1) AS r FROM incident_candidate_revisions "
            "WHERE incident_no=? AND tag_no=?",
            (incident_no, tn),
        ).fetchone()["r"]
        revision = int(prev) + 1
        conn.execute(
            "UPDATE incident_tags SET candidates_json=?, clue_note=?, updated_at=? "
            "WHERE incident_no=? AND tag_no=?",
            (json.dumps(cands, ensure_ascii=False), reason, now, incident_no, tn),
        )
        conn.execute(
            "INSERT INTO incident_candidate_revisions(incident_no, tag_no, revision, "
            "candidates_json, reason, operator, seq, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (incident_no, tn, revision, json.dumps(cands, ensure_ascii=False),
             reason, body.operator or "counter-01", seq, now),
        )
        corrected.append(
            {"tag_no": tn, "revision": revision, "candidate_package_nos": cands, "reason": reason}
        )

    # 更正后每张未换临签的「可出现在至少一种完整对应中」的件号快照，一并留痕。
    final_residual = load_residual(conn, incident_no)
    final_possible = possible_partners_map(
        final_residual["tags"], final_residual["packages"], final_residual["candidates"]
    )
    audit(
        conn, incident_no, "correct_candidates",
        {"corrections": corrected, "seq": seq,
         "operator": body.operator or "counter-01",
         "possible_after": final_possible},
    )

    inc_row = get_incident_or_404(conn, incident_no)
    return {
        "incident": incident_dict(conn, inc_row),
        "corrected_tags": corrected,
        "possible_after": final_possible,
        "event_detail": {
            "op": "correct_incident_candidates",
            "incident_no": incident_no,
            "corrected_tag_count": len(corrected),
            "seq": seq,
        },
    }


# ---------------------------------------------------------------------------
# 换签（强唯一判定 + 解除该件扣留）
# ---------------------------------------------------------------------------

def swap_tag(conn: sqlite3.Connection, incident_no: str, body: Any) -> dict[str, Any]:
    inc = get_incident_or_404(conn, incident_no)
    tn = body.tag_no.strip()
    pno = body.package_no.strip()

    tag = conn.execute(
        "SELECT * FROM incident_tags WHERE incident_no=? AND tag_no=?",
        (incident_no, tn),
    ).fetchone()
    if tag is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "incident_tag_not_found",
                    "message": f"案件 {incident_no} 下没有临签 {tn}",
                    "incident_no": incident_no, "tag_no": tn},
        )
    if tag["state"] == TAG_SWAPPED:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "tag_already_swapped",
                "message": f"临签 {tn} 已换回正式件号 {tag['swapped_package_no']}"
                f"（受理 seq={tag['swap_seq']}）；换签是已完成的实物动作，不能重复登记或改写。"
                "若该件再次发生事故，请用新案件登记。",
                "tag_no": tn,
                "swapped_package_no": tag["swapped_package_no"],
                "swap_seq": tag["swap_seq"],
            },
        )

    membership = conn.execute(
        "SELECT * FROM incident_packages WHERE incident_no=? AND package_no=?",
        (incident_no, pno),
    ).fetchone()
    if membership is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "package_not_in_incident_set",
                "message": f"拟换回的正式件号 {pno} 不在案件 {incident_no} 登记的受影响全集内",
                "incident_no": incident_no,
                "requested_package_no": pno,
                "case_package_nos": [
                    r["package_no"]
                    for r in conn.execute(
                        "SELECT package_no FROM incident_packages WHERE incident_no=? ORDER BY ordinal",
                        (incident_no,),
                    ).fetchall()
                ],
            },
        )
    if membership["hold_state"] == HOLD_RELEASED:
        occupant = conn.execute(
            "SELECT tag_no, seq FROM incident_swaps WHERE incident_no=? AND package_no=?",
            (incident_no, pno),
        ).fetchone()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "package_position_already_swapped",
                "message": f"件号 {pno} 的组内位置已由临签 {occupant['tag_no'] if occupant else '?'} "
                f"换签占据（seq={occupant['seq'] if occupant else '?'}），不能再配给其他临签。",
                "package_no": pno,
                "occupied_by_tag_no": occupant["tag_no"] if occupant else None,
            },
        )

    # 当前所有完整对应（已换签固定对 + 残图完美匹配）对该临签的可能伙伴。
    residual = load_residual(conn, incident_no)
    possible = possible_partners_map(
        residual["tags"], residual["packages"], residual["candidates"]
    )
    partners = possible.get(tn, [])
    if pno not in partners:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "swap_pair_not_in_complete_matching",
                "message": f"临签 {tn} 拟换回 {pno}，但在把已完成换签一并考虑后，"
                "没有任何完整一一对应支持这一配对；不能登记换签。",
                "incident_no": incident_no,
                "tag_no": tn,
                "requested_package_no": pno,
                "current_candidate_package_nos": _loads(tag["candidates_json"]),
                "possible_package_nos": partners,
                "forced_package_no": forced_package_for(partners),
                "matching": {"complete_one_to_one": has_perfect_matching(
                    residual["tags"], residual["packages"], residual["candidates"])},
            },
        )
    if len(partners) != 1:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "swap_pair_not_unanimous",
                "message": f"临签 {tn} 当前在多种完整对应中可配 {partners}；"
                "只有所有完整对应都把它与同一件号配成一对时才能换签。"
                "请凭新线索成批更正候选清单，使整组对应唯一后再提交。",
                "incident_no": incident_no,
                "tag_no": tn,
                "requested_package_no": pno,
                "possible_package_nos": partners,
                "forced_package_no": None,
            },
        )
    forced = partners[0]
    if forced != pno:  # 理论上被上面的分支覆盖，双保险
        raise HTTPException(
            status_code=409,
            detail={"code": "swap_pair_not_forced", "tag_no": tn,
                    "requested_package_no": pno, "forced_package_no": forced},
        )

    now = D.now_iso()
    seq = _next_seq(conn)
    note = (body.note or "").strip() or None
    operator = body.operator or "counter-01"
    conn.execute(
        "INSERT INTO incident_swaps(incident_no, tag_no, package_no, operation_id, "
        "operator, note, seq, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (incident_no, tn, pno, body.operation_id, operator, note, seq, now),
    )
    conn.execute(
        "UPDATE incident_tags SET state=?, swapped_package_no=?, swap_seq=?, swapped_at=?, "
        "updated_at=? WHERE incident_no=? AND tag_no=?",
        (TAG_SWAPPED, pno, seq, now, now, incident_no, tn),
    )
    # 解除该件扣留：该件此后按届时去处与现有领件规则继续办理（去处仍待确认则仍不能直接领）。
    conn.execute(
        "UPDATE incident_packages SET hold_state=?, swapped_tag_no=?, swap_seq=?, swapped_at=? "
        "WHERE incident_no=? AND package_no=?",
        (HOLD_RELEASED, tn, seq, now, incident_no, pno),
    )
    remaining = conn.execute(
        "SELECT COUNT(*) AS n FROM incident_tags WHERE incident_no=? AND state=?",
        (incident_no, TAG_OPEN),
    ).fetchone()["n"]
    completed_at = None
    if int(remaining) == 0:
        completed_at = now
        conn.execute(
            "UPDATE incidents SET status=?, completed_at=? WHERE incident_no=?",
            (INC_COMPLETED, completed_at, incident_no),
        )
    audit(
        conn, incident_no, "swap_tag",
        {"tag_no": tn, "package_no": pno, "seq": seq, "operator": operator,
         "note": note, "case_completed": completed_at is not None,
         "remaining_open_tags": int(remaining)},
    )

    inc_row = get_incident_or_404(conn, incident_no)
    swap_row = conn.execute(
        "SELECT * FROM incident_swaps WHERE incident_no=? AND tag_no=?",
        (incident_no, tn),
    ).fetchone()
    return {
        "incident": incident_dict(conn, inc_row),
        "swap": {
            "tag_no": swap_row["tag_no"],
            "package_no": swap_row["package_no"],
            "operation_id": swap_row["operation_id"],
            "operator": swap_row["operator"],
            "note": swap_row["note"],
            "seq": swap_row["seq"],
            "created_at": swap_row["created_at"],
        },
        "released_package_no": pno,
        "case_completed": completed_at is not None,
        "event_detail": {
            "op": "swap_incident_tag",
            "incident_no": incident_no,
            "tag_no": tn,
            "package_no": pno,
            "seq": seq,
            "released_package_no": pno,
            "case_completed": completed_at is not None,
            "remaining_open_tags": int(remaining),
        },
    }


def _next_seq(conn: sqlite3.Connection) -> int:
    """预读下一个受理序号（仅在已持有 BEGIN IMMEDIATE 写锁的事务内调用）。"""
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM event_log").fetchone()
    return int(row["n"])
