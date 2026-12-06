"""分油核心业务规则。

口径：
- 封账前份额 floor(total_oil * net_seed / total_seed)，向下取整；
- 可领量 = 份额 - 实领 - 待回报预留；
- 封账时停记新油，取整余下的克按（余数降序、户号升序）每户补 1 克；
- 回报实领可为 0（农户未取油）：领单办结，本单预留全额退回可领量；
- 同单同重量重报回放原结果，改报/超预留拒绝且不改账；并发抢报先入账者为准；
- 所有写操作在 BEGIN IMMEDIATE 事务内完成，并发开单/回报都会串行化。
"""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3

from . import schemas

BATCH_ID = 1


class NotFound(Exception):
    """404：资源不存在。"""


class Conflict(Exception):
    """409：当前账态不允许该操作（封账、重复、超预留等）。"""


class Unprocessable(Exception):
    """422：参数本身不合理（重复户号、预留超可领等）。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- 读模型 ----------


def _get_batch(conn: sqlite3.Connection) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM batch WHERE batch_id = ?", (BATCH_ID,)
    ).fetchone()
    if row is None:
        raise NotFound("尚未开批，请先调用 POST /api/batch 开批")
    return row


def _get_household(conn: sqlite3.Connection, no: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM household WHERE household_no = ?", (no,)
    ).fetchone()
    if row is None:
        raise NotFound(f"户号 {no} 不在本批名单中")
    return row


def _total_oil(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(net_oil_g), 0) AS s FROM oil_barrel"
    ).fetchone()
    return int(row["s"])


def _household_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM household ORDER BY household_no"
    ).fetchall()


def _slip_aggs(conn: sqlite3.Connection, no: int) -> tuple[int, int]:
    """返回（已实领合计，待回报预留合计）。"""
    row = conn.execute(
        """
        SELECT COALESCE(SUM(CASE WHEN status = 'reported' THEN actual_g END), 0) AS taken,
               COALESCE(SUM(CASE WHEN status = 'pending'  THEN reserved_g END), 0) AS reserved
          FROM slip
         WHERE household_no = ?
        """,
        (no,),
    ).fetchone()
    return int(row["taken"]), int(row["reserved"])


def _entitlement(conn: sqlite3.Connection, h: sqlite3.Row) -> tuple[int, int, bool]:
    """返回（向下取整份额, 当前应得, 是否封账）。"""
    batch = _get_batch(conn)
    total_oil = _total_oil(conn)
    closed = batch["status"] == "closed"
    floor_g = total_oil * h["net_seed_g"] // batch["total_seed_g"]
    entitlement = floor_g + (h["final_bonus_g"] if closed else 0)
    return floor_g, entitlement, closed


def _available(conn: sqlite3.Connection, no: int) -> int:
    h = _get_household(conn, no)
    _, entitlement, _ = _entitlement(conn, h)
    taken, reserved = _slip_aggs(conn, no)
    return entitlement - taken - reserved


def _build_household_views(conn: sqlite3.Connection) -> list[schemas.HouseholdView]:
    batch = _get_batch(conn)
    total_oil = _total_oil(conn)
    closed = batch["status"] == "closed"
    out: list[schemas.HouseholdView] = []
    for h in _household_rows(conn):
        floor_g = total_oil * h["net_seed_g"] // batch["total_seed_g"]
        bonus = h["final_bonus_g"] if closed else 0
        entitlement = floor_g + bonus
        taken, reserved = _slip_aggs(conn, h["household_no"])
        out.append(
            schemas.HouseholdView(
                household_no=h["household_no"],
                net_seed_g=h["net_seed_g"],
                floor_g=floor_g,
                final_bonus_g=bonus,
                entitlement_g=entitlement,
                taken_g=taken,
                reserved_g=reserved,
                available_g=entitlement - taken - reserved,
            )
        )
    return out


def _build_slip_views(conn: sqlite3.Connection) -> list[schemas.SlipView]:
    rows = conn.execute("SELECT * FROM slip ORDER BY slip_no").fetchall()
    return [
        schemas.SlipView(
            slip_no=r["slip_no"],
            household_no=r["household_no"],
            reserved_g=r["reserved_g"],
            actual_g=r["actual_g"],
            status=r["status"],
            created_at=r["created_at"],
            reported_at=r["reported_at"],
        )
        for r in rows
    ]


def build_status(conn: sqlite3.Connection) -> schemas.BatchStatus:
    batch = _get_batch(conn)
    pending = [
        r["slip_no"]
        for r in conn.execute(
            "SELECT slip_no FROM slip WHERE status = 'pending' ORDER BY slip_no"
        ).fetchall()
    ]
    return schemas.BatchStatus(
        batch_id=BATCH_ID,
        status=batch["status"],
        total_seed_g=batch["total_seed_g"],
        total_oil_g=_total_oil(conn),
        created_at=batch["created_at"],
        closed_at=batch["closed_at"],
        pending_slips=pending,
        households=_build_household_views(conn),
        slips=_build_slip_views(conn),
    )


# ---------- 写操作 ----------


def open_batch(req: schemas.OpenBatchRequest) -> schemas.OpenBatchResponse:
    nos = [h.household_no for h in req.households]
    if len(set(nos)) != len(nos):
        raise Unprocessable("户号重复，开批名单中每户只能出现一次")

    from .database import immediate_tx

    with immediate_tx() as conn:
        exists = conn.execute(
            "SELECT 1 FROM batch WHERE batch_id = ?", (BATCH_ID,)
        ).fetchone()
        if exists is not None:
            raise Conflict("本作坊只支持单批，批次已开过；如需重开请清空数据库")
        now = _now()
        total_seed = sum(h.net_seed_g for h in req.households)
        conn.execute(
            "INSERT INTO batch (batch_id, status, total_seed_g, created_at) "
            "VALUES (?, 'open', ?, ?)",
            (BATCH_ID, total_seed, now),
        )
        conn.executemany(
            "INSERT INTO household (household_no, net_seed_g) VALUES (?, ?)",
            [(h.household_no, h.net_seed_g) for h in req.households],
        )
        status = build_status(conn)

    return schemas.OpenBatchResponse(
        batch_id=BATCH_ID,
        status="open",
        total_seed_g=total_seed,
        households=status.households,
    )


def book_barrel(req: schemas.BarrelRequest) -> schemas.BarrelResponse:
    from .database import immediate_tx

    with immediate_tx() as conn:
        batch = _get_batch(conn)
        if batch["status"] != "open":
            raise Conflict("批次已封账，停记新油，不再接收桶油入账")
        dup = conn.execute(
            "SELECT 1 FROM oil_barrel WHERE barrel_no = ?", (req.barrel_no,)
        ).fetchone()
        if dup is not None:
            raise Conflict(f"桶号 {req.barrel_no} 已入账，每桶净油只入账一次")
        conn.execute(
            "INSERT INTO oil_barrel (barrel_no, net_oil_g, booked_at) "
            "VALUES (?, ?, ?)",
            (req.barrel_no, req.net_oil_g, _now()),
        )
        total_oil = _total_oil(conn)
        status = build_status(conn)

    return schemas.BarrelResponse(
        barrel_no=req.barrel_no,
        net_oil_g=req.net_oil_g,
        total_oil_g=total_oil,
        status=status,
    )


def create_slip(req: schemas.CreateSlipRequest) -> schemas.CreateSlipResponse:
    from .database import immediate_tx

    with immediate_tx() as conn:
        _get_batch(conn)  # 未开批 404；封账后仍允许开单
        _get_household(conn, req.household_no)
        available = _available(conn, req.household_no)

        if req.reserved_g > available:
            raise Unprocessable(
                f"预留 {req.reserved_g} 克超过户号 {req.household_no} 当前可领量 "
                f"{available} 克"
            )

        cur = conn.execute(
            "INSERT INTO slip (household_no, reserved_g, created_at) "
            "VALUES (?, ?, ?)",
            (req.household_no, req.reserved_g, _now()),
        )
        slip_no = int(cur.lastrowid)
        status = build_status(conn)
        new_available = available - req.reserved_g

    return schemas.CreateSlipResponse(
        slip_no=slip_no,
        household_no=req.household_no,
        reserved_g=req.reserved_g,
        status="pending",
        available_g_after=new_available,
        batch_status=status,
    )


def report_slip(req: schemas.ReportSlipRequest) -> schemas.ReportSlipResponse:
    from .database import immediate_tx

    with immediate_tx() as conn:
        _get_batch(conn)
        slip = conn.execute(
            "SELECT * FROM slip WHERE slip_no = ?", (req.slip_no,)
        ).fetchone()
        if slip is None:
            raise NotFound(f"领单号 {req.slip_no} 不存在")

        # 同单重报：同重量回放原结果；改报退回且不改账。
        # 两柜员并发抢报同一待报单时，先取得写锁的一笔先入账；后一笔在本事务
        # 内看到的已是 reported，即按“后到退回”处理，不会重复记账。
        if slip["status"] == "reported":
            if req.actual_g != slip["actual_g"]:
                raise Conflict(
                    f"领单 {req.slip_no} 已按 {slip['actual_g']} 克报过实领，"
                    "本笔改报被退回，账目未变"
                )
            replayed = True
            returned = slip["reserved_g"] - slip["actual_g"]
        else:
            if req.actual_g > slip["reserved_g"]:
                raise Conflict(
                    f"实领 {req.actual_g} 克超过领单 {req.slip_no} 预留 "
                    f"{slip['reserved_g']} 克，退回且不改账"
                )
            # actual_g = 0 表示农户未取油：领单办结，预留全额退回可领量
            conn.execute(
                "UPDATE slip SET status = 'reported', actual_g = ?, reported_at = ? "
                "WHERE slip_no = ? AND status = 'pending'",
                (req.actual_g, _now(), req.slip_no),
            )
            replayed = False
            returned = slip["reserved_g"] - req.actual_g

        available_now = _available(conn, slip["household_no"])
        status = build_status(conn)
        actual = slip["actual_g"] if replayed else req.actual_g

    return schemas.ReportSlipResponse(
        slip_no=req.slip_no,
        household_no=slip["household_no"],
        reserved_g=slip["reserved_g"],
        actual_g=actual,
        returned_g=returned,
        replayed=replayed,
        available_g_after=available_now,
        batch_status=status,
    )


def close_batch(req: schemas.CloseBatchRequest) -> schemas.CloseBatchResponse:
    from .database import immediate_tx

    with immediate_tx() as conn:
        batch = _get_batch(conn)
        if batch["status"] != "open":
            raise Conflict("批次已封账，不能重复封账")

        pending = [
            r["slip_no"]
            for r in conn.execute(
                "SELECT slip_no FROM slip WHERE status = 'pending' ORDER BY slip_no"
            ).fetchall()
        ]
        if pending and not req.force:
            raise Conflict(
                "有领单待回报，封账请求退回；待办单号："
                + ", ".join(str(n) for n in pending)
                + "。确认保留预留先封账可传 force=true"
            )

        total_oil = _total_oil(conn)
        total_seed = batch["total_seed_g"]
        households = _household_rows(conn)

        floors: dict[int, int] = {}
        remainders: list[tuple[int, int]] = []  # (取整余数, 户号)
        for h in households:
            product = total_oil * h["net_seed_g"]
            floors[h["household_no"]] = product // total_seed
            remainders.append((product % total_seed, h["household_no"]))

        leftover = total_oil - sum(floors.values())
        # 余数从大到小，同余户号升序，每户补一克
        remainders.sort(key=lambda x: (-x[0], x[1]))
        bonus_by_no = {
            remainders[i][1]: 1 for i in range(leftover)
        }
        bonuses = [
            schemas.BonusHousehold(household_no=no, bonus_g=1)
            for no in (remainders[i][1] for i in range(leftover))
        ]
        for h in households:
            conn.execute(
                "UPDATE household SET final_bonus_g = ? WHERE household_no = ?",
                (bonus_by_no.get(h["household_no"], 0), h["household_no"]),
            )

        conn.execute(
            "UPDATE batch SET status = 'closed', closed_at = ? WHERE batch_id = ?",
            (_now(), BATCH_ID),
        )
        status = build_status(conn)

    return schemas.CloseBatchResponse(
        status="closed",
        bonus_total_g=leftover,
        bonuses=bonuses,
        kept_pending_slips=pending if req.force else [],
        batch_status=status,
    )
