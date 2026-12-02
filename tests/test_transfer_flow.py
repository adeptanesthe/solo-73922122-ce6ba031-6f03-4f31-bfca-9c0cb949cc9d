import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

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


def test_full_flow_inflight_sell_and_partial_receipt(client):
    """主流程: 开账 -> 申请转仓冻结 -> 在途卖出 -> 不足额签收 -> 幂等重送 -> 合并扣减卖出。"""
    # 1. 合成买入批次开账
    open_lot(client, "A", "2024-01-05", 1, 1000, 1050)
    open_lot(client, "A", "2024-01-05", 2, 500, 1100)
    open_lot(client, "A", "2024-02-01", 1, 800, 990)
    open_lot(client, "B", "2023-12-20", 1, 300, 1500)

    pos = client.get("/accounts/A/position").json()
    assert pos["total_qty"] == 2300 and pos["total_available"] == 2300

    # 2. 申请转仓 1200 股: 按买入日/批次号升序冻结 lot1 1000 + lot2 200
    r = client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 1200})
    assert r.status_code == 201, r.text
    t = r.json()
    assert t["status"] == "IN_FLIGHT" and t["qty_received"] is None
    assert [(l["lot_id"], l["qty_frozen"]) for l in t["lines"]] == [(1, 1000), (2, 200)]

    pos = client.get("/accounts/A/position").json()
    assert pos["total_frozen"] == 1200 and pos["total_available"] == 1100

    # 每次只挂一笔: 在途期间再申请 -> 409
    r = client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 10})
    assert r.status_code == 409

    # 3. 在途卖出: 转出方只能卖未冻结股份, 顺序不变
    r = client.post("/accounts/A/sells", json={"qty": 400})
    assert r.status_code == 201, r.text
    s = r.json()
    assert [(l["lot_id"], l["qty"], l["cost_cents"]) for l in s["lots"]] == [(2, 300, 1100), (3, 100, 990)]
    assert s["total_cost_cents"] == 300 * 1100 + 100 * 990

    # 冻结部分不可卖: A 当前可用 = lot2(200冻)0 + lot3 700 = 700
    r = client.post("/accounts/A/sells", json={"qty": 701})
    assert r.status_code == 409

    # 转入方只能卖已到账股份: 在途 1200 股不可卖, 只有自有 300 股
    r = client.post("/accounts/B/sells", json={"qty": 301})
    assert r.status_code == 409

    # 4. 不足额签收: 申请 1200, 实收 900 -> lot1 到账 900, lot1 余 100 解冻, lot2 200 全解冻
    r = client.post("/transfers/1/receipt", json={"received_qty": 900})
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["status"] == "RECEIVED" and t["qty_received"] == 900
    assert [(l["lot_id"], l["qty_received"]) for l in t["lines"]] == [(1, 900), (2, 0)]

    pos_a = client.get("/accounts/A/position").json()
    assert pos_a["total_qty"] == 1000 and pos_a["total_frozen"] == 0
    lots_a = {l["lot_id"]: l for l in pos_a["lots"]}
    assert lots_a[1]["qty"] == 100   # 1000 - 900 实收
    assert lots_a[2]["qty"] == 200   # 500 - 300 在途卖出
    assert lots_a[3]["qty"] == 700   # 800 - 100 在途卖出

    # 到账批次保留原买入日/批次号/成本
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["total_qty"] == 1200
    transferred = [l for l in pos_b["lots"] if l["origin"] == "TRANSFER"]
    assert len(transferred) == 1
    assert (transferred[0]["buy_date"], transferred[0]["batch_no"], transferred[0]["cost_cents"]) == (
        "2024-01-05", 1, 1050,
    )
    assert transferred[0]["qty"] == 900

    # 5. 幂等: 重送同一签收只入账一次
    r = client.post("/transfers/1/receipt", json={"received_qty": 900})
    assert r.status_code == 200 and r.json()["replay"] is True
    assert client.get("/accounts/B/position").json()["total_qty"] == 1200  # 未变成 2100
    # 实收数不一致的重送 -> 409, 且持仓不变
    r = client.post("/transfers/1/receipt", json={"received_qty": 800})
    assert r.status_code == 409
    assert client.get("/accounts/B/position").json()["total_qty"] == 1200

    # 6. 到账批次与原有持仓合并, 按买入日/批次号升序扣减, 回执列出批次与成本
    r = client.post("/accounts/B/sells", json={"qty": 1000})
    assert r.status_code == 201, r.text
    s = r.json()
    assert [(l["buy_date"], l["batch_no"], l["qty"], l["cost_cents"]) for l in s["lots"]] == [
        ("2023-12-20", 1, 300, 1500),  # 原有持仓先用
        ("2024-01-05", 1, 700, 1050),  # 转仓到账批次
    ]
    assert s["total_cost_cents"] == 300 * 1500 + 700 * 1050

    # 7. 签收完成后可再申请; 实收 0 时全部解冻、两边不变
    r = client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 100})
    assert r.status_code == 201
    r = client.post("/transfers/2/receipt", json={"received_qty": 0})
    assert r.status_code == 200 and r.json()["qty_received"] == 0
    pos_a = client.get("/accounts/A/position").json()
    assert pos_a["total_qty"] == 1000 and pos_a["total_frozen"] == 0
    assert client.get("/accounts/B/position").json()["total_qty"] == 200


def test_receipt_over_requested_rejected_and_state_unchanged(client):
    open_lot(client, "A", "2024-01-05", 1, 500, 1000)
    client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 300})
    before_a = client.get("/accounts/A/position").json()
    before_b = client.get("/accounts/B/position").json()
    r = client.post("/transfers/1/receipt", json={"received_qty": 301})
    assert r.status_code == 400
    # 签收失败: 两边持仓与冻结照旧
    assert client.get("/accounts/A/position").json() == before_a
    assert client.get("/accounts/B/position").json() == before_b
    assert client.get("/transfers/1").json()["status"] == "IN_FLIGHT"


def test_transfer_insufficient_and_direction(client):
    open_lot(client, "A", "2024-01-05", 1, 100, 1000)
    r = client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 101})
    assert r.status_code == 409
    r = client.post("/transfers", json={"from_account": "B", "to_account": "A", "qty": 1})
    assert r.status_code == 400
    r = client.post("/transfers/99/receipt", json={"received_qty": 0})
    assert r.status_code == 404


def test_sell_receipt_recorded(client):
    open_lot(client, "A", "2024-01-05", 2, 100, 1100)
    open_lot(client, "A", "2024-01-05", 1, 100, 1000)  # 同日批次号小先扣
    r = client.post("/accounts/A/sells", json={"qty": 150})
    assert r.status_code == 201
    s = r.json()
    assert [(l["batch_no"], l["qty"], l["cost_cents"]) for l in s["lots"]] == [(1, 100, 1000), (2, 50, 1100)]
    sells = client.get("/accounts/A/sells").json()
    assert len(sells) == 1 and sells[0]["sell_id"] == s["sell_id"]
