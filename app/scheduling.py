"""预约运力核算与派件计划求解（纯领域逻辑，不依赖 HTTP）。

时间与路程口径
--------------
* 服务日时间以当天零点起的**整数分钟**计，不跨日（合法区间 ``[0, 1440]``）。
* 每次上门固定停留 ``VISIT_MINUTES = 10`` 分钟；送件员同一时刻只能办理一件。
* 节点是「实体入口」或「柜台地点」；``travel`` 是有向整数分钟路程表，
  允许 ``A -> B`` 与 ``B -> A`` 不同，缺登记的有向腿视为不可行。
* 允许在途等待：早到可以等，因此对一个**确定的顺序**，按最早可行时刻
  排程总是不劣于任何延后方案（延后只会挤压后续截止）。

两类任务
--------
* ``flex``（状态 ``booked`` 的预约）：未领走，可重新分配送件员、可改变
  具体上门起始分钟；唯一硬约束是十分钟办理完整落在居民窗口
  ``[window_start, window_end]`` 内（起始 ``t`` 满足
  ``window_start <= t 且 t + 10 <= window_end``）。
* ``fixed``（已按「本人 + 具体分钟」领走，或已签收保留占用）：
  送件员与起始分钟硬固定，路线入口也固定；后续求解必须原样保留。

求解器对小规模实例做**精确回溯**：先把柔性任务分配给送件员，再对每名
送件员枚举其任务的全排列，并用「最早可行时刻」增量校验路线。只要存在
任一合规计划就返回其中一种（题目允许多种时任一种）；全部失败返回
``feasible=False`` 与诊断信息。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VISIT_MINUTES = 10
DAY_MINUTES = 24 * 60

# 预约状态（与 reservations 模块约定一致，此处避免循环导入）
RSV_BOOKED = "booked"
RSV_FIXED = "fixed"
RSV_SIGNED = "signed"
RSV_CANCELLED = "cancelled"

TASK_FLEX = "flex"
TASK_FIXED = "fixed"


@dataclass(frozen=True)
class CourierConfig:
    courier_id: str
    courier_name: str
    start_min: int
    end_min: int
    depart_counter_id: str
    return_counter_id: str


@dataclass(frozen=True)
class Task:
    reservation_no: str
    package_no: str
    entrance_id: str
    window_start: int
    window_end: int
    kind: str = TASK_FLEX
    fixed_courier_id: str | None = None
    fixed_start: int | None = None


@dataclass
class Stop:
    reservation_no: str
    package_no: str
    entrance_id: str
    kind: str
    visit_start_min: int
    visit_end_min: int
    arrival_min: int          # 到达本入口的最早时刻（可能早于上门开始，差额为等待）
    wait_min: int
    leg_travel_min: int      # 从上一节点（柜台或上一入口）到本入口的登记路程
    prev_node: str
    window_start: int
    window_end: int
    fixed_courier_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_no": self.reservation_no,
            "package_no": self.package_no,
            "entrance_id": self.entrance_id,
            "kind": self.kind,
            "fixed": self.kind == TASK_FIXED,
            "window_start_min": self.window_start,
            "window_end_min": self.window_end,
            "window_start_clock": clock(self.window_start),
            "window_end_clock": clock(self.window_end),
            "visit_start_min": self.visit_start_min,
            "visit_end_min": self.visit_end_min,
            "visit_start_clock": clock(self.visit_start_min),
            "visit_end_clock": clock(self.visit_end_min),
            "arrival_min": self.arrival_min,
            "arrival_clock": clock(self.arrival_min),
            "wait_min": self.wait_min,
            "leg_travel_min": self.leg_travel_min,
            "prev_node": self.prev_node,
            "fixed_courier_id": self.fixed_courier_id,
        }


@dataclass
class CourierRoute:
    courier: CourierConfig
    stops: list[Stop] = field(default_factory=list)
    return_arrival_min: int | None = None
    return_travel_min: int | None = None

    @property
    def back_slack_min(self) -> int | None:
        if self.return_arrival_min is None:
            return None
        return int(self.courier.end_min) - int(self.return_arrival_min)

    def to_dict(self) -> dict[str, Any]:
        return {
            "courier_id": self.courier.courier_id,
            "courier_name": self.courier.courier_name,
            "shift_start_min": self.courier.start_min,
            "shift_end_min": self.courier.end_min,
            "shift_start_clock": clock(self.courier.start_min),
            "shift_end_clock": clock(self.courier.end_min),
            "depart_counter_id": self.courier.depart_counter_id,
            "return_counter_id": self.courier.return_counter_id,
            "stops": [
                {**s.to_dict(), "seq": i}
                for i, s in enumerate(self.stops, start=1)
            ],
            "return_arrival_min": self.return_arrival_min,
            "return_arrival_clock": clock(self.return_arrival_min)
            if self.return_arrival_min is not None
            else None,
            "return_travel_min": self.return_travel_min,
            "back_slack_min": self.back_slack_min,
        }


@dataclass
class PlanResult:
    feasible: bool
    routes: dict[str, CourierRoute] = field(default_factory=dict)
    missing_pairs: set[tuple[str, str]] = field(default_factory=set)
    reason: str | None = None
    assignments: dict[str, str] = field(default_factory=dict)  # reservation_no -> courier_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "feasible": self.feasible,
            "reason": self.reason,
            "routes": [self.routes[cid].to_dict() for cid in sorted(self.routes)],
            "missing_travel_pairs": [
                {"from_node": a, "to_node": b} for a, b in sorted(self.missing_pairs)
            ],
            "assignments": dict(sorted(self.assignments.items())),
        }


def clock(minute: int | None) -> str | None:
    """整数分钟 -> ``HH:MM``（1440 显示为 24:00）。"""
    if minute is None:
        return None
    m = int(minute)
    return f"{m // 60:02d}:{m % 60:02d}"


# ---------------------------------------------------------------------------
# 单送件员：给定该员要办的任务集合（含其固定任务），枚举顺序找可行路线
# ---------------------------------------------------------------------------

def find_route(
    courier: CourierConfig,
    tasks: list[Task],
    travel: dict[tuple[str, str], int],
    missing: set[tuple[str, str]] | None = None,
) -> CourierRoute | None:
    """枚举 ``tasks`` 的全部顺序，返回第一条合规路线（含每个上门起止时刻）。

    增量校验是**可靠剪枝**：按某顺序排程时，一个任务的最早开始只取决于
    它在该顺序中的前驱；向序列末尾追加任务不会改变已有任务的时刻判定。
    窗口上界违例在最早时刻仍无法满足时，延后更不可能满足。
    """
    n = len(tasks)
    if n == 0:
        return CourierRoute(courier=courier, stops=[])

    used = [False] * n
    built: list[Stop] = []
    holder: dict[str, CourierRoute] = {}

    def record_missing(a: str, b: str) -> None:
        if missing is not None:
            missing.add((a, b))

    def dfs(loc: str, ready: int) -> bool:
        """``loc`` 为当前所在节点，``ready`` 为该节点可出发的最早分钟。"""
        if len(built) == n:
            ret = travel.get((loc, courier.return_counter_id))
            if ret is None:
                record_missing(loc, courier.return_counter_id)
                return False
            if ready + ret > courier.end_min:
                return False
            holder["route"] = CourierRoute(
                courier=courier,
                stops=list(built),
                return_arrival_min=ready + ret,
                return_travel_min=ret,
            )
            return True

        candidates: list[tuple[int, int, int, int]] = []  # (开始, 到达, 下标, 路程)
        for i, task in enumerate(tasks):
            if used[i]:
                continue
            leg = travel.get((loc, task.entrance_id))
            if leg is None:
                record_missing(loc, task.entrance_id)
                continue
            arrive = ready + leg
            if task.kind == TASK_FIXED:
                assert task.fixed_start is not None
                start = int(task.fixed_start)
                # 固定时刻仍须落在居民窗口内（领取时已校验，这里双保险）。
                if start < task.window_start or start + VISIT_MINUTES > task.window_end:
                    continue
                if start < arrive:
                    # 按固定时刻赶不到该入口（可等待，但不能迟到）。
                    continue
            else:
                start = max(arrive, task.window_start)
                if start + VISIT_MINUTES > task.window_end:
                    continue
            candidates.append((start, arrive, i, leg))

        # 先试最早能开始的任务，通常最快找到可行 witness；同刻按下标保证确定性。
        candidates.sort(key=lambda x: (x[0], x[2]))
        for start, arrive, i, leg in candidates:
            task = tasks[i]
            used[i] = True
            built.append(
                Stop(
                    reservation_no=task.reservation_no,
                    package_no=task.package_no,
                    entrance_id=task.entrance_id,
                    kind=task.kind,
                    visit_start_min=start,
                    visit_end_min=start + VISIT_MINUTES,
                    arrival_min=arrive,
                    wait_min=max(0, start - arrive),
                    leg_travel_min=leg,
                    prev_node=loc,
                    window_start=task.window_start,
                    window_end=task.window_end,
                    fixed_courier_id=task.fixed_courier_id,
                )
            )
            if dfs(task.entrance_id, start + VISIT_MINUTES):
                return True
            built.pop()
            used[i] = False
        return False

    dfs(courier.depart_counter_id, courier.start_min)
    return holder.get("route")


# ---------------------------------------------------------------------------
# 全日求解：柔性任务分配到送件员 + 各员路线枚举
# ---------------------------------------------------------------------------

def solve_day(
    couriers: list[CourierConfig],
    travel: dict[tuple[str, str], int],
    tasks: list[Task],
) -> PlanResult:
    """判断当天全部任务能否一起履行；能则返回含具体路线的 PlanResult。"""
    missing: set[tuple[str, str]] = set()
    if not couriers:
        return PlanResult(feasible=False, reason="no_couriers_on_duty", missing_pairs=missing)

    courier_map = {c.courier_id: c for c in couriers}
    if len(courier_map) != len(couriers):
        return PlanResult(feasible=False, reason="duplicate_courier", missing_pairs=missing)

    flex = [t for t in tasks if t.kind == TASK_FLEX]
    fixed_by_c: dict[str, list[Task]] = {c.courier_id: [] for c in couriers}
    for t in tasks:
        if t.kind == TASK_FIXED:
            cid = t.fixed_courier_id
            if cid not in courier_map or t.fixed_start is None:
                return PlanResult(
                    feasible=False,
                    reason=f"fixed_task_unknown_courier:{t.reservation_no}:{cid}",
                    missing_pairs=missing,
                )
            fixed_by_c[cid].append(t)

    # 窗口越窄的柔性任务优先分配/搜索，便于尽早暴露拥挤；
    # 同宽时按稳定业务键（入口、件号）排序，使多种合规计划中取到的
    # witness 可复跑、可解释（预约号是随机的，只作最后兜底）。
    flex_sorted = sorted(
        flex,
        key=lambda t: (
            t.window_end - t.window_start,
            t.window_start,
            t.entrance_id,
            t.package_no,
            t.reservation_no,
        ),
    )
    assignment: dict[str, str] = {}
    route_memo: dict[tuple[str, frozenset[str]], CourierRoute | None] = {}

    def route_for(cid: str, subset: list[Task]) -> CourierRoute | None:
        key = (cid, frozenset(t.reservation_no for t in subset))
        if key not in route_memo:
            route_memo[key] = find_route(
                courier_map[cid], fixed_by_c[cid] + subset, travel, missing
            )
        return route_memo[key]

    def assign_dfs(idx: int) -> dict[str, CourierRoute] | None:
        if idx == len(flex_sorted):
            routes: dict[str, CourierRoute] = {}
            for c in couriers:
                subset = [
                    t for t in flex_sorted
                    if assignment[t.reservation_no] == c.courier_id
                ]
                route = route_for(c.courier_id, subset)
                if route is None:
                    return None
                routes[c.courier_id] = route
            return routes

        task = flex_sorted[idx]
        for c in couriers:  # 按登记顺序尝试送件员，保证 witness 确定性
            assignment[task.reservation_no] = c.courier_id
            found = assign_dfs(idx + 1)
            if found is not None:
                return found
        return None

    routes = assign_dfs(0)
    if routes is None:
        reason = "capacity_or_route_infeasible"
        if missing:
            reason = "travel_leg_not_registered_or_unreachable"
        return PlanResult(feasible=False, reason=reason, missing_pairs=missing)

    # 回填分配结果（assignment 此刻就是成功分支的分配）。
    return PlanResult(
        feasible=True,
        routes=routes,
        missing_pairs=missing,
        assignments=dict(assignment),
    )


def diagnose_missing_universe(
    couriers: list[CourierConfig],
    travel: dict[tuple[str, str], int],
    tasks: list[Task],
) -> list[dict[str, str]]:
    """列出「可能成为相邻腿」但路程表未登记的有向节点对（诊断用）。

    对每名送件员，其路线节点集合为 出发柜台、返回柜台与全部任务入口
    （柔性任务最终归谁未定，故取并集）；其中任意有序对都可能是一条腿。
    """
    entrances = {t.entrance_id for t in tasks}
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for c in couriers:
        nodes = {c.depart_counter_id, c.return_counter_id, *entrances}
        for a in nodes:
            for b in nodes:
                if a == b:
                    continue
                if (a, b) not in travel and (a, b) not in seen:
                    seen.add((a, b))
                    out.append({"from_node": a, "to_node": b})
    return out
