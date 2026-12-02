"""券商模拟盘 · 股票转仓 API.

规则要点:
- 单标的(SYMBOL)、两账户(TRANSFER_FROM -> TRANSFER_TO)单向转仓, 每次只挂一笔在途转仓。
- 账户用"合成买入批次"开账: 每批含买入日、批次号、股数、每股成本(整数分)。
- 扣减顺序(冻结/卖出共用): 买入日升序, 同日按批次号升序, 再按批次主键升序兜底。
- 申请转仓即按上述顺序冻结; 在途期间转出方只能卖未冻结股份, 转入方只能卖已到账股份。
- 签收按原冻结顺序转入实收股数(可为 0, 不超过申请股数), 余股解冻;
  到账批次保留原买入日、批次号、成本, 与转入方原有持仓合并后按同一顺序扣减。
- 签收失败(校验不通过)时两边持仓与冻结量不变; 同一转仓重复签收只入账一次(幂等)。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from typing import Iterator, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

SYMBOL = os.environ.get("SIMU_SYMBOL", "SIMU")
TRANSFER_FROM = os.environ.get("TRANSFER_FROM", "A")
TRANSFER_TO = os.environ.get("TRANSFER_TO", "B")
ACCOUNTS = (TRANSFER_FROM, TRANSFER_TO)
DEFAULT_DB_PATH = os.environ.get("DB_PATH", "simu.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS lots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account     TEXT NOT NULL,
    buy_date    TEXT NOT NULL,              -- ISO 日期, 字典序即时间序
    batch_no    INTEGER NOT NULL,
    qty         INTEGER NOT NULL CHECK (qty >= 0),
    frozen      INTEGER NOT NULL DEFAULT 0 CHECK (frozen >= 0),
    cost_cents  INTEGER NOT NULL,           -- 每股成本, 整数分
    origin      TEXT NOT NULL DEFAULT 'SYNTH',  -- SYNTH=合成开账, TRANSFER=转仓到账
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transfers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    from_account  TEXT NOT NULL,
    to_account    TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    qty_requested INTEGER NOT NULL,
    qty_received  INTEGER,                  -- 在途时为 NULL
    status        TEXT NOT NULL,            -- IN_FLIGHT / RECEIVED
    created_at    TEXT NOT NULL,
    received_at   TEXT
);
CREATE TABLE IF NOT EXISTS transfer_lots (
    transfer_id  INTEGER NOT NULL REFERENCES transfers(id),
    lot_id       INTEGER NOT NULL REFERENCES lots(id),
    qty_frozen   INTEGER NOT NULL,
    qty_received INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (transfer_id, lot_id)
);
CREATE TABLE IF NOT EXISTS sells (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account    TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    qty        INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sell_lots (
    sell_id    INTEGER NOT NULL REFERENCES sells(id),
    lot_id     INTEGER NOT NULL REFERENCES lots(id),
    qty        INTEGER NOT NULL,
    cost_cents INTEGER NOT NULL,
    buy_date   TEXT NOT NULL,
    batch_no   INTEGER NOT NULL,
    PRIMARY KEY (sell_id, lot_id)
);
"""

# 冻结/卖出/签收共用的扣减顺序
LOT_ORDER = "buy_date ASC, batch_no ASC, id ASC"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    """SQLite 存取。单进程内用一把锁串行化写操作, 配合事务保证一致性。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.lock = threading.Lock()
        directory = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(directory, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        """持锁 + 事务: 异常时整体回滚, 保证失败时持仓与冻结照旧。"""
        with self.lock:
            conn = self.connect()
            try:
                with conn:
                    yield conn
            finally:
                conn.close()


# ---------- 请求模型 ----------

class LotIn(BaseModel):
    buy_date: date = Field(description="买入日 YYYY-MM-DD")
    batch_no: int = Field(ge=0, description="批次号, 同日内按它升序扣减")
    qty: int = Field(gt=0, description="股数")
    cost_cents: int = Field(ge=0, description="每股成本, 整数分")


class TransferIn(BaseModel):
    from_account: str
    to_account: str
    qty: int = Field(gt=0, description="申请转出股数")


class ReceiptIn(BaseModel):
    received_qty: int = Field(ge=0, description="实收股数, 可为 0, 不超过申请股数")


class SellIn(BaseModel):
    qty: int = Field(gt=0, description="卖出股数")


# ---------- 视图组装 ----------

def _lot_dict(row: sqlite3.Row) -> dict:
    return {
        "lot_id": row["id"],
        "buy_date": row["buy_date"],
        "batch_no": row["batch_no"],
        "cost_cents": row["cost_cents"],
        "qty": row["qty"],
        "frozen": row["frozen"],
        "available": row["qty"] - row["frozen"],
        "origin": row["origin"],
    }


def _transfer_view(conn: sqlite3.Connection, transfer_id: int) -> dict:
    t = conn.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
    if t is None:
        raise HTTPException(404, f"转仓单 {transfer_id} 不存在")
    lines = conn.execute(
        """
        SELECT tl.lot_id, tl.qty_frozen, tl.qty_received,
               l.buy_date, l.batch_no, l.cost_cents
        FROM transfer_lots tl JOIN lots l ON l.id = tl.lot_id
        WHERE tl.transfer_id = ?
        ORDER BY l.buy_date ASC, l.batch_no ASC, l.id ASC
        """,
        (transfer_id,),
    ).fetchall()
    return {
        "transfer_id": t["id"],
        "from_account": t["from_account"],
        "to_account": t["to_account"],
        "symbol": t["symbol"],
        "qty_requested": t["qty_requested"],
        "qty_received": t["qty_received"],
        "status": t["status"],
        "created_at": t["created_at"],
        "received_at": t["received_at"],
        "lines": [dict(line) for line in lines],
    }


def _sell_view(conn: sqlite3.Connection, sell_id: int) -> dict:
    s = conn.execute("SELECT * FROM sells WHERE id = ?", (sell_id,)).fetchone()
    if s is None:
        raise HTTPException(404, f"卖出单 {sell_id} 不存在")
    lines = conn.execute(
        "SELECT lot_id, buy_date, batch_no, qty, cost_cents FROM sell_lots WHERE sell_id = ? ORDER BY buy_date ASC, batch_no ASC, lot_id ASC",
        (sell_id,),
    ).fetchall()
    lots = [dict(line) for line in lines]
    total_cost = sum(line["qty"] * line["cost_cents"] for line in lots)
    return {
        "sell_id": s["id"],
        "account": s["account"],
        "symbol": s["symbol"],
        "qty": s["qty"],
        "lots": lots,  # 卖出回执: 所用批次与成本
        "total_cost_cents": total_cost,
        "avg_cost_cents": round(total_cost / s["qty"], 4) if s["qty"] else 0,
        "created_at": s["created_at"],
    }


def _available_lots(conn: sqlite3.Connection, account: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT * FROM lots WHERE account = ? AND qty - frozen > 0 ORDER BY {LOT_ORDER}",
        (account,),
    ).fetchall()


def _check_account(account: str) -> None:
    if account not in ACCOUNTS:
        raise HTTPException(400, f"未知账户 {account!r}, 本模拟盘仅支持账户 {list(ACCOUNTS)}")


# ---------- 应用工厂 ----------

def create_app(db_path: Optional[str] = None) -> FastAPI:
    store = Store(db_path or DEFAULT_DB_PATH)
    app = FastAPI(
        title="券商模拟盘 · 股票转仓 API",
        version="1.0.0",
        description=(
            f"单标的 `{SYMBOL}`, 账户 `{TRANSFER_FROM}` -> `{TRANSFER_TO}` 单向转仓, 每次只挂一笔。"
            "冻结/卖出按买入日、批次号升序扣减; 签收支持不足额且幂等。"
        ),
    )

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    # ----- 开账: 合成买入批次 -----
    @app.post("/accounts/{account}/lots", status_code=201, summary="合成买入批次开账")
    def create_lot(account: str, body: LotIn):
        _check_account(account)
        with store.session() as conn:
            cur = conn.execute(
                "INSERT INTO lots (account, buy_date, batch_no, qty, cost_cents, origin, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'SYNTH', ?)",
                (account, body.buy_date.isoformat(), body.batch_no, body.qty, body.cost_cents, _now()),
            )
            row = conn.execute("SELECT * FROM lots WHERE id = ?", (cur.lastrowid,)).fetchone()
            return _lot_dict(row)

    # ----- 持仓查询 -----
    @app.get("/accounts/{account}/position", summary="持仓(含冻结)查询")
    def position(account: str):
        _check_account(account)
        with closing(store.connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM lots WHERE account = ? AND (qty > 0 OR frozen > 0) ORDER BY {LOT_ORDER}",
                (account,),
            ).fetchall()
        lots = [_lot_dict(r) for r in rows]
        return {
            "account": account,
            "symbol": SYMBOL,
            "lots": lots,
            "total_qty": sum(l["qty"] for l in lots),
            "total_frozen": sum(l["frozen"] for l in lots),
            "total_available": sum(l["available"] for l in lots),
        }

    # ----- 卖出: 按买入日/批次号升序扣减未冻结股份, 回执列出所用批次与成本 -----
    @app.post("/accounts/{account}/sells", status_code=201, summary="卖出(回执含批次与成本)")
    def sell(account: str, body: SellIn):
        _check_account(account)
        with store.session() as conn:
            rows = _available_lots(conn, account)
            available = sum(r["qty"] - r["frozen"] for r in rows)
            if available < body.qty:
                raise HTTPException(409, f"可卖股份不足: 申请卖出 {body.qty}, 可用 {available}(在途冻结部分不可卖)")
            cur = conn.execute(
                "INSERT INTO sells (account, symbol, qty, created_at) VALUES (?, ?, ?, ?)",
                (account, SYMBOL, body.qty, _now()),
            )
            sell_id = cur.lastrowid
            remaining = body.qty
            for r in rows:
                if remaining == 0:
                    break
                take = min(r["qty"] - r["frozen"], remaining)
                conn.execute("UPDATE lots SET qty = qty - ? WHERE id = ?", (take, r["id"]))
                conn.execute(
                    "INSERT INTO sell_lots (sell_id, lot_id, qty, cost_cents, buy_date, batch_no)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (sell_id, r["id"], take, r["cost_cents"], r["buy_date"], r["batch_no"]),
                )
                remaining -= take
            return _sell_view(conn, sell_id)

    @app.get("/accounts/{account}/sells", summary="卖出回执列表")
    def list_sells(account: str):
        _check_account(account)
        with closing(store.connect()) as conn:
            ids = [r["id"] for r in conn.execute("SELECT id FROM sells WHERE account = ? ORDER BY id", (account,))]
            return [_sell_view(conn, sid) for sid in ids]

    # ----- 申请转仓: 冻结股份, 每次只挂一笔 -----
    @app.post("/transfers", status_code=201, summary="申请转仓(按买入日/批次号升序冻结)")
    def apply_transfer(body: TransferIn):
        if body.from_account != TRANSFER_FROM or body.to_account != TRANSFER_TO:
            raise HTTPException(400, f"仅支持 {TRANSFER_FROM} -> {TRANSFER_TO} 单向转仓")
        with store.session() as conn:
            inflight = conn.execute(
                "SELECT COUNT(*) AS c FROM transfers WHERE status = 'IN_FLIGHT'"
            ).fetchone()["c"]
            if inflight:
                raise HTTPException(409, "已有在途转仓, 每次只挂一笔, 请签收后再申请")
            rows = _available_lots(conn, body.from_account)
            available = sum(r["qty"] - r["frozen"] for r in rows)
            if available < body.qty:
                raise HTTPException(409, f"可转股份不足: 申请 {body.qty}, 可用 {available}")
            cur = conn.execute(
                "INSERT INTO transfers (from_account, to_account, symbol, qty_requested, status, created_at)"
                " VALUES (?, ?, ?, ?, 'IN_FLIGHT', ?)",
                (body.from_account, body.to_account, SYMBOL, body.qty, _now()),
            )
            transfer_id = cur.lastrowid
            remaining = body.qty
            for r in rows:
                if remaining == 0:
                    break
                take = min(r["qty"] - r["frozen"], remaining)
                conn.execute("UPDATE lots SET frozen = frozen + ? WHERE id = ?", (take, r["id"]))
                conn.execute(
                    "INSERT INTO transfer_lots (transfer_id, lot_id, qty_frozen) VALUES (?, ?, ?)",
                    (transfer_id, r["id"], take),
                )
                remaining -= take
            return _transfer_view(conn, transfer_id)

    @app.get("/transfers", summary="转仓单列表")
    def list_transfers():
        with closing(store.connect()) as conn:
            ids = [r["id"] for r in conn.execute("SELECT id FROM transfers ORDER BY id")]
            return [_transfer_view(conn, tid) for tid in ids]

    @app.get("/transfers/{transfer_id}", summary="转仓单详情")
    def get_transfer(transfer_id: int):
        with closing(store.connect()) as conn:
            return _transfer_view(conn, transfer_id)

    # ----- 签收: 按原顺序转入实收股数, 余股解冻; 幂等 -----
    @app.post("/transfers/{transfer_id}/receipt", summary="签收(不足额入账, 余股解冻, 幂等)")
    def receipt(transfer_id: int, body: ReceiptIn):
        with store.session() as conn:
            t = conn.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
            if t is None:
                raise HTTPException(404, f"转仓单 {transfer_id} 不存在")
            if t["status"] == "RECEIVED":
                # 幂等: 同一签收重送只入账一次, 直接返回已入账结果
                if body.received_qty != t["qty_received"]:
                    raise HTTPException(
                        409,
                        f"转仓单 {transfer_id} 已签收 {t['qty_received']} 股, "
                        f"与本次实收 {body.received_qty} 不一致, 持仓未变动",
                    )
                result = _transfer_view(conn, transfer_id)
                result["replay"] = True
                result["message"] = "重复签收: 已入账结果原样返回, 未重复入账"
                return result
            if body.received_qty > t["qty_requested"]:
                raise HTTPException(
                    400,
                    f"实收 {body.received_qty} 超过申请 {t['qty_requested']}, 签收被拒绝, 持仓与冻结未变动",
                )
            lines = conn.execute(
                """
                SELECT tl.lot_id, tl.qty_frozen, l.buy_date, l.batch_no, l.cost_cents
                FROM transfer_lots tl JOIN lots l ON l.id = tl.lot_id
                WHERE tl.transfer_id = ?
                ORDER BY l.buy_date ASC, l.batch_no ASC, l.id ASC
                """,
                (transfer_id,),
            ).fetchall()
            remaining = body.received_qty
            for line in lines:
                take = min(line["qty_frozen"], remaining)
                remaining -= take
                # 转出方: 实收部分扣减, 该批冻结全部解除(余股解冻回可卖)
                conn.execute(
                    "UPDATE lots SET qty = qty - ?, frozen = frozen - ? WHERE id = ?",
                    (take, line["qty_frozen"], line["lot_id"]),
                )
                if take:
                    # 转入方到账批次: 保留原买入日、批次号、成本
                    conn.execute(
                        "INSERT INTO lots (account, buy_date, batch_no, qty, cost_cents, origin, created_at)"
                        " VALUES (?, ?, ?, ?, ?, 'TRANSFER', ?)",
                        (t["to_account"], line["buy_date"], line["batch_no"], take, line["cost_cents"], _now()),
                    )
                conn.execute(
                    "UPDATE transfer_lots SET qty_received = ? WHERE transfer_id = ? AND lot_id = ?",
                    (take, transfer_id, line["lot_id"]),
                )
            conn.execute(
                "UPDATE transfers SET status = 'RECEIVED', qty_received = ?, received_at = ? WHERE id = ?",
                (body.received_qty, _now(), transfer_id),
            )
            return _transfer_view(conn, transfer_id)

    return app


app = create_app()
