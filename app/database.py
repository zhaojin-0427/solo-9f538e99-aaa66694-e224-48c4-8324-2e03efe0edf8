"""SQLite 连接与建表。

- 数据库文件路径由环境变量 OILSHOP_DB 指定，默认 /data/oilshop.db，
  容器中挂载持久化卷，重启后账目不丢。
- 写事务一律 BEGIN IMMEDIATE，配合 WAL 与 busy_timeout，保证并发开单串行化。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from collections.abc import Iterator

DEFAULT_DB_PATH = "/data/oilshop.db"

SCHEMA = """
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
    actual_g     INTEGER CHECK (actual_g IS NULL OR actual_g > 0),
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'reported')),
    created_at   TEXT NOT NULL,
    reported_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_slip_household ON slip(household_no, status);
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


def init_db() -> None:
    """建表（幂等），重启后续办直接复用旧库。"""
    db_path = get_db_path()
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = _connect()
    try:
        conn.executescript(SCHEMA)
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
