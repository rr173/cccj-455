"""门牌版本校验、接替关系追踪与件的去处判定。

这里集中实现题目中的核心业务规则：

* 每版门牌表内 ``入口 <-> 门牌`` 双射；
* 撤除入口可带 0/1/多个接替入口，多个旧入口可合并到同一入口；
* 已撤除的入口身份不能再次启用；
* 件的候选在入柜当次冻结，之后新出现的同号门牌不加入；
* 沿历次接替边追踪当前去处，路径汇聚去重；
* 原入口缺失或路径止于无接替的撤除入口 => 存在缺口；
* 汇聚到唯一在用入口且无缺口 => 自动可领；
* 候选完整但多于一个 => 柜员只能在候选中指定；
  存在缺口 => 可凭独立确认指定任意在用入口并留说明。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

import sqlite3

# 件状态
PKG_AWAIT = "awaiting_confirmation"   # 多去处或缺去处，待柜员确认
PKG_READY = "claimable"               # 唯一在用去处且无缺口，可领
PKG_HELD = "claimed"                   # 已被领件员拿走，有效领件单在身
PKG_SIGNED = "signed"                  # 已签收（终态）

# 领件单状态
CLAIM_ACTIVE = "active"
CLAIM_SIGNED = "signed"
CLAIM_RETURNED = "returned"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def payload_hash(op_type: str, payload: dict[str, Any]) -> str:
    """对写请求内容做规范化哈希（与键顺序/空白无关）。"""
    canonical = json.dumps(
        {"op": op_type, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def new_claim_no() -> str:
    import uuid

    return "CLM-" + uuid.uuid4().hex[:12].upper()


# ---------------------------------------------------------------------------
# 版本与图查询
# ---------------------------------------------------------------------------

def latest_version_num(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(version_num), 0) AS v FROM versions").fetchone()
    return int(row["v"])


def version_map(conn: sqlite3.Connection, version_num: int) -> dict[str, str]:
    """某版 ``入口 -> 门牌`` 映射；version_num=0 时为空表。"""
    if not version_num:
        return {}
    rows = conn.execute(
        "SELECT entrance_id, house_number FROM version_entries WHERE version_num=?",
        (version_num,),
    ).fetchall()
    return {r["entrance_id"]: r["house_number"] for r in rows}


def current_map(conn: sqlite3.Connection) -> dict[str, str]:
    return version_map(conn, latest_version_num(conn))


@dataclass
class Resolution:
    roots: list[str] = field(default_factory=list)
    destinations: list[str] = field(default_factory=list)   # 去重排序后的在用终点
    gaps: list[dict[str, Any]] = field(default_factory=list)  # 缺口说明
    traversed: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """找到过原入口且每条路径都落到在用入口（无缺口）。"""
        return bool(self.roots) and not self.gaps

    @property
    def unique_destination(self) -> str | None:
        return self.destinations[0] if len(self.destinations) == 1 else None

    def auto_claimable(self) -> bool:
        return self.complete and self.unique_destination is not None


def resolve(
    conn: sqlite3.Connection,
    roots: Iterable[str],
    up_to_version: int | None = None,
) -> Resolution:
    """从一组起点沿全部（或截至某版的）接替边追踪当前去处。

    终点判定以 ``up_to_version``（默认现行最新版）的门牌表为准：
    终点在该版表中 => 在用去处；否则它是无接替的撤除入口 => 缺口。
    """
    root_list = [r for r in roots if r]
    horizon = latest_version_num(conn) if up_to_version is None else up_to_version
    active = version_map(conn, horizon)

    edges: dict[str, list[str]] = {}
    edge_rows = conn.execute(
        """
        SELECT removed_entrance_id, successor_entrance_id, version_num
        FROM succession_edges
        ORDER BY id
        """
    ).fetchall()
    for r in edge_rows:
        if up_to_version is not None and r["version_num"] > up_to_version:
            continue
        edges.setdefault(r["removed_entrance_id"], []).append(r["successor_entrance_id"])

    destinations: set[str] = set()
    gaps: list[dict[str, Any]] = []
    seen_gap: set[str] = set()
    traversed: set[str] = set()

    for root in root_list:
        stack: list[tuple[str, list[str]]] = [(root, [root])]
        visited: set[str] = set()
        while stack:
            node, path = stack.pop()
            if node in visited:
                continue
            visited.add(node)
            traversed.add(node)
            successors = edges.get(node)
            if successors:
                for succ in successors:
                    stack.append((succ, [*path, succ]))
            elif node in active:
                destinations.add(node)
            else:
                # 没有接替边，且不在现行表中：撤除后无去处。
                if node not in seen_gap:
                    seen_gap.add(node)
                    gaps.append(
                        {
                            "kind": "dead_end_removed",
                            "entrance_id": node,
                            "path": path,
                            "message": f"入口 {node} 已撤除且未登记接替入口",
                        }
                    )

    if not root_list:
        gaps.append(
            {
                "kind": "original_not_found",
                "entrance_id": None,
                "path": [],
                "message": "纸单门牌在查询的版本范围内未找到任何入口",
            }
        )

    return Resolution(
        roots=root_list,
        destinations=sorted(destinations),
        gaps=gaps,
        traversed=sorted(traversed),
    )


def resolution_view(conn: sqlite3.Connection, res: Resolution) -> dict[str, Any]:
    """把 Resolution 序列化并补上终点入口的现行门牌。"""
    v = latest_version_num(conn)
    vmap = version_map(conn, v)
    return {
        "current_version": v,
        "roots": res.roots,
        "complete": res.complete,
        "auto_claimable": res.auto_claimable(),
        "destinations": [
            {"entrance_id": eid, "house_number": vmap.get(eid)}
            for eid in res.destinations
        ],
        "gaps": res.gaps,
        "traversed_entrances": res.traversed,
    }


# ---------------------------------------------------------------------------
# 发布校验
# ---------------------------------------------------------------------------

class PublishError(Exception):
    def __init__(self, code: str, message: str, status: int = 409, **extra: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra


def validate_publish(conn: sqlite3.Connection, body: Any) -> int:
    """在写事务内校验一批发布，返回新版本号。失败抛 PublishError。"""
    current = latest_version_num(conn)

    if body.base_version != current:
        raise PublishError(
            "base_version_mismatch",
            f"发布基于第 {body.base_version} 版，但柜台现行版已是第 {current} 版；"
            "请基于操作员当前看到的现行版重新发布，本批未写入任何内容。",
            status=409,
            current_version=current,
            requested_base_version=body.base_version,
        )

    if not body.entries:
        raise PublishError("empty_table", "门牌表 entries 不能为空", status=422)

    # 1) 版内双射
    seen_entrances: set[str] = set()
    seen_numbers: set[str] = set()
    for e in body.entries:
        eid = e.entrance_id.strip()
        num = e.house_number.strip()
        if not eid or not num:
            raise PublishError("blank_field", "入口编号与门牌均不能为空", status=422)
        if eid in seen_entrances:
            raise PublishError(
                "duplicate_entrance",
                f"同一版中入口 {eid} 挂了多个门牌",
                status=422,
                entrance_id=eid,
            )
        if num in seen_numbers:
            raise PublishError(
                "duplicate_house_number",
                f"同一版中门牌 {num} 指向多个入口",
                status=422,
                house_number=num,
            )
        seen_entrances.add(eid)
        seen_numbers.add(num)

    new_map = {e.entrance_id.strip(): e.house_number.strip() for e in body.entries}

    # 2) 撤除入口合法性
    base_map = version_map(conn, current)
    removal_ids: list[str] = []
    for r in body.removals:
        rid = r.entrance_id.strip()
        if not rid:
            raise PublishError("blank_field", "撤除入口编号不能为空", status=422)
        if rid in removal_ids:
            raise PublishError("duplicate_removal", f"撤除入口 {rid} 重复登记", status=422)
        removal_ids.append(rid)

        if rid in new_map:
            raise PublishError(
                "removed_but_listed",
                f"入口 {rid} 同时出现在新版门牌表与撤除名单中",
                status=422,
                entrance_id=rid,
            )

        # 已撤除的入口身份永远不能再次启用（包括再次登记撤除）。
        ent = conn.execute(
            "SELECT retired_version FROM entrances WHERE entrance_id=?", (rid,)
        ).fetchone()
        if ent is not None and ent["retired_version"] is not None:
            raise PublishError(
                "entrance_retired_reuse",
                f"撤除入口编号 {rid} 已在第 {ent['retired_version']} 版撤除，不能再次启用或重复撤除",
                status=409,
                entrance_id=rid,
                retired_version=ent["retired_version"],
            )

        # 首版没有现行表，不允许登记撤除。
        if current == 0:
            raise PublishError(
                "removal_on_first_version",
                "首版门牌表没有可撤除的现行入口，removals 必须为空",
                status=422,
                entrance_id=rid,
            )

        # 本批撤除的入口必须是操作员所基于的现行版中仍在用的入口。
        if rid not in base_map:
            raise PublishError(
                "removal_not_in_base",
                f"撤除入口 {rid} 不在所基于的第 {current} 版门牌表中",
                status=422,
                entrance_id=rid,
                base_version=current,
            )

        # 接替入口必须是本版仍在使用的入口（可零个）。
        succs = [s.strip() for s in r.successor_ids if s and s.strip()]
        if len(set(succs)) != len(succs):
            raise PublishError(
                "duplicate_successor",
                f"撤除入口 {rid} 的接替入口列表存在重复",
                status=422,
                entrance_id=rid,
            )
        for sid in succs:
            if sid not in new_map:
                raise PublishError(
                    "successor_not_active",
                    f"撤除入口 {rid} 的接替入口 {sid} 不在本版在用门牌表中",
                    status=422,
                    entrance_id=rid,
                    successor_entrance_id=sid,
                )
            if sid == rid:
                raise PublishError(
                    "self_successor",
                    f"撤除入口 {rid} 不能由自身接替",
                    status=422,
                    entrance_id=rid,
                )

    # 3) 现行版中消失但未登记撤除的入口 => 拒绝（防止整张表被静默删改）。
    missing = [eid for eid in base_map if eid not in new_map and eid not in set(removal_ids)]
    if missing:
        raise PublishError(
            "unregistered_disappearance",
            "以下现行入口未出现在新版表中，也未在 removals 登记撤除与接替："
            + ", ".join(sorted(missing)),
            status=422,
            missing_entrance_ids=sorted(missing),
        )

    # 4) 新版 entries 里不得混入历史已撤除入口（双保险，entrances 表为主）。
    for eid in new_map:
        ent = conn.execute(
            "SELECT retired_version FROM entrances WHERE entrance_id=?", (eid,)
        ).fetchone()
        if ent is not None and ent["retired_version"] is not None:
            raise PublishError(
                "entrance_retired_reuse",
                f"已撤除入口编号 {eid} 不能在新版中重新启用",
                status=409,
                entrance_id=eid,
                retired_version=ent["retired_version"],
            )

    return current + 1


def recompute_cabinet_packages(conn: sqlite3.Connection, now: str) -> dict[str, int]:
    """发布成功后，对仍在柜（未被领走/未签收）的件按新表重算状态。

    已在送件员手上的件保持 ``claimed``，其命运在签收/退回时判定，
    这样发布与签收的交错有明确的受理顺序。
    """
    rows = conn.execute(
        "SELECT package_no, anchor_entrance_id FROM packages "
        "WHERE status IN (?, ?)",
        (PKG_AWAIT, PKG_READY),
    ).fetchall()
    changed = {PKG_READY: 0, PKG_AWAIT: 0}
    for r in rows:
        if r["anchor_entrance_id"]:
            roots = [r["anchor_entrance_id"]]
        else:
            origins = [
                x["entrance_id"]
                for x in conn.execute(
                    "SELECT DISTINCT entrance_id FROM package_origins WHERE package_no=?",
                    (r["package_no"],),
                ).fetchall()
            ]
            roots = origins
        res = resolve(conn, roots)
        new_status = PKG_READY if res.auto_claimable() else PKG_AWAIT
        conn.execute(
            "UPDATE packages SET status=?, updated_at=? WHERE package_no=?",
            (new_status, now, r["package_no"]),
        )
        changed[new_status] += 1
    return changed
