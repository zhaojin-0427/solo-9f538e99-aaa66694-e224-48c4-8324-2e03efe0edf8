"""端到端自测：基于 FastAPI TestClient，每例独立临时 SQLite 库。"""

from __future__ import annotations

import os
import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    monkeypatch.setenv("OILSHOP_DB", str(db))
    from app import main  # 路径在调用时读取环境变量，无需重新导入模块

    with TestClient(main.app) as c:
        yield c


def _open(client, households):
    r = client.post("/api/batch", json={"households": households})
    assert r.status_code == 201, r.text
    return r.json()


def _barrel(client, no, grams, expected=201):
    r = client.post("/api/oil/barrels", json={"barrel_no": no, "net_oil_g": grams})
    assert r.status_code == expected, r.text
    return r.json()


def _slip(client, no, grams, expected=201):
    r = client.post(
        "/api/slips", json={"household_no": no, "reserved_g": grams}
    )
    assert r.status_code == expected, r.text
    return r.json()


def _report(client, no, grams, expected=200):
    r = client.post("/api/slips/report", json={"slip_no": no, "actual_g": grams})
    assert r.status_code == expected, r.text
    return r.json()


def _hv(status, no):
    return next(h for h in status["households"] if h["household_no"] == no)


# ---------- 1. 基础口径：比例取整、开单扣预留、回报少领退回 ----------


def test_proportional_floor_and_claim_flow(client):
    # 总净籽 3000g，两户 1000/2000
    _open(client, [
        {"household_no": 1, "net_seed_g": 1000},
        {"household_no": 2, "net_seed_g": 2000},
    ])
    _barrel(client, 1, 100)
    st = client.get("/api/status").json()
    assert st["total_oil_g"] == 100
    assert _hv(st, 1)["floor_g"] == 33   # 100*1000/3000
    assert _hv(st, 2)["floor_g"] == 66
    assert _hv(st, 1)["available_g"] == 33
    assert _hv(st, 2)["available_g"] == 66

    # 户1 开 30g 预留，可领降到 3
    s1 = _slip(client, 1, 30)
    assert s1["slip_no"] == 1
    assert s1["available_g_after"] == 3
    st = client.get("/api/status").json()
    assert _hv(st, 1)["reserved_g"] == 30
    assert _hv(st, 1)["available_g"] == 3

    # 再开 5g 超可领 -> 422，账目不变
    r = _slip(client, 1, 5, expected=422)
    assert "可领量" in r["detail"]
    st = client.get("/api/status").json()
    assert _hv(st, 1)["reserved_g"] == 30

    # 回报只领 28g，少领 2g 退回
    rep = _report(client, 1, 28)
    assert rep["returned_g"] == 2
    assert rep["replayed"] is False
    st = client.get("/api/status").json()
    h1 = _hv(st, 1)
    assert h1["taken_g"] == 28
    assert h1["reserved_g"] == 0
    assert h1["available_g"] == 5  # 33 - 28

    # 第二桶入账后份额随总油重算
    _barrel(client, 2, 200)
    st = client.get("/api/status").json()
    assert _hv(st, 1)["floor_g"] == 100  # 300*1000/3000
    assert _hv(st, 1)["available_g"] == 72


# ---------- 2. 同单重放 / 改报 / 超预留 ----------


def test_report_replay_change_and_over_reserve(client):
    _open(client, [{"household_no": 7, "net_seed_g": 500}])
    _barrel(client, 1, 1000)
    _slip(client, 7, 100)

    # 超预留 -> 409 不改账
    r = _report(client, 1, 101, expected=409)
    assert "超过" in r["detail"]
    st = client.get("/api/status").json()
    assert st["slips"][0]["status"] == "pending"
    assert _hv(st, 7)["taken_g"] == 0

    # 正常报 90
    rep = _report(client, 1, 90)
    assert rep["returned_g"] == 10

    # 同单同重量重报 -> 回放原结果，replayed=true
    again = _report(client, 1, 90)
    assert again["replayed"] is True
    assert again["actual_g"] == 90
    assert again["returned_g"] == 10
    st = client.get("/api/status").json()
    assert len(st["slips"]) == 1  # 没有新增任何记录
    assert _hv(st, 7)["taken_g"] == 90

    # 改报 -> 409 且不改账
    r = _report(client, 1, 95, expected=409)
    assert "改报" in r["detail"]
    st = client.get("/api/status").json()
    assert _hv(st, 7)["taken_g"] == 90


# ---------- 3. 并发开单不能超领 ----------


def test_concurrent_slips_never_over_claim(client):
    _open(client, [{"household_no": 3, "net_seed_g": 100}])
    _barrel(client, 1, 100)  # 可领 100g

    results: list[tuple[int, int]] = []
    lock = threading.Lock()

    def worker():
        r = client.post(
            "/api/slips", json={"household_no": 3, "reserved_g": 10}
        )
        with lock:
            results.append((r.status_code, r.json().get("slip_no", -1)))

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [x for x in results if x[0] == 201]
    rejected = [x for x in results if x[0] == 422]
    assert len(ok) == 10          # 100g / 每单10g
    assert len(rejected) == 10
    st = client.get("/api/status").json()
    h = _hv(st, 3)
    assert h["reserved_g"] == 100
    assert h["available_g"] == 0
    assert len(st["slips"]) == 10


# ---------- 4. 封账补克：余数降序、同余户号升序 ----------


def test_close_bonus_remainder_ordering(client):
    # 3 户，净籽 1/1/2，总籽 4；油 101g
    _open(client, [
        {"household_no": 1, "net_seed_g": 1},
        {"household_no": 2, "net_seed_g": 1},
        {"household_no": 3, "net_seed_g": 2},
    ])
    _barrel(client, 1, 101)
    # floor: 25,25,50 余 1；余数分别 1、1、2 -> 户3 先补，再户1（同余户号小）
    r = client.post("/api/batch/close", json={"force": False})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["bonus_total_g"] == 1
    assert [b["household_no"] for b in body["bonuses"]] == [3]

    st = client.get("/api/status").json()
    assert st["status"] == "closed"
    assert _hv(st, 1)["final_bonus_g"] == 0
    assert _hv(st, 3)["final_bonus_g"] == 1
    assert _hv(st, 3)["entitlement_g"] == 51

    # 油全部有主：应得合计 == 总油
    assert sum(h["entitlement_g"] for h in st["households"]) == 101


def test_close_bonus_tie_household_no_asc(client):
    # 净籽 1/1/1，油 10g：每户 floor 3，余 1g，同余按户号升序 -> 户1 补
    _open(client, [
        {"household_no": 10, "net_seed_g": 1},
        {"household_no": 20, "net_seed_g": 1},
        {"household_no": 30, "net_seed_g": 1},
    ])
    _barrel(client, 1, 10)
    body = client.post("/api/batch/close", json={}).json()
    assert [b["household_no"] for b in body["bonuses"]] == [10]
    st = client.get("/api/status").json()
    assert _hv(st, 10)["entitlement_g"] == 4
    assert _hv(st, 20)["entitlement_g"] == 3
    assert _hv(st, 30)["entitlement_g"] == 3


# ---------- 5. 待办领单：默认退回并列号，force 保留预留先封、之后仍可回报 ----------


def test_pending_slip_blocks_then_force_close(client):
    _open(client, [
        {"household_no": 1, "net_seed_g": 1},
        {"household_no": 2, "net_seed_g": 1},
    ])
    _barrel(client, 1, 10)
    _slip(client, 1, 3)
    _slip(client, 2, 2)

    r = client.post("/api/batch/close", json={})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "1" in detail and "2" in detail  # 列出待办单号
    assert client.get("/api/status").json()["status"] == "open"

    # 强制封账：预留保留，领单仍 pending
    body = client.post("/api/batch/close", json={"force": True}).json()
    assert body["kept_pending_slips"] == [1, 2]
    st = client.get("/api/status").json()
    assert st["status"] == "closed"
    assert st["pending_slips"] == [1, 2]
    assert _hv(st, 1)["reserved_g"] == 3

    # 封账后停记新油
    r = client.post("/api/oil/barrels", json={"barrel_no": 9, "net_oil_g": 5})
    assert r.status_code == 409

    # 封账后仍可回报实领，少领退回
    rep = _report(client, 1, 2)
    assert rep["returned_g"] == 1
    st = client.get("/api/status").json()
    assert _hv(st, 1)["taken_g"] == 2
    assert _hv(st, 1)["reserved_g"] == 0

    # 封账后余下份额还能开单领
    avail_after = _hv(st, 1)["available_g"]
    s = _slip(client, 1, avail_after)
    assert s["status"] == "pending"
    _report(client, s["slip_no"], avail_after)
    st = client.get("/api/status").json()
    assert _hv(st, 1)["available_g"] == 0

    # 重复封账被拒
    r = client.post("/api/batch/close", json={})
    assert r.status_code == 409


# ---------- 6. 其它规则与错误码 ----------


def test_duplicate_barrel_and_duplicate_household(client):
    r = client.post(
        "/api/batch",
        json={"households": [
            {"household_no": 1, "net_seed_g": 10},
            {"household_no": 1, "net_seed_g": 20},
        ]},
    )
    assert r.status_code == 422
    assert "重复" in r.json()["detail"]

    _open(client, [{"household_no": 1, "net_seed_g": 10}])
    _barrel(client, 5, 50)
    r = client.post("/api/oil/barrels", json={"barrel_no": 5, "net_oil_g": 60})
    assert r.status_code == 409
    assert client.get("/api/status").json()["total_oil_g"] == 50


def test_unknown_resources_and_validation(client):
    # 未开批
    assert client.get("/api/status").status_code == 404
    assert client.post("/api/slips", json={"household_no": 1, "reserved_g": 1}).status_code == 404

    _open(client, [{"household_no": 1, "net_seed_g": 10}])
    # 户号不存在
    assert client.post("/api/slips", json={"household_no": 99, "reserved_g": 1}).status_code == 404
    # 领单不存在
    assert client.post("/api/slips/report", json={"slip_no": 99, "actual_g": 1}).status_code == 404
    # 重量必须正整数（Pydantic 422）
    assert client.post("/api/oil/barrels", json={"barrel_no": 1, "net_oil_g": 0}).status_code == 422
    assert client.post(
        "/api/slips", json={"household_no": 1, "reserved_g": -3}
    ).status_code == 422


# ---------- 7. 重启续办：同库文件重新初始化后账目完整 ----------


def test_persistence_across_restart(tmp_path, monkeypatch):
    db = tmp_path / "persist.db"
    monkeypatch.setenv("OILSHOP_DB", str(db))
    from app import main
    from app.database import init_db

    with TestClient(main.app) as c1:
        _open(c1, [
            {"household_no": 1, "net_seed_g": 30},
            {"household_no": 2, "net_seed_g": 70},
        ])
        _barrel(c1, 1, 500)
        _slip(c1, 1, 100)
        _report(c1, 1, 80)

    # 模拟进程重启：重新 init_db + 新客户端
    init_db()
    with TestClient(main.app) as c2:
        st = c2.get("/api/status").json()
        assert st["status"] == "open"
        assert st["total_oil_g"] == 500
        h1 = _hv(st, 1)
        assert h1["taken_g"] == 80
        assert h1["available_g"] == 70   # floor 150 - 80
        assert len(st["slips"]) == 1 and st["slips"][0]["status"] == "reported"

        # 续办封账，补克正常
        body = c2.post("/api/batch/close", json={}).json()
        # floor 150/350 合 500，无余数
        assert body["bonus_total_g"] == 0
        assert c2.get("/api/status").json()["status"] == "closed"


# ---------- 8. 0 克回报：农户未取油 ----------


def _seed_open_household(client, grams=100):
    """开批一户，入账 grams 克，可领量即 grams。"""
    _open(client, [{"household_no": 1, "net_seed_g": 100}])
    _barrel(client, 1, grams)


def test_zero_report_before_close_returns_full_reserve(client):
    _seed_open_household(client, 100)
    s1 = _slip(client, 1, 40)
    s2 = _slip(client, 1, 20)
    st = client.get("/api/status").json()
    assert _hv(st, 1)["reserved_g"] == 60
    assert _hv(st, 1)["available_g"] == 40

    rep = _report(client, s1["slip_no"], 0)
    assert rep["actual_g"] == 0
    assert rep["returned_g"] == 40          # 全额退回本单预留
    assert rep["replayed"] is False
    assert rep["available_g_after"] == 80   # 40 + 退回的 40（另一单 20 仍占着）
    assert rep["batch_status"]["status"] == "open"

    st = client.get("/api/status").json()
    slip1 = next(s for s in st["slips"] if s["slip_no"] == s1["slip_no"])
    assert slip1["status"] == "reported"
    assert slip1["actual_g"] == 0
    assert slip1["reported_at"] is not None
    h = _hv(st, 1)
    assert h["taken_g"] == 0                # 0 克不占已实领
    assert h["reserved_g"] == 20            # 只剩另一张待报单
    assert h["available_g"] == 80
    assert _hv(st, 1)["available_g"] > 0

    # 退回的油可再开单领取
    s3 = _slip(client, 1, 80)
    assert s3["available_g_after"] == 0

    # 0 克单已办结，不再列在待回报名单
    st = client.get("/api/status").json()
    assert s2["slip_no"] in st["pending_slips"]
    assert s1["slip_no"] not in st["pending_slips"]
    assert s3["slip_no"] in st["pending_slips"]


def test_zero_report_after_force_close(client):
    _seed_open_household(client, 100)
    s1 = _slip(client, 1, 40)
    # 有待办时默认封账被退回
    assert client.post("/api/batch/close", json={}).status_code == 409
    # force 封账，待办单与预留保留
    body = client.post("/api/batch/close", json={"force": True}).json()
    assert body["kept_pending_slips"] == [s1["slip_no"]]

    rep = _report(client, s1["slip_no"], 0)
    assert rep["actual_g"] == 0
    assert rep["returned_g"] == 40
    assert rep["batch_status"]["status"] == "closed"
    st = client.get("/api/status").json()
    h = _hv(st, 1)
    assert h["taken_g"] == 0
    assert h["reserved_g"] == 0
    assert h["available_g"] == 100          # 封账后份额不变（无补克）
    assert st["pending_slips"] == []

    # 退回的油封账后仍可再开单
    s2 = _slip(client, 1, 100)
    _report(client, s2["slip_no"], 100)
    st = client.get("/api/status").json()
    assert _hv(st, 1)["available_g"] == 0


def test_zero_report_replay_and_change(client):
    _seed_open_household(client, 100)
    s1 = _slip(client, 1, 30)
    rep = _report(client, s1["slip_no"], 0)
    assert rep["replayed"] is False

    again = _report(client, s1["slip_no"], 0)
    assert again["replayed"] is True
    assert again["actual_g"] == 0
    assert again["returned_g"] == 30
    st = client.get("/api/status").json()
    assert len(st["slips"]) == 1             # 同额重报只记一笔
    assert _hv(st, 1)["available_g"] == 100
    assert _hv(st, 1)["taken_g"] == 0

    # 已报 0 克再改报正克数 -> 409 且不改账
    r = _report(client, s1["slip_no"], 5, expected=409)
    assert "改报" in r["detail"]
    st = client.get("/api/status").json()
    assert st["slips"][0]["actual_g"] == 0
    assert _hv(st, 1)["taken_g"] == 0


def test_zero_report_negative_rejected(client):
    _seed_open_household(client, 100)
    s1 = _slip(client, 1, 10)
    r = _report(client, s1["slip_no"], -1, expected=422)
    st = client.get("/api/status").json()
    assert st["slips"][0]["status"] == "pending"
    assert _hv(st, 1)["reserved_g"] == 10


# ---------- 9. 两柜台并发抢报同一待报单：先入账为准，后到退回 ----------


def test_concurrent_reports_first_wins(client):
    _seed_open_household(client, 100)
    s1 = _slip(client, 1, 50)
    slip_no = s1["slip_no"]

    results: list[tuple[int, dict]] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def worker(grams: int):
        barrier.wait()
        r = client.post(
            "/api/slips/report", json={"slip_no": slip_no, "actual_g": grams}
        )
        with lock:
            results.append((r.status_code, r.json()))

    threads = [
        threading.Thread(target=worker, args=(0,)),
        threading.Thread(target=worker, args=(30,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [body for status, body in results if status == 200]
    rejected = [body for status, body in results if status == 409]
    assert len(ok) == 1, results
    assert len(rejected) == 1, results
    assert "改报" in rejected[0]["detail"]

    st = client.get("/api/status").json()
    assert len(st["slips"]) == 1             # 只记一笔
    slip = st["slips"][0]
    assert slip["status"] == "reported"
    assert slip["actual_g"] == ok[0]["actual_g"]
    h = _hv(st, 1)
    assert h["reserved_g"] == 0
    # 以先入账那笔为准：实际领了 g 克，可领 = 100 - g
    assert h["taken_g"] == ok[0]["actual_g"]
    assert h["available_g"] == 100 - ok[0]["actual_g"]
    assert st["pending_slips"] == []


def test_concurrent_same_amount_reports_record_once(client):
    _seed_open_household(client, 100)
    s1 = _slip(client, 1, 40)
    slip_no = s1["slip_no"]

    results: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def worker():
        barrier.wait()
        r = client.post(
            "/api/slips/report", json={"slip_no": slip_no, "actual_g": 0}
        )
        with lock:
            results.append(r.status_code)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert all(code == 200 for code in results), results
    st = client.get("/api/status").json()
    assert len(st["slips"]) == 1
    assert st["slips"][0]["actual_g"] == 0
    assert _hv(st, 1)["available_g"] == 100
    assert _hv(st, 1)["taken_g"] == 0


def test_report_write_failure_keeps_original(client, monkeypatch):
    """写入失败时，原预留与待办照旧（事务整体回滚）。"""
    from app import service

    _seed_open_household(client, 100)
    s1 = _slip(client, 1, 30)
    slip_no = s1["slip_no"]

    def boom(*_args, **_kwargs):
        raise RuntimeError("模拟写入失败")

    # 让回报在 UPDATE 之后、提交之前抛错，验证已写入的改动随事务回滚
    with monkeypatch.context() as m:
        m.setattr(service, "_available", boom)
        with pytest.raises(RuntimeError):
            client.post("/api/slips/report", json={"slip_no": slip_no, "actual_g": 0})

    st = client.get("/api/status").json()
    slip = next(s for s in st["slips"] if s["slip_no"] == slip_no)
    assert slip["status"] == "pending"
    assert slip["actual_g"] is None
    assert _hv(st, 1)["reserved_g"] == 30
    assert _hv(st, 1)["available_g"] == 70
    assert slip_no in st["pending_slips"]


# ---------- 10. 旧卷升级：沿用旧账与单号，升级中断后可重来 ----------


_OLD_SCHEMA_SQL = """
CREATE TABLE batch (
    batch_id     INTEGER PRIMARY KEY CHECK (batch_id = 1),
    status       TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    total_seed_g INTEGER NOT NULL CHECK (total_seed_g > 0),
    created_at   TEXT NOT NULL,
    closed_at    TEXT
);
CREATE TABLE household (
    household_no  INTEGER PRIMARY KEY CHECK (household_no > 0),
    net_seed_g    INTEGER NOT NULL CHECK (net_seed_g > 0),
    final_bonus_g INTEGER NOT NULL DEFAULT 0 CHECK (final_bonus_g >= 0)
);
CREATE TABLE oil_barrel (
    barrel_no INTEGER PRIMARY KEY CHECK (barrel_no > 0),
    net_oil_g INTEGER NOT NULL CHECK (net_oil_g > 0),
    booked_at TEXT NOT NULL
);
CREATE TABLE slip (
    slip_no      INTEGER PRIMARY KEY CHECK (slip_no > 0),
    household_no INTEGER NOT NULL REFERENCES household(household_no),
    reserved_g   INTEGER NOT NULL CHECK (reserved_g > 0),
    actual_g     INTEGER CHECK (actual_g IS NULL OR actual_g > 0),
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'reported')),
    created_at   TEXT NOT NULL,
    reported_at  TEXT
);
CREATE INDEX idx_slip_household ON slip(household_no, status);
"""


def _make_old_volume(path):
    """按旧版结构造一份带存量账目的库（旧 CHECK actual_g > 0）。"""
    import sqlite3 as s3

    conn = s3.connect(path, isolation_level=None)
    conn.executescript(_OLD_SCHEMA_SQL)
    conn.executescript(
        """
        INSERT INTO batch VALUES (1, 'open', 1000, '2026-01-01T00:00:00+00:00', NULL);
        INSERT INTO household VALUES (1, 400, 0), (2, 600, 0);
        INSERT INTO oil_barrel VALUES (1, 700, '2026-01-02T00:00:00+00:00');
        INSERT INTO slip VALUES
            (1, 1, 100, 80, 'reported',
             '2026-01-03T00:00:00+00:00', '2026-01-03T01:00:00+00:00'),
            (2, 1, 50, NULL, 'pending', '2026-01-04T00:00:00+00:00', NULL);
        """
    )
    conn.close()


def test_old_volume_upgrade_keeps_accounts_and_slip_numbers(tmp_path, monkeypatch):
    db = tmp_path / "old_volume.db"
    monkeypatch.setenv("OILSHOP_DB", str(db))
    _make_old_volume(db)

    from app import main
    from app.database import init_db

    init_db()
    with TestClient(main.app) as c:
        st = c.get("/api/status").json()
        # 旧账完整：批次、桶油、两户、两张旧单（单号原样）
        assert st["status"] == "open"
        assert st["total_oil_g"] == 700
        assert [h["household_no"] for h in st["households"]] == [1, 2]
        assert [s["slip_no"] for s in st["slips"]] == [1, 2]
        assert st["slips"][0]["actual_g"] == 80
        assert st["slips"][1]["status"] == "pending"
        assert st["pending_slips"] == [2]
        assert _hv(st, 1)["taken_g"] == 80
        assert _hv(st, 1)["reserved_g"] == 50
        assert _hv(st, 1)["available_g"] == 150  # floor(700*400/1000)=280 -80-50

        # 旧待报单继续可办，且现在能报 0 克
        rep = _report(c, 2, 0)
        assert rep["returned_g"] == 50
        st = c.get("/api/status").json()
        assert st["pending_slips"] == []
        assert _hv(st, 1)["available_g"] == 200

        # 旧已报单同额重报仍回放
        old = _report(c, 1, 80)
        assert old["replayed"] is True

        # 新单号接着旧号递增
        new_slip = _slip(c, 2, 10)
        assert new_slip["slip_no"] == 3


def test_upgrade_interruption_keeps_old_accounts_then_retries(tmp_path, monkeypatch):
    """升级中途失败/被中断：原账完整保留；重启后重新升级成功。"""
    import sqlite3 as s3

    db = tmp_path / "interrupted.db"
    monkeypatch.setenv("OILSHOP_DB", str(db))
    _make_old_volume(db)

    def snapshot():
        conn = s3.connect(db)
        conn.row_factory = s3.Row
        try:
            return {
                "batch": [dict(r) for r in conn.execute("SELECT * FROM batch")],
                "households": [
                    dict(r) for r in conn.execute("SELECT * FROM household")
                ],
                "barrels": [
                    dict(r) for r in conn.execute("SELECT * FROM oil_barrel")
                ],
                "slips": [dict(r) for r in conn.execute("SELECT * FROM slip")],
            }
        finally:
            conn.close()

    before = snapshot()

    # 第一次启动：模拟升级尚未提交就被强杀（事务回滚/进程中断）
    from app import database

    def interrupted(conn):  # 在换名之前抛错，模拟中断
        conn.execute("DROP TABLE IF EXISTS slip__v2")
        conn.execute(database._SLIP_TABLE_V2)
        raise KeyboardInterrupt("模拟升级中途中断")

    with monkeypatch.context() as m:
        m.setattr(database, "_migrate_v1_to_v2", interrupted)
        with pytest.raises(KeyboardInterrupt):
            database.init_db()

    # 中断后重启前的账册：与升级前逐项一致，且没有残留影子表
    assert snapshot() == before
    conn = s3.connect(db)
    leftovers = conn.execute(
        "SELECT name FROM sqlite_master WHERE name LIKE 'slip__%'"
    ).fetchall()
    conn.close()
    assert leftovers == []

    # 重启后自动继续升级，成功且数据仍在
    from app import main
    from app.database import init_db

    init_db()
    with TestClient(main.app) as c:
        st = c.get("/api/status").json()
        assert [s["slip_no"] for s in st["slips"]] == [1, 2]
        assert st["total_oil_g"] == 700
        # 升级后的库能落 0 克
        rep = _report(c, 2, 0)
        assert rep["actual_g"] == 0
