"""SQLite 连接、建表与账册升级。

- 数据库文件路径由环境变量 OILSHOP_DB 指定，默认 /data/oilshop.db，
  容器中挂载持久化卷，重启后账目不丢。
- 写事务一律 BEGIN IMMEDIATE，配合 WAL 与 busy_timeout，保证并发开单串行化。
- 建表与结构升级都会在写事务内执行，升级中断整体回滚，旧账保持原样；
  重建表采用“影子表 + 拷数 + 换名”方式，任一步失败都不会伤到原表。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from collections.abc import Iterator

DEFAULT_DB_PATH = "/data/oilshop.db"

# 当前账册结构版本：slip.actual_g 允许 0（0 克回报=农户未取油）。
# 启动时按实际表结构判定，旧卷自动升级，见 _migrate_v1_to_v2。
SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS batch (
    batch_id     INTEGER PRIMARY KEY CHECK (batch_id = 1),
    status       TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    total_seed_g INTEGER NOT NULL CHECK (total_seed_g > 0),
    created_at   TEXT NOT NULL,
    closed_at    TEXT
);

CREATE TABLE IF NOT EXISTS household (
    household_no  INTEGER PRIMARY KEY CHECK (household_no > 0),
    net_seed_g    INTEGER NOT NULL CHECK (net_seed_g > 0),
    final_bonus_g INTEGER NOT NULL DEFAULT 0 CHECK (final_bonus_g >= 0)
);

CREATE TABLE IF NOT EXISTS oil_barrel (
    barrel_no INTEGER PRIMARY KEY CHECK (barrel_no > 0),
    net_oil_g INTEGER NOT NULL CHECK (net_oil_g > 0),
    booked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS slip (
    slip_no      INTEGER PRIMARY KEY CHECK (slip_no > 0),
    household_no INTEGER NOT NULL REFERENCES household(household_no),
    reserved_g   INTEGER NOT NULL CHECK (reserved_g > 0),
    actual_g     INTEGER CHECK (actual_g IS NULL OR actual_g >= 0),
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'reported')),
    created_at   TEXT NOT NULL,
    reported_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_slip_household ON slip(household_no, status);
"""

# 新 slip 表结构：actual_g 允许 0（0 克回报=农户未取油）。
_SLIP_TABLE_V2 = """
CREATE TABLE slip__v2 (
    slip_no      INTEGER PRIMARY KEY CHECK (slip_no > 0),
    household_no INTEGER NOT NULL REFERENCES household(household_no),
    reserved_g   INTEGER NOT NULL CHECK (reserved_g > 0),
    actual_g     INTEGER CHECK (actual_g IS NULL OR actual_g >= 0),
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'reported')),
    created_at   TEXT NOT NULL,
    reported_at  TEXT
)
"""


def get_db_path() -> str:
    return os.environ.get("OILSHOP_DB", DEFAULT_DB_PATH)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(
        get_db_path(),
        timeout=10.0,
        isolation_level=None,  # 事务手动管理
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _set_schema_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(
        "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (version,),
    )


def _apply_schema(conn: sqlite3.Connection) -> None:
    """逐条执行建表语句。

    不能用 executescript：它会隐式提交当前事务，升级就不再原子。
    """
    for statement in SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)
            if conn.in_transaction is False:  # 防御：任何语句都不许悄悄提交
                raise RuntimeError("账册升级事务被意外提交，已中止")


def _slip_allows_zero_actual(conn: sqlite3.Connection) -> bool:
    """当前 slip 表的 actual_g 校验是否允许 0；空库/无表时视为允许。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'slip'"
    ).fetchone()
    if row is None:
        return True
    return "actual_g >= 0" in (row["sql"] or "")


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """把旧 slip 表（actual_g > 0）原子重建为允许 0 克的新表。

    全程在本连接的写事务内：影子表建好、旧数据齐全、索引重建完成后才换名；
    中途异常整体回滚，进程被杀时 SQLite WAL 也会回退到升级前的完整旧账。
    slip_no 原值原样保留，旧单号继续可查可办。
    """
    # 清理上次中断留下的残影（事务已回滚时通常不存在）
    for name in ("slip__v2", "slip__new", "slip__old"):
        conn.execute(f"DROP TABLE IF EXISTS {name}")
    conn.execute(_SLIP_TABLE_V2)
    conn.execute(
        "INSERT INTO slip__v2 "
        "(slip_no, household_no, reserved_g, actual_g, status, created_at, reported_at) "
        "SELECT slip_no, household_no, reserved_g, actual_g, status, created_at, "
        "       reported_at FROM slip"
    )
    # 先确认数据完整（行数与主键都在）再动原表
    old_count = conn.execute("SELECT COUNT(*) AS c FROM slip").fetchone()["c"]
    new_count = conn.execute("SELECT COUNT(*) AS c FROM slip__v2").fetchone()["c"]
    if old_count != new_count:
        raise RuntimeError(
            f"账册升级校验失败：领单行数 {old_count} -> {new_count}，已回滚"
        )
    conn.execute("DROP TABLE slip")
    conn.execute("ALTER TABLE slip__v2 RENAME TO slip")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_slip_household ON slip(household_no, status)"
    )
    _set_schema_version(conn, SCHEMA_VERSION)


def _upgrade(conn: sqlite3.Connection) -> None:
    had_schema = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'batch'"
    ).fetchone() is not None
    _apply_schema(conn)
    if not had_schema or _slip_allows_zero_actual(conn):
        # 全新库或已是新结构：只补记版本号
        _set_schema_version(conn, SCHEMA_VERSION)
        return
    _migrate_v1_to_v2(conn)


def init_db() -> None:
    """建表并升级结构（幂等），重启后续办直接复用旧库。

    整段升级放在 BEGIN IMMEDIATE 写事务内：成功才提交；中途任何一步失败
    （含进程被强杀）都会回滚，原账册完整保留，下次启动可重新升级。
    """
    db_path = get_db_path()
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _upgrade(conn)
        except BaseException:
            # 含 KeyboardInterrupt/进程级中断信号：先回滚，原账册保持升级前状态
            conn.rollback()
            raise
        conn.commit()
    finally:
        conn.close()


@contextmanager
def immediate_tx() -> Iterator[sqlite3.Connection]:
    """写事务：立即加写锁，提交/回滚后关闭连接。"""
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def read_conn() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()
