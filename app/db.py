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
