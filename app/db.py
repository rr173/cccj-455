"""SQLite 连接、Schema 与初始化。

设计要点
--------
* 所有写操作在 ``BEGIN IMMEDIATE`` 事务内完成，SQLite 的写锁把并发受理
  排成一个可解释的提交顺序（配合 ``event_log.seq``）。
* 门牌表版本只增不改；每版的「门牌 <-> 实体入口」是双射。
* 撤除入口与接替边（succession）作为不可变历史保存；撤除入口身份
  （``entrances.retired_version``）永远不能重新启用。
* ``write_ops`` 保存每个写操作编号的首次成功结果，用于原样重放与
  改内容拒绝。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "delivery.db"

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS versions (
    version_num   INTEGER PRIMARY KEY,          -- 从 1 开始的现行版序号
    base_version  INTEGER NOT NULL,            -- 操作员看到的现行版（首版为 0）
    operator      TEXT NOT NULL,
    note          TEXT,
    created_at    TEXT NOT NULL
);

-- 某一版中「仍在使用的实体入口 -> 该版门牌」的完整表。
-- 一个入口只挂一个门牌（PRIMARY KEY entrance_id），
-- 一个门牌也只指向一个入口（UNIQUE house_number）。
CREATE TABLE IF NOT EXISTS version_entries (
    version_num   INTEGER NOT NULL REFERENCES versions(version_num),
    entrance_id   TEXT NOT NULL,
    house_number  TEXT NOT NULL,
    PRIMARY KEY (version_num, entrance_id),
    UNIQUE (version_num, house_number)
);

-- 本版登记撤除的入口（没有接替边即表示由零个入口接替）。
CREATE TABLE IF NOT EXISTS version_removals (
    version_num   INTEGER NOT NULL REFERENCES versions(version_num),
    entrance_id   TEXT NOT NULL,
    PRIMARY KEY (version_num, entrance_id)
);

-- 撤除入口 -> 接替它的在用入口；同一撤除入口可有多条（拆分），
-- 多个撤除入口也可指向同一 successor（合并）。
CREATE TABLE IF NOT EXISTS succession_edges (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    version_num              INTEGER NOT NULL REFERENCES versions(version_num),
    removed_entrance_id      TEXT NOT NULL,
    successor_entrance_id    TEXT NOT NULL,
    UNIQUE (version_num, removed_entrance_id, successor_entrance_id)
);

-- 实体入口身份登记簿：撤除后 retired_version 非空，禁止再次启用。
CREATE TABLE IF NOT EXISTS entrances (
    entrance_id     TEXT PRIMARY KEY,
    first_version   INTEGER NOT NULL,
    retired_version INTEGER
);

CREATE TABLE IF NOT EXISTS packages (
    package_no          TEXT PRIMARY KEY,       -- 虚构件号
    paper_number        TEXT NOT NULL,          -- 纸单上的门牌原文
    specified_version   INTEGER,                -- 纸单注明的门牌表版本（可空）
    intake_version      INTEGER NOT NULL,       -- 入柜时已发布的最新版
    operator            TEXT,
    status              TEXT NOT NULL,        -- awaiting_confirmation|claimable|claimed|signed
    anchor_entrance_id  TEXT,                  -- 柜员确认/退回后锁定的追查起点
    cod_amount_cents    INTEGER NOT NULL DEFAULT 0,  -- 固定代收额（整数分）；省略/旧件为 0
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

-- 入柜当次查到的原入口（按查到它的版本保存）；之后新出现的同号门牌不加入。
CREATE TABLE IF NOT EXISTS package_origins (
    package_no      TEXT NOT NULL REFERENCES packages(package_no),
    entrance_id     TEXT NOT NULL,
    found_version   INTEGER NOT NULL,
    PRIMARY KEY (package_no, entrance_id, found_version)
);

CREATE TABLE IF NOT EXISTS confirmations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    package_no    TEXT NOT NULL REFERENCES packages(package_no),
    entrance_id   TEXT NOT NULL,               -- 柜员独立确认指定的在用入口
    note          TEXT NOT NULL,               -- 独立确认说明
    operator      TEXT NOT NULL,
    version_num   INTEGER NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claims (
    claim_no                    TEXT PRIMARY KEY,  -- 领件单号
    package_no                  TEXT NOT NULL REFERENCES packages(package_no),
    courier_id                  TEXT NOT NULL,      -- 送件员编号
    courier_name                TEXT NOT NULL,
    operator                    TEXT,
    status                      TEXT NOT NULL,     -- active|signed|returned
    entrance_id                 TEXT NOT NULL,      -- 领取时确定的实体入口
    house_number_at_claim      TEXT NOT NULL,      -- 领取时该入口挂的门牌
    claim_version               INTEGER NOT NULL,  -- 领取时的现行版
    claimed_at                  TEXT NOT NULL,
    sign_scanned_entrance_id    TEXT,              -- 签收现场扫到的入口编号
    sign_version                INTEGER,           -- 签收时使用的现行版
    sign_house_number           TEXT,              -- 签收时该入口的现行门牌
    signed_at                   TEXT,
    return_reason               TEXT,
    returned_at                 TEXT
);

-- 一件同时至多有一张有效领件单。
CREATE UNIQUE INDEX IF NOT EXISTS ux_claims_active_package
    ON claims(package_no) WHERE status = 'active';

-- ---------------------------------------------------------------------------
-- 代收现金（货到付款）交班结账
-- ---------------------------------------------------------------------------

-- 送件员班次：同一送件员同一时刻至多一个 open 班次（见部分唯一索引）。
-- 封账后 status=sealed，账单快照冻结在 bill_snapshot_json，永不改变；
-- 之后发生的冲正只影响现账，不回改快照。
CREATE TABLE IF NOT EXISTS shifts (
    shift_id            TEXT PRIMARY KEY,       -- 班次编号
    courier_id          TEXT NOT NULL,          -- 所属送件员
    courier_name        TEXT NOT NULL,
    operator            TEXT,
    status              TEXT NOT NULL,          -- open|sealed
    opened_at           TEXT NOT NULL,
    sealed_at           TEXT,
    bill_snapshot_json  TEXT                    -- 封账时冻结的交班单 JSON
);

-- 每个送件员至多一个未结班次。
CREATE UNIQUE INDEX IF NOT EXISTS ux_shift_open_courier
    ON shifts(courier_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_shifts_courier ON shifts(courier_id, status);

-- 代收凭据：一次成功的代收签收恰好产生一张；签收失败/实物退回不产生。
-- amount_cents 固定等于该件入柜代收额与签收时实收现金。
CREATE TABLE IF NOT EXISTS cod_vouchers (
    voucher_no        TEXT PRIMARY KEY,         -- 代收凭据号
    package_no        TEXT NOT NULL UNIQUE,     -- 一件至多一张凭据
    claim_no          TEXT NOT NULL,            -- 签收用的领件单
    courier_id        TEXT NOT NULL,            -- 收款送件员
    courier_name      TEXT NOT NULL,
    shift_id          TEXT NOT NULL,            -- 凭据发生班次（签收时该送件员的未结班次）
    amount_cents      INTEGER NOT NULL,         -- 代收金额（整数分）
    sign_seq          INTEGER NOT NULL,         -- 签收受理序号
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vouchers_courier ON cod_vouchers(courier_id);

-- 柜台登记的一笔实际缴款（整数分），指明用于核销哪些凭据、各付多少。
CREATE TABLE IF NOT EXISTS cod_payments (
    payment_no        TEXT PRIMARY KEY,         -- 缴款编号（冲正凭此号）
    courier_id        TEXT NOT NULL,            -- 缴款所属送件员（与凭据送件员一致）
    courier_name      TEXT NOT NULL,
    shift_id          TEXT NOT NULL,            -- 登记缴款时该送件员的未结班次
    total_cents       INTEGER NOT NULL,         -- 实收总额
    operator          TEXT,
    pay_seq           INTEGER NOT NULL,         -- 缴款受理序号
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_courier ON cod_payments(courier_id, pay_seq);

-- 缴款 -> 凭据的核销明细；一笔可付多件、可部分付款。
CREATE TABLE IF NOT EXISTS cod_payment_items (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_no        TEXT NOT NULL REFERENCES cod_payments(payment_no),
    voucher_no        TEXT NOT NULL REFERENCES cod_vouchers(voucher_no),
    amount_cents      INTEGER NOT NULL          -- 本笔对该凭据核销的正数金额
);
CREATE INDEX IF NOT EXISTS idx_pay_items_voucher ON cod_payment_items(voucher_no);
CREATE INDEX IF NOT EXISTS idx_pay_items_payment ON cod_payment_items(payment_no);

-- 缴款冲正：每笔缴款至多全笔冲正一次（见唯一索引）；可在后续未结班次冲正前班缴款。
-- 冲正按原明细恢复各凭据欠款；代收凭据与实物签收不受影响。
CREATE TABLE IF NOT EXISTS cod_reversals (
    reversal_no       TEXT PRIMARY KEY,
    payment_no        TEXT NOT NULL UNIQUE,
    courier_id        TEXT NOT NULL,
    shift_id          TEXT NOT NULL,            -- 冲正发生班次（冲正时该送件员的未结班次）
    reason            TEXT NOT NULL,
    operator          TEXT,
    reversal_seq      INTEGER NOT NULL,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reversals_courier ON cod_reversals(courier_id, reversal_seq);

-- 代收逐件流水账本：凭据的每一次「发生/缴款核销/冲正恢复」追加一行。
-- 当前欠款 = amount（voucher 事件）+ 同 voucher 全部 delta 之和；
-- 某班次接手欠款 = 该班次第一个现金事件 seq 之前该送件员各凭据的欠款。
CREATE TABLE IF NOT EXISTS cod_ledger (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    courier_id        TEXT NOT NULL,
    voucher_no        TEXT NOT NULL,
    event_kind        TEXT NOT NULL,            -- voucher|payment|reversal
    ref_no            TEXT NOT NULL,            -- voucher_no / payment_no / reversal_no
    shift_id          TEXT NOT NULL,            -- 事件发生班次
    seq               INTEGER NOT NULL,         -- 对应写操作受理序号
    delta_cents       INTEGER NOT NULL,         -- voucher=+amount；payment=-item；reversal=+item
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_courier_seq ON cod_ledger(courier_id, seq);
CREATE INDEX IF NOT EXISTS idx_ledger_voucher ON cod_ledger(voucher_no, seq);

-- ---------------------------------------------------------------------------
-- 预约承诺与派件安排（按服务日）
-- ---------------------------------------------------------------------------

-- 服务日状态：该日首张预约成功受理后 config_frozen=1，
-- 当日的出勤日程与路程登记随即固定，不再允许调整。
CREATE TABLE IF NOT EXISTS service_days (
    service_date           TEXT PRIMARY KEY,            -- YYYY-MM-DD
    config_frozen          INTEGER NOT NULL DEFAULT 0,  -- 0=首张预约前可调整；1=已固定
    first_reservation_no   TEXT,
    first_reservation_seq  INTEGER,
    frozen_at              TEXT
);

-- 柜台按服务日登记的送件员出勤段：同一天每名送件员恰好一段
-- （PRIMARY KEY (service_date, courier_id) 保证）。
-- 时刻为当天从零点起的整数分钟，不跨日；出发/返回可以是不同柜台地点。
CREATE TABLE IF NOT EXISTS service_courier_schedules (
    service_date        TEXT NOT NULL,
    courier_id          TEXT NOT NULL,
    courier_name        TEXT NOT NULL,
    start_min           INTEGER NOT NULL,              -- 出勤起点（含）
    end_min             INTEGER NOT NULL,              -- 出勤结束（返回不得晚于此时刻）
    depart_counter_id   TEXT NOT NULL,                  -- 出发柜台地点节点
    return_counter_id   TEXT NOT NULL,                 -- 返回柜台地点节点
    operator            TEXT,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (service_date, courier_id)
);

-- 有向路程表：(服务日, 起点节点, 终点节点) -> 非负整数分钟。
-- 节点 = 实体入口编号或柜台地点编号；允许 A->B 与 B->A 分钟不同。
CREATE TABLE IF NOT EXISTS travel_times (
    service_date  TEXT NOT NULL,
    from_node     TEXT NOT NULL,
    to_node       TEXT NOT NULL,
    minutes       INTEGER NOT NULL CHECK (minutes >= 0),
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (service_date, from_node, to_node)
);

-- 预约记录：一件至多一张有效预约（应用层 + 状态约定保证）。
--   booked    承诺已成立、尚未领走（可由求解器重新分配送件员/改变时刻）；
--   fixed     送件员已按本人+具体起始分钟领取，安排硬固定，关联 claims.claim_no；
--   signed    已签收：占用的十分钟与固定路线入口永久保留供当日其余预约排程；
--   cancelled 已取消（柜员取消 / 领取后退回 / 门牌版使入口失去唯一去处）。
CREATE TABLE IF NOT EXISTS reservations (
    reservation_no          TEXT PRIMARY KEY,          -- RSV-xxxxxxxxxxxx
    package_no              TEXT NOT NULL REFERENCES packages(package_no),
    service_date            TEXT NOT NULL,             -- 服务日 YYYY-MM-DD
    entrance_id             TEXT NOT NULL,             -- 承诺时唯一可送达的实体入口（固定路线入口）
    window_start_min        INTEGER NOT NULL,          -- 居民接受上门范围起点（分钟）
    window_end_min          INTEGER NOT NULL,           -- 范围终点；10 分钟办理须完整落入
    status                  TEXT NOT NULL,             -- booked|fixed|signed|cancelled
    cancel_kind             TEXT,                      -- clerk|returned|address_changed
    cancel_reason_code      TEXT,
    cancel_reason           TEXT,
    cancelled_at            TEXT,
    claim_no                TEXT,                      -- 固定后发出的领件单
    fixed_courier_id        TEXT,                      -- 固定送件员
    fixed_courier_name      TEXT,
    fixed_start_min         INTEGER,                   -- 固定的具体上门起始分钟
    fixed_at                TEXT,
    address_status          TEXT NOT NULL DEFAULT 'ok', -- ok|lost（门牌版后原入口是否仍唯一）
    address_reason_code     TEXT,
    address_reason          TEXT,
    address_checked_version INTEGER,
    address_notice_at       TEXT,
    signed_at               TEXT,
    operator                TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reservations_date_status ON reservations(service_date, status);
CREATE INDEX IF NOT EXISTS idx_reservations_package ON reservations(package_no);
CREATE UNIQUE INDEX IF NOT EXISTS ux_reservation_claim
    ON reservations(claim_no) WHERE claim_no IS NOT NULL;

-- 预约状态流转留痕（创建/固定/签收/取消/门牌失效提示）。
CREATE TABLE IF NOT EXISTS reservation_audit (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_no  TEXT NOT NULL,
    at              TEXT NOT NULL,
    op              TEXT NOT NULL,
    detail_json     TEXT
);
CREATE INDEX IF NOT EXISTS idx_resv_audit_res ON reservation_audit(reservation_no, id);

-- ---------------------------------------------------------------------------
-- 面单水损事故：临签 <-> 正式件号 的身份核对案件
-- ---------------------------------------------------------------------------

-- 一次水损事故（事故编号由柜台登记）；案内「正式件号全集」与「临签全集」等量，
-- 组内实物与入柜记录确为同一批，只有对应关系未知，每个件号恰好用一次。
CREATE TABLE IF NOT EXISTS incidents (
    incident_no     TEXT PRIMARY KEY,          -- 事故编号（柜台登记，全局唯一）
    operator        TEXT NOT NULL,
    note            TEXT,                       -- 事故情况说明
    group_size      INTEGER NOT NULL,           -- 组内件数 = 临签数
    status          TEXT NOT NULL,              -- active|completed（全部临签换回后 completed）
    open_seq        INTEGER NOT NULL,           -- 开案写操作受理序号
    opened_at       TEXT NOT NULL,
    completed_at    TEXT
);

-- 案件组内的正式件号全集：开案后整组 hold_state='detained'（扣留）；
-- 对应临签成功换签后，该行置 released 并记下占据该位置的临签与受理序号。
CREATE TABLE IF NOT EXISTS incident_packages (
    incident_no       TEXT NOT NULL REFERENCES incidents(incident_no),
    package_no        TEXT NOT NULL REFERENCES packages(package_no),
    ordinal           INTEGER NOT NULL,         -- 开案登记顺序
    hold_state        TEXT NOT NULL,            -- detained|released
    swapped_tag_no    TEXT,                     -- 换回时配对的临签
    swap_seq          INTEGER,
    swapped_at        TEXT,
    PRIMARY KEY (incident_no, package_no)
);
CREATE INDEX IF NOT EXISTS idx_inc_pkg_package ON incident_packages(package_no);
-- 同一件同一时刻至多被一个未办结扣留的案件占用（应用层先查 + 部分唯一索引双保险）。
CREATE UNIQUE INDEX IF NOT EXISTS ux_incident_active_hold
    ON incident_packages(package_no) WHERE hold_state='detained';

-- 临签：案内 (incident_no, tag_no) 唯一；tag_no 另加全局唯一约束，
-- 实物临签编号不跨案件复用。state=swapped 后候选清单冻结、不可再更正。
CREATE TABLE IF NOT EXISTS incident_tags (
    incident_no         TEXT NOT NULL REFERENCES incidents(incident_no),
    tag_no              TEXT NOT NULL,
    ordinal             INTEGER NOT NULL,
    state               TEXT NOT NULL,         -- open|swapped
    candidates_json     TEXT NOT NULL,          -- 当前候选正式件号有序 JSON 列表
    clue_note           TEXT,                    -- 开案残存线索或最近一次更正原因
    swapped_package_no  TEXT,                   -- 已换回的正式件号
    swap_seq            INTEGER,
    swapped_at          TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (incident_no, tag_no),
    UNIQUE (tag_no)
);
CREATE INDEX IF NOT EXISTS idx_inc_tag_incident ON incident_tags(incident_no);

-- 每张临签候选清单的历次版本：revision 0 为开案初始清单，成批更正逐次追加。
CREATE TABLE IF NOT EXISTS incident_candidate_revisions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_no      TEXT NOT NULL,
    tag_no           TEXT NOT NULL,
    revision         INTEGER NOT NULL,
    candidates_json  TEXT NOT NULL,
    reason           TEXT NOT NULL,              -- 线索或更正原因（必填留痕）
    operator         TEXT,
    seq              INTEGER NOT NULL,           -- 该次写操作受理序号
    created_at       TEXT NOT NULL,
    UNIQUE (incident_no, tag_no, revision)
);
CREATE INDEX IF NOT EXISTS idx_inc_rev_tag ON incident_candidate_revisions(incident_no, tag_no);

-- 已完成的换签：登记即已发生的实物动作，后续更正不能改写或重用该组内位置。
-- 案内一张临签至多换一次、一个正式件号位置至多被占用一次（双唯一约束）。
CREATE TABLE IF NOT EXISTS incident_swaps (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_no   TEXT NOT NULL REFERENCES incidents(incident_no),
    tag_no        TEXT NOT NULL,
    package_no    TEXT NOT NULL,
    operation_id  TEXT NOT NULL,
    operator      TEXT,
    note          TEXT,
    seq           INTEGER NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE (incident_no, tag_no),
    UNIQUE (incident_no, package_no)
);
CREATE INDEX IF NOT EXISTS idx_inc_swap_package ON incident_swaps(package_no);

-- 案件操作留痕（开案 / 成批更正 / 换签）。
CREATE TABLE IF NOT EXISTS incident_audit (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_no   TEXT NOT NULL,
    at            TEXT NOT NULL,
    op            TEXT NOT NULL,
    detail_json   TEXT
);
CREATE INDEX IF NOT EXISTS idx_inc_audit_case ON incident_audit(incident_no, id);

CREATE TABLE IF NOT EXISTS write_ops (
    operation_id    TEXT PRIMARY KEY,
    op_type         TEXT NOT NULL,
    request_hash    TEXT NOT NULL,
    response_json   TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

-- 所有成功受理的写操作按提交顺序追加；seq 即一个受理顺序。
CREATE TABLE IF NOT EXISTS event_log (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    at            TEXT NOT NULL,
    op_type       TEXT NOT NULL,
    operation_id  TEXT,
    detail        TEXT
);

CREATE INDEX IF NOT EXISTS idx_packages_status ON packages(status);
CREATE INDEX IF NOT EXISTS idx_claims_package ON claims(package_no);
CREATE INDEX IF NOT EXISTS idx_claims_courier ON claims(courier_id, status);
CREATE INDEX IF NOT EXISTS idx_edges_removed ON succession_edges(removed_entrance_id);
"""

# 轻量迁移：旧库（代收功能上线前）的 packages 表补列，历史在柜/在途件代收额按零办理。
MIGRATIONS = (
    (
        "packages",
        "cod_amount_cents",
        "ALTER TABLE packages ADD COLUMN cod_amount_cents INTEGER NOT NULL DEFAULT 0",
    ),
)


def _run_migrations(conn: sqlite3.Connection) -> None:
    for table, column, ddl in MIGRATIONS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if cols and column not in cols:
            conn.execute(ddl)


def db_path() -> Path:
    """数据库路径由 ``DELIVERY_DB`` 覆盖，便于示例与测试使用独立库。"""
    env = os.environ.get("DELIVERY_DB")
    return Path(env) if env else DEFAULT_DB_PATH


def init_db(path: Path | str | None = None) -> Path:
    """创建（或校验）Schema。幂等。"""
    path = Path(path) if path is not None else db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.executescript(SCHEMA_SQL)
        _run_migrations(conn)
    finally:
        conn.close()
    return path


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """打开一个新连接（FastAPI 每请求一个）。

    ``isolation_level=None`` 表示 autocommit，事务由端点显式
    ``BEGIN IMMEDIATE`` / ``COMMIT`` 控制。

    ``check_same_thread=False`` 是必要的：FastAPI 对同步 yield 依赖的
    进入/退出与同步端点可能在线程池的不同工作线程上执行；每个连接只服务
    于单个请求、调用严格串行，写事务另由 SQLite 的 IMMEDIATE 写锁串行化。
    """
    path = Path(path) if path is not None else db_path()
    conn = sqlite3.connect(
        str(path), timeout=30, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn
