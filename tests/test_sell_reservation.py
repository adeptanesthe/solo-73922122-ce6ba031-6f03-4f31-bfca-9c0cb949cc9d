import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import main as main_mod  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def open_lot(client, account, buy_date, batch_no, qty, cost_cents):
    r = client.post(
        f"/accounts/{account}/lots",
        json={"buy_date": buy_date, "batch_no": batch_no, "qty": qty, "cost_cents": cost_cents},
    )
    assert r.status_code == 201, r.text
    return r.json()


def in_flight(client, qty, receive_a=1000):
    """A 开账 receive_a 股并申请 qty 股转仓, 返回转仓单。"""
    open_lot(client, "A", "2024-01-05", 1, receive_a, 1000)
    r = client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": qty})
    assert r.status_code == 201, r.text
    return r.json()


def reserve(client, transfer_id, limit):
    return client.post(f"/transfers/{transfer_id}/sell-reservation", json={"qty_limit": limit})


# ---------- 预约办理前置规则 ----------

def test_reservation_validation(client):
    t = in_flight(client, 300)
    tid = t["transfer_id"]
    # 上限须为正整数
    assert client.post(f"/transfers/{tid}/sell-reservation", json={"qty_limit": 0}).status_code == 422
    assert client.post(f"/transfers/{tid}/sell-reservation", json={"qty_limit": -1}).status_code == 422
    # 不超过申请股数
    assert reserve(client, tid, 301).status_code == 400
    # 不存在 / 无预约
    assert reserve(client, 99, 10).status_code == 404
    assert client.get("/transfers/99/sell-reservation").status_code == 404
    # 第一次预约成功
    r = reserve(client, tid, 300)
    assert r.status_code == 201, r.text
    rv = r.json()
    assert rv["qty_limit"] == 300 and rv["status"] == "PENDING" and rv["sell"] is None
    assert client.get(f"/transfers/{tid}/sell-reservation").json() == rv
    # 每张转仓单只接一笔: 相同上限重送返回原预约
    r2 = reserve(client, tid, 300)
    assert r2.status_code == 201 and r2.json()["replay"] is True
    assert r2.json()["reservation_id"] == rv["reservation_id"]
    # 改上限则退回, 账面照旧
    r3 = reserve(client, tid, 200)
    assert r3.status_code == 409
    assert client.get(f"/transfers/{tid}/sell-reservation").json()["qty_limit"] == 300


def test_reservation_before_receipt_does_not_change_books(client):
    t = in_flight(client, 400)
    tid = t["transfer_id"]
    before_a = client.get("/accounts/A/position").json()
    before_b = client.get("/accounts/B/position").json()
    assert reserve(client, tid, 400).status_code == 201
    # 在途预约不占股份, 两边持仓照旧; 申请其它转仓仍被"每次一笔"挡住
    assert client.get("/accounts/A/position").json() == before_a
    assert client.get("/accounts/B/position").json() == before_b
    assert client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 1}).status_code == 409
    # 在途卖出仍可做, 不受预约影响
    r = client.post("/accounts/A/sells", json={"qty": 100})
    assert r.status_code == 201


# ---------- 签收生效后自动卖出 ----------

def test_partial_receipt_sells_min_limit_and_received(client):
    open_lot(client, "B", "2023-12-20", 1, 100, 1500)  # B 原有持仓
    t = in_flight(client, 300)
    tid = t["transfer_id"]
    assert reserve(client, tid, 300).status_code == 201

    # 不足额签收 200 -> 按 min(300, 200)=200 卖出
    r = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 200})
    assert r.status_code == 200, r.text
    resv = r.json()["reservation"]
    assert resv["status"] == "COMPLETED" and resv["qty_to_sell"] == 200
    assert resv["sell"]["qty"] == 200
    assert resv["sell"]["reservation_id"] == resv["reservation_id"]
    assert resv["sell"]["transfer_id"] == tid
    # 只从本单新到账批次扣股, 不动 B 原有持仓
    assert [(l["buy_date"], l["batch_no"], l["qty"], l["cost_cents"]) for l in resv["sell"]["lots"]] == [
        ("2024-01-05", 1, 200, 1000),
    ]
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["total_qty"] == 100 and pos_b["total_frozen"] == 0  # 原有 100, 到账全卖
    assert len(pos_b["lots"]) == 1 and pos_b["lots"][0]["buy_date"] == "2023-12-20"

    # 按转仓单号查询预约状态与已有回执
    got = client.get(f"/transfers/{tid}/sell-reservation").json()
    assert got["status"] == "COMPLETED" and got["sell"]["sell_id"] == resv["sell"]["sell_id"]
    # 卖出回执列表可见这笔预约卖出
    sells = client.get("/accounts/B/sells").json()
    assert [s["reservation_id"] for s in sells][-1] == resv["reservation_id"]

    # 普通卖出衔接: 剩余自有 100 可卖, 预约已结清
    r = client.post("/accounts/B/sells", json={"qty": 100})
    assert r.status_code == 201


def test_receipt_sells_less_than_limit(client):
    """实收小于上限: 卖实收数, 到账批次可继续卖, 回执只含预约部分。"""
    t = in_flight(client, 500)
    tid = t["transfer_id"]
    assert reserve(client, tid, 400).status_code == 201
    r = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 300})
    assert r.status_code == 200
    resv = r.json()["reservation"]
    assert resv["status"] == "COMPLETED" and resv["qty_to_sell"] == 300
    assert resv["sell"]["qty"] == 300
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["total_qty"] == 0 and pos_b["total_frozen"] == 0


def test_limit_less_than_received_sells_only_limit(client):
    """实收大于上限: 只卖上限, 余下到账批次解冻后可正常卖出, 且不误用 B 原有批次。"""
    open_lot(client, "B", "2023-12-20", 1, 50, 1400)
    t = in_flight(client, 400)
    tid = t["transfer_id"]
    assert reserve(client, tid, 100).status_code == 201
    r = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 300})
    assert r.status_code == 200, r.text
    resv = r.json()["reservation"]
    assert resv["status"] == "COMPLETED" and resv["qty_to_sell"] == 100
    assert resv["sell"]["qty"] == 100
    # 到账 300 中只卖 100, 其余 200 可正常卖出
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["total_qty"] == 250 and pos_b["total_frozen"] == 0
    r = client.post("/accounts/B/sells", json={"qty": 200})
    assert r.status_code == 201, r.text
    # 正常卖出仍按买入日/批次号顺序: B 原有 2023-12-20 50 股先用, 再用到账批次 150
    assert [(l["buy_date"], l["batch_no"], l["qty"]) for l in r.json()["lots"]] == [
        ("2023-12-20", 1, 50),
        ("2024-01-05", 1, 150),
    ]


def test_zero_receipt_completes_without_sell_receipt(client):
    t = in_flight(client, 200)
    tid = t["transfer_id"]
    assert reserve(client, tid, 200).status_code == 201
    r = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 0})
    assert r.status_code == 200, r.text
    resv = r.json()["reservation"]
    assert resv["status"] == "COMPLETED_ZERO" and resv["qty_to_sell"] == 0
    assert resv["sell"] is None
    assert [s["reservation_id"] for s in client.get("/accounts/B/sells").json()] == []
    assert client.get("/accounts/B/position").json()["total_qty"] == 0
    # 签约完成后可再申请
    assert client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 1}).status_code == 201


def test_reserved_shares_not_taken_by_normal_sell_after_receipt(client):
    """签收生效后, 预约占用股份不能被普通卖出取走。"""
    open_lot(client, "B", "2023-12-20", 1, 50, 1400)
    t = in_flight(client, 400)
    tid = t["transfer_id"]
    assert reserve(client, tid, 400).status_code == 201
    r = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 250})
    assert r.status_code == 200
    # 到账 250 中 250 预约卖出; B 只剩原有 50
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["total_qty"] == 50 and pos_b["total_frozen"] == 0
    assert client.post("/accounts/B/sells", json={"qty": 51}).status_code == 409


# ---------- 签收拒绝 / 重送 ----------

def test_receipt_rejected_keeps_reservation_pending(client):
    t = in_flight(client, 300)
    tid = t["transfer_id"]
    assert reserve(client, tid, 300).status_code == 201
    before = client.get(f"/transfers/{tid}/sell-reservation").json()
    assert client.post(f"/transfers/{tid}/receipt", json={"received_qty": 301}).status_code == 400
    after = client.get(f"/transfers/{tid}/sell-reservation").json()
    assert after["status"] == "PENDING" and after["sell"] is None
    assert after == {**before, "transfer_status": "IN_FLIGHT"}
    assert client.get(f"/transfers/{tid}").json()["status"] == "IN_FLIGHT"
    # 被拒后仍可正常办理签收
    assert client.post(f"/transfers/{tid}/receipt", json={"received_qty": 300}).status_code == 200


def test_receipt_resend_no_duplicate_sell_receipt(client):
    t = in_flight(client, 300)
    tid = t["transfer_id"]
    assert reserve(client, tid, 300).status_code == 201
    r = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 300})
    assert r.status_code == 200
    sell_id = r.json()["reservation"]["sell"]["sell_id"]
    sells_before = client.get("/accounts/B/sells").json()
    # 签收重送: 幂等, 不重复入账, 也不重复卖出
    r2 = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 300})
    assert r2.status_code == 200 and r2.json()["replay"] is True
    assert r2.json()["reservation"]["sell"]["sell_id"] == sell_id
    assert client.get("/accounts/B/position").json()["total_qty"] == 0
    assert client.get("/accounts/B/sells").json() == sells_before
    # 预约重送同样幂等
    r3 = reserve(client, tid, 300)
    assert r3.status_code == 201 and r3.json()["replay"] is True
    assert r3.json()["sell"]["sell_id"] == sell_id
    # 签收后不得新预约(该单已有预约则按上面幂等), 换一张已签收单也不允许
    open_lot(client, "A", "2024-02-01", 1, 10, 1000)
    tidx = client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 10}).json()["transfer_id"]
    assert client.post(f"/transfers/{tidx}/receipt", json={"received_qty": 10}).status_code == 200
    assert reserve(client, tidx, 10).status_code == 409


# ---------- 中断恢复 ----------

def test_restart_resumes_signed_reservation(tmp_path):
    db = str(tmp_path / "restart.db")
    app = create_app(db)
    with TestClient(app) as c:
        open_lot(c, "A", "2024-01-05", 1, 200, 1000)
        tid = c.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 200}).json()["transfer_id"]
        assert reserve(c, tid, 150).status_code == 201
        assert c.post(f"/transfers/{tid}/receipt", json={"received_qty": 150}).status_code == 200
        assert c.get(f"/transfers/{tid}/sell-reservation").json()["status"] == "COMPLETED"

    # 模拟"签收事务已提交、卖出回执事务未提交"时进程中断:
    # 真实崩溃只会留下已冻结、未扣股的到账批次, 不会出现数量被扣的记录
    import sqlite3
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM sells")
    conn.execute("DELETE FROM sell_lots")
    conn.execute("UPDATE sell_reservations SET status = 'SETTLING', sell_id = NULL")
    for lot_id, qty in conn.execute(
        "SELECT lot_id, qty_reserved FROM reservation_lots WHERE reservation_id = "
        "(SELECT id FROM sell_reservations WHERE transfer_id = ?)", (tid,)
    ):
        conn.execute("UPDATE lots SET qty = qty + ?, frozen = frozen + ? WHERE id = ?", (qty, qty, lot_id))
    conn.commit()
    conn.close()

    # 重启: 继续办理, 生成且只生成一张卖出回执
    app2 = create_app(db)
    with TestClient(app2) as c2:
        got = c2.get(f"/transfers/{tid}/sell-reservation").json()
        assert got["status"] == "COMPLETED" and got["sell"] is not None
        assert got["sell"]["qty"] == 150
        assert [(l["qty"], l["cost_cents"]) for l in got["sell"]["lots"]] == [(150, 1000)]
        # 普通卖出取不走已签收预约股份: 预约卖出已在同一事务扣减, 冻结归零、到账批次清零
        pos = c2.get("/accounts/B/position").json()
        assert pos["total_frozen"] == 0 and pos["total_qty"] == 0
    # 再次重启不重复生成回执
    app3 = create_app(db)
    with TestClient(app3) as c3:
        got3 = c3.get(f"/transfers/{tid}/sell-reservation").json()
        assert got3["sell"]["sell_id"] == got["sell"]["sell_id"]
        assert len(c3.get("/accounts/B/sells").json()) == 1


# ---------- 两阶段: 签收生效但回执未生成 ----------

def test_receipt_resend_also_completes_pending_settlement(client, monkeypatch):
    """签收已提交但回执未生成时重送签收: 返回前应补办, 且只生成一张回执。"""
    t = in_flight(client, 100)
    tid = t["transfer_id"]
    assert reserve(client, tid, 100).status_code == 201
    monkeypatch.setattr(main_mod, "_execute_reservation", lambda conn, resv: None)
    assert client.post(f"/transfers/{tid}/receipt", json={"received_qty": 100}).status_code == 200
    assert client.get(f"/transfers/{tid}/sell-reservation").json()["status"] == "SETTLING"

    monkeypatch.undo()
    r = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 100})
    assert r.status_code == 200 and r.json()["replay"] is True
    assert r.json()["reservation"]["status"] == "COMPLETED"
    assert len(client.get("/accounts/B/sells").json()) == 1


def test_recovery_finishes_pending_reservation_on_signed_transfer(tmp_path):
    """异常遗留: 签收已提交但预约仍 PENDING, 查询时应先占冻结再补出唯一回执。"""
    db = str(tmp_path / "pending.db")
    app = create_app(db)
    with TestClient(app) as c:
        open_lot(c, "A", "2024-01-05", 1, 100, 1000)
        tid = c.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 100}).json()["transfer_id"]
        assert reserve(c, tid, 100).status_code == 201
        assert c.post(f"/transfers/{tid}/receipt", json={"received_qty": 100}).status_code == 200

    # 把预约回退到"签收已提交、预约未办理"的中间态(撤销回执、冻结与扣股)
    import sqlite3
    conn = sqlite3.connect(db)
    for lot_id, qty in conn.execute(
        "SELECT lot_id, qty_reserved FROM reservation_lots WHERE reservation_id = "
        "(SELECT id FROM sell_reservations WHERE transfer_id = ?)", (tid,)
    ):
        conn.execute("UPDATE lots SET qty = qty + ?, frozen = 0 WHERE id = ?", (qty, lot_id))
    conn.execute("DELETE FROM sells")
    conn.execute("DELETE FROM sell_lots")
    conn.execute("DELETE FROM reservation_lots")
    conn.execute("UPDATE sell_reservations SET status = 'PENDING', qty_to_sell = 0, sell_id = NULL")
    conn.commit()
    conn.close()

    app2 = create_app(db)
    with TestClient(app2) as c2:
        got = c2.get(f"/transfers/{tid}/sell-reservation").json()
        assert got["status"] == "COMPLETED" and got["sell"]["qty"] == 100
        assert len(c2.get("/accounts/B/sells").json()) == 1
        assert c2.get("/accounts/B/position").json()["total_frozen"] == 0


# ---------- 两阶段: 签收生效但回执未生成 ----------

def test_shares_frozen_before_sell_receipt_generated(client, monkeypatch):
    """签收生效、回执未生成时, 预约占用股份应已冻结, 普通卖出取不走。"""
    open_lot(client, "B", "2023-12-20", 1, 30, 1400)
    t = in_flight(client, 100)
    tid = t["transfer_id"]
    assert reserve(client, tid, 100).status_code == 201

    real_execute = main_mod._execute_reservation

    def noop_execute(conn, reservation):
        return None  # 模拟"签收已提交, 回执尚未生成"

    monkeypatch.setattr(main_mod, "_execute_reservation", noop_execute)
    r = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 100})
    assert r.status_code == 200
    resv = r.json()["reservation"]
    assert resv["status"] == "SETTLING" and resv["sell"] is None
    # 签收已生效: 转仓单 RECEIVED, 到账 100 股全部被预约冻结
    assert client.get(f"/transfers/{tid}").json()["status"] == "RECEIVED"
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["total_qty"] == 130 and pos_b["total_frozen"] == 100
    assert pos_b["total_available"] == 30
    # 普通卖出只能拿到 30 股, 预约的 100 股取不走(即便回执尚未生成)
    assert client.post("/accounts/B/sells", json={"qty": 31}).status_code == 409
    assert client.post("/accounts/B/sells", json={"qty": 30}).status_code == 201

    # 恢复办理后, 回执恰好一张, 冻结释放
    monkeypatch.setattr(main_mod, "_execute_reservation", real_execute)
    got = client.get(f"/transfers/{tid}/sell-reservation").json()
    assert got["status"] == "COMPLETED" and got["sell"]["qty"] == 100
    assert client.get("/accounts/B/position").json()["total_frozen"] == 0


# ---------- 多批次按原冻结顺序扣股 ----------

def test_sell_receipt_uses_arrived_lots_in_original_order(client):
    open_lot(client, "B", "2023-12-20", 1, 50, 1400)  # B 原有更早批次, 不应被预约卖出使用
    open_lot(client, "A", "2024-01-05", 1, 200, 1000)
    open_lot(client, "A", "2024-01-05", 2, 100, 1100)
    open_lot(client, "A", "2024-02-01", 1, 100, 1200)
    tid = client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 350}).json()["transfer_id"]
    assert reserve(client, tid, 300).status_code == 201

    # 实收 250: A 侧按 lot1 200 + lot2 50 到账; 预约上限 300 -> 卖 250
    r = client.post(f"/transfers/{tid}/receipt", json={"received_qty": 250})
    assert r.status_code == 200
    resv = r.json()["reservation"]
    assert resv["sell"]["qty"] == 250
    # 只从本单到账批次按原冻结顺序: 2024-01-05/批次1 200 + 2024-01-05/批次2 50
    assert [(l["buy_date"], l["batch_no"], l["qty"], l["cost_cents"]) for l in resv["sell"]["lots"]] == [
        ("2024-01-05", 1, 200, 1000),
        ("2024-01-05", 2, 50, 1100),
    ]
    # B 原有批次原封不动
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["total_qty"] == 50
    assert pos_b["lots"][0]["buy_date"] == "2023-12-20" and pos_b["lots"][0]["qty"] == 50


# ---------- 兼容旧库 / 原 API 字段 ----------

def test_legacy_db_upgrades_in_place(tmp_path):
    """旧 SQLite 卷(无预约列/表)可直接续用。"""
    import sqlite3
    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE lots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, buy_date TEXT NOT NULL,
            batch_no INTEGER NOT NULL, qty INTEGER NOT NULL CHECK (qty >= 0),
            frozen INTEGER NOT NULL DEFAULT 0 CHECK (frozen >= 0), cost_cents INTEGER NOT NULL,
            origin TEXT NOT NULL DEFAULT 'SYNTH', created_at TEXT NOT NULL);
        CREATE TABLE transfers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, from_account TEXT NOT NULL, to_account TEXT NOT NULL,
            symbol TEXT NOT NULL, qty_requested INTEGER NOT NULL, qty_received INTEGER,
            status TEXT NOT NULL, created_at TEXT NOT NULL, received_at TEXT);
        CREATE TABLE transfer_lots (
            transfer_id INTEGER NOT NULL, lot_id INTEGER NOT NULL, qty_frozen INTEGER NOT NULL,
            qty_received INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (transfer_id, lot_id));
        CREATE TABLE sells (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, symbol TEXT NOT NULL,
            qty INTEGER NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE sell_lots (
            sell_id INTEGER NOT NULL, lot_id INTEGER NOT NULL, qty INTEGER NOT NULL,
            cost_cents INTEGER NOT NULL, buy_date TEXT NOT NULL, batch_no INTEGER NOT NULL,
            PRIMARY KEY (sell_id, lot_id));
        INSERT INTO lots (account, buy_date, batch_no, qty, cost_cents, origin, created_at)
            VALUES ('A', '2024-01-05', 1, 100, 1000, 'SYNTH', '2024-01-05T00:00:00+00:00');
        INSERT INTO sells (account, symbol, qty, created_at) VALUES ('A', 'SIMU', 10, '2024-01-06T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    app = create_app(db)
    with TestClient(app) as c:
        pos = c.get("/accounts/A/position").json()
        assert pos["total_qty"] == 100
        sells = c.get("/accounts/A/sells").json()
        assert len(sells) == 1 and sells[0]["reservation_id"] is None
        # 旧库上仍可正常下单
        assert c.post("/accounts/A/sells", json={"qty": 20}).status_code == 201
        tid = c.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 50}).json()["transfer_id"]
        assert reserve(c, tid, 50).status_code == 201
        assert c.post(f"/transfers/{tid}/receipt", json={"received_qty": 50}).status_code == 200
        assert c.get(f"/transfers/{tid}/sell-reservation").json()["status"] == "COMPLETED"

        # 原有转仓 API 字段保持不变
        t = c.get(f"/transfers/{tid}").json()
        assert {"transfer_id", "from_account", "to_account", "symbol", "qty_requested",
                "qty_received", "status", "created_at", "received_at", "lines"} <= set(t)
