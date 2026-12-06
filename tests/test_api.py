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
