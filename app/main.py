"""券商模拟盘 · 股票转仓 API.

规则要点:
- 单标的(SYMBOL)、两账户(TRANSFER_FROM -> TRANSFER_TO)单向转仓, 每次只挂一笔在途转仓。
- 账户用"合成买入批次"开账: 每批含买入日、批次号、股数、每股成本(整数分)。
- 扣减顺序(冻结/卖出共用): 买入日升序, 同日按批次号升序, 再按批次主键升序兜底。
- 申请转仓即按上述顺序冻结; 在途期间转出方只能卖未冻结股份, 转入方只能卖已到账股份。
- 签收按原冻结顺序转入实收股数(可为 0, 不超过申请股数), 余股解冻;
  到账批次保留原买入日、批次号、成本, 与转入方原有持仓合并后按同一顺序扣减。
- 签收失败(校验不通过)时两边持仓与冻结量不变; 同一转仓重复签收只入账一次(幂等)。
- 转入方可在在途期间按转仓单预约模拟卖出, 每张转仓单最多一笔预约;
  卖出上限为正整数且不超过申请股数, 相同上限重送返回原预约, 改上限则拒绝。
- 签收生效后自动卖出 min(卖出上限, 实收股数), 只从本单新到账批次按原冻结顺序扣股;
  预约占用的股份在签收事务内即冻结, 卖出回执未生成前普通卖出也取不走。
  零到账直接结单且不生成卖出回执; 已签收预约在重启后继续办理, 每笔最多一张卖出回执。
"""
from __future__ import annotations

import os
import logging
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
    source_transfer_id INTEGER REFERENCES transfers(id),  -- 转仓到账批次来源单号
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
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account       TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    qty           INTEGER NOT NULL,
    created_at    TEXT NOT NULL,
    reservation_id INTEGER             -- 预约卖出成交时关联到预约; 普通卖出为 NULL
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
-- 转入方按转仓单预约卖出。一张转仓单最多一笔预约, 每笔预约最多一张卖出回执。
CREATE TABLE IF NOT EXISTS sell_reservations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    transfer_id  INTEGER NOT NULL UNIQUE REFERENCES transfers(id),
    account      TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    qty_limit    INTEGER NOT NULL CHECK (qty_limit > 0),  -- 卖出上限, 正整数
    status       TEXT NOT NULL,  -- PENDING / SETTLING / COMPLETED / COMPLETED_ZERO
    qty_to_sell  INTEGER NOT NULL DEFAULT 0,              -- min(上限, 实收)
    created_at   TEXT NOT NULL,
    completed_at TEXT,
    sell_id      INTEGER REFERENCES sells(id)
);
-- 签收生效后, 预约从本单新到账批次中占用的股份(按原冻结顺序)
CREATE TABLE IF NOT EXISTS reservation_lots (
    reservation_id INTEGER NOT NULL REFERENCES sell_reservations(id),
    lot_id         INTEGER NOT NULL REFERENCES lots(id),
    qty_reserved   INTEGER NOT NULL,
    PRIMARY KEY (reservation_id, lot_id)
);
"""

# 旧库升级后再建索引(此时 sells.reservation_id 已补齐)
INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS ux_sells_reservation
    ON sells(reservation_id) WHERE reservation_id IS NOT NULL;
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
            self._migrate(conn)
            conn.executescript(INDEXES)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """就地升级旧库: 只补列, 不重建表, 旧数据可继续使用。"""
        lot_cols = {r["name"] for r in conn.execute("PRAGMA table_info(lots)").fetchall()}
        if "source_transfer_id" not in lot_cols:
            # 旧库已有到账批次没有来源单号; 旧数据不涉及预约, 保留原样
            conn.execute("ALTER TABLE lots ADD COLUMN source_transfer_id INTEGER")
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(sells)").fetchall()}
        if "reservation_id" not in cols:
            conn.execute("ALTER TABLE sells ADD COLUMN reservation_id INTEGER")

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
    model_config = {"json_schema_extra": {"examples": [
        {"buy_date": "2024-01-05", "batch_no": 1, "qty": 300, "cost_cents": 1000}]}}

    buy_date: date = Field(description="买入日 YYYY-MM-DD")
    batch_no: int = Field(ge=0, description="批次号, 同日内按它升序扣减")
    qty: int = Field(gt=0, description="股数")
    cost_cents: int = Field(ge=0, description="每股成本, 整数分")


class TransferIn(BaseModel):
    model_config = {"json_schema_extra": {"examples": [
        {"from_account": "A", "to_account": "B", "qty": 300}]}}

    from_account: str
    to_account: str
    qty: int = Field(gt=0, description="申请转出股数")


class ReceiptIn(BaseModel):
    model_config = {"json_schema_extra": {"examples": [{"received_qty": 200}, {"received_qty": 0}]}}

    received_qty: int = Field(ge=0, description="实收股数, 可为 0, 不超过申请股数")


class SellIn(BaseModel):
    model_config = {"json_schema_extra": {"examples": [{"qty": 50}]}}

    qty: int = Field(gt=0, description="卖出股数")


class ReservationIn(BaseModel):
    model_config = {"json_schema_extra": {"examples": [{"qty_limit": 300}]}}

    qty_limit: int = Field(gt=0, description="卖出上限, 正整数且不超过该转仓单申请股数")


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
        "reservation_id": s["reservation_id"],
        "transfer_id": _sell_transfer_id(conn, s["reservation_id"]),
    }


def _sell_transfer_id(conn: sqlite3.Connection, reservation_id: Optional[int]) -> Optional[int]:
    if reservation_id is None:
        return None
    row = conn.execute(
        "SELECT transfer_id FROM sell_reservations WHERE id = ?", (reservation_id,)
    ).fetchone()
    return row["transfer_id"] if row else None


def _reservation_view(conn: sqlite3.Connection, reservation_id: int) -> dict:
    """预约视图: 预约状态 + 已有卖出回执(每笔预约最多一张)。"""
    r = conn.execute(
        "SELECT * FROM sell_reservations WHERE id = ?", (reservation_id,)
    ).fetchone()
    if r is None:
        raise HTTPException(404, f"预约 {reservation_id} 不存在")
    return {
        "reservation_id": r["id"],
        "transfer_id": r["transfer_id"],
        "transfer_status": conn.execute(
            "SELECT status FROM transfers WHERE id = ?", (r["transfer_id"],)
        ).fetchone()["status"],
        "account": r["account"],
        "symbol": r["symbol"],
        "qty_limit": r["qty_limit"],
        "qty_to_sell": r["qty_to_sell"],
        "status": r["status"],
        "created_at": r["created_at"],
        "completed_at": r["completed_at"],
        "sell": _sell_view(conn, r["sell_id"]) if r["sell_id"] is not None else None,
    }


def _find_reservation(conn: sqlite3.Connection, transfer_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sell_reservations WHERE transfer_id = ?", (transfer_id,)
    ).fetchone()


def _reject(reason: str) -> None:
    """预约/签收业务拒绝: 抛出即整体回滚, 账面照旧。"""
    raise HTTPException(409, reason)


def _arrived_lots(conn: sqlite3.Connection, transfer_id: int) -> list[sqlite3.Row]:
    """本单新到账批次: 按转仓单号精确关联, 按原冻结顺序排列。"""
    return conn.execute(
        """
        SELECT * FROM lots
        WHERE origin = 'TRANSFER' AND source_transfer_id = ?
        ORDER BY buy_date ASC, batch_no ASC, id ASC
        """,
        (transfer_id,),
    ).fetchall()


def _reserve_after_receipt(conn: sqlite3.Connection, reservation: sqlite3.Row, t: sqlite3.Row, target: int) -> None:
    """签收生效时(同一事务)按预约占用本单新到账批次, 只冻结, 不生成回执。

    冻结在签收事务内落库, 因此普通卖出从签收生效那一刻起就取不走预约股份,
    无需等待卖出回执生成。占用按原冻结顺序从本单到账批次中取 min(上限, 实收)。
    """
    qty_to_sell = min(reservation["qty_limit"], target)
    if qty_to_sell == 0:
        # 零到账直接结单, 不生成卖出回执
        conn.execute(
            "UPDATE sell_reservations SET status = 'COMPLETED_ZERO', qty_to_sell = 0, completed_at = ?"
            " WHERE id = ?",
            (_now(), reservation["id"]),
        )
        return

    arrived = _arrived_lots(conn, t["id"])
    if sum(l["qty"] for l in arrived) != target:
        _reject("预约办理失败: 本单到账批次与实收股数不一致, 已回滚")

    # 只从本单新到账批次按原冻结顺序占用 min(上限, 实收)
    remaining = qty_to_sell
    for lot in arrived:
        if remaining == 0:
            break
        take = min(lot["qty"], remaining)
        conn.execute("UPDATE lots SET frozen = frozen + ? WHERE id = ?", (take, lot["id"]))
        conn.execute(
            "INSERT INTO reservation_lots (reservation_id, lot_id, qty_reserved) VALUES (?, ?, ?)",
            (reservation["id"], lot["id"], take),
        )
        remaining -= take
    if remaining:
        _reject("预约办理失败: 本单到账股数不足, 已回滚")
    # SETTLING: 已签收且股份已冻结, 卖出回执待办理(崩溃后可继续)
    conn.execute(
        "UPDATE sell_reservations SET status = 'SETTLING', qty_to_sell = ? WHERE id = ?",
        (qty_to_sell, reservation["id"]),
    )


def _execute_reservation(conn: sqlite3.Connection, reservation: sqlite3.Row) -> None:
    """为已签收预约生成卖出回执(每笔最多一张), 从预约冻结的批次扣股。

    幂等: 已有 sell_id 或非 SETTLING 则跳过; 重启后由恢复流程继续办理。
    卖出以 reservation_lots 的占用记录为准, 且回执与扣股在同一事务提交。
    """
    if reservation["status"] != "SETTLING" or reservation["sell_id"] is not None:
        return
    lines = conn.execute(
        """
        SELECT rl.lot_id, rl.qty_reserved, l.qty, l.frozen, l.cost_cents, l.buy_date, l.batch_no
        FROM reservation_lots rl JOIN lots l ON l.id = rl.lot_id
        WHERE rl.reservation_id = ?
        ORDER BY l.buy_date ASC, l.batch_no ASC, l.id ASC
        """,
        (reservation["id"],),
    ).fetchall()
    if sum(line["qty_reserved"] for line in lines) != reservation["qty_to_sell"]:
        raise HTTPException(
            409,
            f"预约占用记录 {sum(line['qty_reserved'] for line in lines)} 与应卖 "
            f"{reservation['qty_to_sell']} 不一致, 保持 SETTLING",
        )

    cur = conn.execute(
        "INSERT INTO sells (account, symbol, qty, created_at, reservation_id) VALUES (?, ?, ?, ?, ?)",
        (reservation["account"], SYMBOL, reservation["qty_to_sell"], _now(), reservation["id"]),
    )
    sell_id = cur.lastrowid
    for line in lines:
        conn.execute(
            "INSERT INTO sell_lots (sell_id, lot_id, qty, cost_cents, buy_date, batch_no)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (sell_id, line["lot_id"], line["qty_reserved"],
             line["cost_cents"], line["buy_date"], line["batch_no"]),
        )
        conn.execute(
            "UPDATE lots SET qty = qty - ?, frozen = frozen - ? WHERE id = ?",
            (line["qty_reserved"], line["qty_reserved"], line["lot_id"]),
        )
    conn.execute(
        "UPDATE sell_reservations SET status = 'COMPLETED', sell_id = ?, completed_at = ? WHERE id = ?",
        (sell_id, _now(), reservation["id"]),
    )


def _settle_pending(store: "Store") -> None:
    """办理所有已签收但回执未生成的预约(重启恢复 / 查询前补偿)。

    每笔预约独立事务: 单笔失败整体回滚并记录日志, 保持 SETTLING 待后补,
    预约冻结的股份仍被占用, 普通卖出取不走。
    """
    with closing(store.connect()) as conn:
        ids = [
            r["id"] for r in conn.execute(
                "SELECT id FROM sell_reservations WHERE status = 'SETTLING' ORDER BY id"
            )
        ]
    for reservation_id in ids:
        _settle_one(store, reservation_id)


def _settle_one(store: "Store", reservation_id: int) -> None:
    try:
        with store.session() as conn:
            reservation = conn.execute(
                "SELECT * FROM sell_reservations WHERE id = ?", (reservation_id,)
            ).fetchone()
            if reservation is not None:
                _execute_reservation(conn, reservation)
    except Exception:  # noqa: BLE001 - 补偿办理不阻断其它预约/请求
        logging.exception("预约 %s 办理失败, 保持 SETTLING 待后补", reservation_id)


def _recover_reservation(store: "Store", transfer_id: int) -> None:
    """按转仓单号补办预约: 已签收仍 PENDING 则先占用冻结, SETTLING 则补出回执。"""
    with closing(store.connect()) as conn:
        t = conn.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
        reservation = _find_reservation(conn, transfer_id)
    if t is None or reservation is None:
        return
    if t["status"] == "RECEIVED" and reservation["status"] == "PENDING":
        # 异常遗留(签收已提交但预约未办理): 在同一事务内占用后再补回执
        with store.session() as conn:
            current = _find_reservation(conn, transfer_id)
            if current is not None and current["status"] == "PENDING":
                _reserve_after_receipt(conn, current, t, t["qty_received"])
    _settle_one(store, reservation["id"])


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
    _settle_pending(store)  # 重启后继续办理已签收的预约
    app = FastAPI(
        title="券商模拟盘 · 股票转仓 API",
        version="1.0.0",
        description=(
            f"单标的 `{SYMBOL}`, 账户 `{TRANSFER_FROM}` -> `{TRANSFER_TO}` 单向转仓, 每次只挂一笔。"
            "冻结/卖出按买入日、批次号升序扣减; 签收支持不足额且幂等。\n\n"
            "**在途预约卖出**: 转入方可按转仓单预约一笔卖出(`qty_limit` 上限<=申请股数)。"
            "签收生效后按 `min(上限, 实收)` 自动卖出, 只扣本单新到账批次; 预约占用股份在签收事务内即冻结。"
            "零到账直接结单不出回执; 重启可继续办理已签收预约, 每笔最多一张卖出回执。"
        ),
    )

    # ----- 合成请求示例(在 /docs 一键填入) -----
    APP_EXAMPLES = {
        "开账 A 300股": {"buy_date": "2024-01-05", "batch_no": 1, "qty": 300, "cost_cents": 1000},
        "开账 B 50股": {"buy_date": "2023-12-20", "batch_no": 1, "qty": 50, "cost_cents": 1400},
        "申请转仓 300股": {"from_account": "A", "to_account": "B", "qty": 300},
        "预约卖出 上限300": {"qty_limit": 300},
        "不足额签收 200股": {"received_qty": 200},
        "零到账签收": {"received_qty": 0},
        "普通卖出 50股": {"qty": 50},
    }

    @app.get("/examples", summary="合成请求示例(可直接复制到 Try it out)")
    def examples():
        return {
            "description": "在 /docs 依次调用; 下面每个对象即对应请求体。",
            "requests": APP_EXAMPLES,
        }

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
        _settle_pending(store)  # 已签收预约先办结, 其冻结股份不会被普通卖出取走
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

    # ----- 转入方在途预约卖出: 每张转仓单最多一笔, 签收生效后自动办理 -----
    @app.post(
        "/transfers/{transfer_id}/sell-reservation",
        status_code=201,
        summary="预约卖出(在途可约, 上限<=申请股数, 相同上限幂等)",
    )
    def create_reservation(transfer_id: int, body: ReservationIn):
        with store.session() as conn:
            t = conn.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
            if t is None:
                raise HTTPException(404, f"转仓单 {transfer_id} 不存在")
            if body.qty_limit > t["qty_requested"]:
                raise HTTPException(
                    400,
                    f"卖出上限 {body.qty_limit} 超过申请股数 {t['qty_requested']}, 预约被拒绝",
                )
            existing = _find_reservation(conn, transfer_id)
            if existing is not None:
                if existing["qty_limit"] == body.qty_limit:
                    # 相同上限重送: 返回原预约(含已签收后的办理结果), 不新建
                    result = _reservation_view(conn, existing["id"])
                    result["replay"] = True
                    result["message"] = "重复预约: 返回原预约, 未新建"
                    return result
                raise HTTPException(
                    409,
                    f"转仓单 {transfer_id} 已有预约(上限 {existing['qty_limit']} 股), "
                    f"改上限需先撤回原预约, 本次未变动",
                )
            if t["status"] != "IN_FLIGHT":
                raise HTTPException(
                    409,
                    f"转仓单 {transfer_id} 已签收, 预约只能在转仓在途时办理, 本次未变动",
                )
            cur = conn.execute(
                "INSERT INTO sell_reservations (transfer_id, account, symbol, qty_limit, status, created_at)"
                " VALUES (?, ?, ?, ?, 'PENDING', ?)",
                (transfer_id, t["to_account"], SYMBOL, body.qty_limit, _now()),
            )
            reservation_id = cur.lastrowid
            result = _reservation_view(conn, reservation_id)
        return result

    @app.get(
        "/transfers/{transfer_id}/sell-reservation",
        summary="按转仓单号查询预约状态与已有卖出回执",
    )
    def get_reservation(transfer_id: int):
        _recover_reservation(store, transfer_id)  # 重启/异常遗留的预约自动办结
        with closing(store.connect()) as conn:
            t = conn.execute("SELECT id FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
            if t is None:
                raise HTTPException(404, f"转仓单 {transfer_id} 不存在")
            reservation = _find_reservation(conn, transfer_id)
            if reservation is None:
                raise HTTPException(404, f"转仓单 {transfer_id} 未预约卖出")
            return _reservation_view(conn, reservation["id"])

    # ----- 签收: 按原顺序转入实收股数, 余股解冻; 幂等 -----
    @app.post("/transfers/{transfer_id}/receipt", summary="签收(不足额入账, 余股解冻, 幂等)")
    def receipt(transfer_id: int, body: ReceiptIn):
        replay = False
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
                replay = True
            else:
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
                        # 转入方到账批次: 保留原买入日、批次号、成本; 记录来源单号供预约只扣本单批次
                        conn.execute(
                            "INSERT INTO lots (account, buy_date, batch_no, qty, cost_cents, origin,"
                            " source_transfer_id, created_at)"
                            " VALUES (?, ?, ?, ?, ?, 'TRANSFER', ?, ?)",
                            (
                                t["to_account"], line["buy_date"], line["batch_no"], take,
                                line["cost_cents"], transfer_id, _now(),
                            ),
                        )
                    conn.execute(
                        "UPDATE transfer_lots SET qty_received = ? WHERE transfer_id = ? AND lot_id = ?",
                        (take, transfer_id, line["lot_id"]),
                    )
                conn.execute(
                    "UPDATE transfers SET status = 'RECEIVED', qty_received = ?, received_at = ? WHERE id = ?",
                    (body.received_qty, _now(), transfer_id),
                )
                # 签收生效(事务 A): 只在签收事务内冻结预约占用股份, 不生成卖出回执。
                # 事务一提交, 这些股份普通卖出就取不走; 回执在事务 B 独立生成。
                reservation = _find_reservation(conn, transfer_id)
                if reservation is not None and reservation["status"] == "PENDING":
                    _reserve_after_receipt(conn, reservation, t, body.received_qty)
        # 事务 A 已提交: 再办回执(事务 B)。若中断, 重启/查询/卖出前会自动补齐,
        # 且每笔预约最多生成一张回执。重送签收同样触发补办。
        _recover_reservation(store, transfer_id)
        with closing(store.connect()) as conn:
            result = _transfer_view(conn, transfer_id)
            reservation = _find_reservation(conn, transfer_id)
            if reservation is not None:
                result["reservation"] = _reservation_view(conn, reservation["id"])
            if replay:
                result["replay"] = True
                result["message"] = "重复签收: 已入账结果原样返回, 未重复入账"
            return result

    return app


app = create_app()
