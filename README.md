# 券商模拟盘 · 股票转仓 API

FastAPI 接单 + SQLite 存持仓。单标的(`SIMU`)、两账户(`A` → `B`)单向转仓,每次只挂一笔在途转仓。

## 规则

- **开账**:用合成买入批次(`POST /accounts/{account}/lots`),每批含买入日、批次号、股数、每股成本(整数分)。
- **扣减顺序**(冻结/卖出/签收共用):买入日升序,同日按批次号升序,再按批次主键兜底。
- **申请转仓**(`POST /transfers`):按上述顺序冻结股份;已有在途单时拒绝(每次只挂一笔)。
- **在途期间**:转出方只能卖未冻结股份(顺序不变);转入方只能卖已到账股份(在途股份不在其账上)。
- **签收**(`POST /transfers/{id}/receipt`):按原冻结顺序转入实收股数,可为 0、最多为申请股数,余股解冻;到账批次保留原买入日、批次号、成本,与转入方原有持仓合并后按同一顺序扣减。
- **失败与幂等**:签收校验失败(如实收 > 申请)时两边持仓与冻结照旧(事务回滚);同一转仓重复签收只入账一次,重送返回原结果。
- **卖出回执**(`POST /accounts/{account}/sells`):列出所用批次(买入日、批次号、股数、每股成本)与总成本。

### 转仓在途预约卖出

- **预约**(`POST /transfers/{id}/sell-reservation`,body `{"qty_limit": N}`):转入方可在转仓在途时按转仓单预约模拟卖出,每张转仓单只接一笔。`qty_limit` 须为正整数且不超过申请股数(`qty_requested`),否则 422/400 且不落账。相同上限重送返回原预约(`replay:true`),改上限则 409 退回,原预约不变。
- **签收生效后自动卖出**(两阶段):签收事务内先按原冻结顺序从**本单新到账批次**冻结预约占用股份并提交,股份从此刻起普通卖出取不走(即使回执还没生成);随后独立事务生成卖出回执。卖出数为 `min(qty_limit, 实收股数)`,回执只含本单到账批次,普通卖出的回执 `reservation_id`/`transfer_id` 为 `null`。
- **零到账**:预约直接结单(`COMPLETED_ZERO`),不生成卖出回执。不足额签收时按实收数卖出,未用尽的上限不追加后续卖出。
- **中断恢复**:预约状态机 `PENDING → SETTLING → COMPLETED / COMPLETED_ZERO`。`SETTLING` 表示签收已提交、回执待生成;重启(`create_app`)、按单查询预约、签收重送、普通卖出前都会自动补办,每笔预约最多一张卖出回执(唯一索引兜底)。
- **查询**:`GET /transfers/{id}/sell-reservation` 按转仓单号返回预约状态、`qty_limit`、`qty_to_sell` 与已有回执 `sell`(未生成时为 `null`)。`GET /examples` 汇总了可直接在 /docs 试用的合成请求体。
- **兼容**:预约或签收被拒时账面照旧;原有 API 字段保持不变;旧 SQLite 卷就地补列(`lots.source_transfer_id`、`sells.reservation_id`)后可续用,不重建表。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

本地开发(不用 Docker):

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload        # http://localhost:8000/docs
python -m pytest tests/ -v           # 自测
./scripts/demo.sh                    # 对运行中的服务重放完整演示
```

数据文件由 `DB_PATH` 指定(compose 中为 `/data/simu.db`,挂在命名卷上)。

## 在 /docs 演示:在途卖出 + 不足额签收

打开 `http://localhost:8000/docs`,依次 Try it out:

**1. 开账** — `POST /accounts/{account}/lots`

| account | buy_date | batch_no | qty | cost_cents |
|---|---|---|---|---|
| A | 2024-01-05 | 1 | 1000 | 1050 |
| A | 2024-01-05 | 2 | 500 | 1100 |
| A | 2024-02-01 | 1 | 800 | 990 |
| B | 2023-12-20 | 1 | 300 | 1500 |

**2. 申请转仓** — `POST /transfers`,body `{"from_account":"A","to_account":"B","qty":1200}`
→ 冻结 lot1 1000 + lot2 200;`GET /accounts/A/position` 可见 `total_frozen=1200, total_available=1100`。
此时再 `POST /transfers` 会 409(每次只挂一笔)。

**3. 在途卖出** — `POST /accounts/A/sells`,body `{"qty":400}`
→ 回执 `lots`:lot2 300 股 @1100 分 + lot3 100 股 @990 分(冻结的 1200 股不动,顺序不变)。
再卖 701 股 → 409(可用只剩 700)。`POST /accounts/B/sells` 卖 301 → 409(B 只有自有 300,在途 1200 不可卖)。

**4. 不足额签收** — `POST /transfers/1/receipt`,body `{"received_qty":900}`
→ lot1 到账 900、余 100 解冻,lot2 的 200 全解冻;B 新增批次 `2024-01-05 / 批次1 / 900 股 @1050 分`(原买入日、批次号、成本保留)。

**5. 幂等重送** — 再次 `POST /transfers/1/receipt`,body `{"received_qty":900}`
→ 200 且 `replay: true`,B 持仓仍是 1200,不重复入账。

**6. 合并扣减** — `POST /accounts/B/sells`,body `{"qty":1000}`
→ 回执:先用 B 原有 `2023-12-20/批次1` 300 股 @1500 分,再用到账批次 `2024-01-05/批次1` 700 股 @1050 分。

## 在 /docs 演示:在途预约卖出

建议新起一套空库(或换一组账户数据)按下面顺序试:

1. **开账** A `2024-01-05/批次1` 300 股 @1000 分;再 `POST /transfers` 申请 A→B 300 股。
2. **预约卖出** `POST /transfers/1/sell-reservation`,body `{"qty_limit":300}`
   → 201,`status: PENDING`、`sell: null`;此时 `GET /transfers/1/sell-reservation` 返回同样内容。
   相同上限重送 → 201 且 `replay: true`;改上限 200 → 409,原预约不变。
3. **不足额签收** `POST /transfers/1/receipt`,body `{"received_qty":200}`
   → 返回体的 `reservation.status: COMPLETED`、`qty_to_sell: 200`、`sell.qty: 200`;回执 `lots` 只含本单到账批次 `2024-01-05/批次1`;`GET /accounts/B/position` 可见到账已卖、冻结归零。
   `GET /transfers/1/sell-reservation` 可看到同一张 `sell` 回执(`sell_id` 非空)。
4. **零到账结单**:另申请一笔转仓并预约,`receipt` 送 `{"received_qty":0}` → 预约 `COMPLETED_ZERO`、`sell: null`,`GET /accounts/B/sells` 不新增回执。
5. **重启续办**:签收已提交但回执未生成时重启服务,`GET /transfers/{id}/sell-reservation` 会自动补出且仅补出一张卖出回执。

`scripts/demo.sh` 与上述步骤一一对应,可命令行重放。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/accounts/{account}/lots` | 合成买入批次开账 |
| GET | `/accounts/{account}/position` | 持仓(含冻结/可用) |
| POST | `/accounts/{account}/sells` | 卖出,回执含所用批次与成本 |
| GET | `/accounts/{account}/sells` | 卖出回执列表 |
| POST | `/transfers` | 申请转仓(冻结) |
| GET | `/transfers`、`/transfers/{id}` | 转仓单查询 |
| POST | `/transfers/{id}/receipt` | 签收(不足额入账、余股解冻、幂等) |
| POST | `/transfers/{id}/sell-reservation` | 在途预约卖出(上限<=申请股数,相同上限幂等) |
| GET | `/transfers/{id}/sell-reservation` | 按转仓单号查询预约状态与已有回执 |

账户、标的可用环境变量 `TRANSFER_FROM` / `TRANSFER_TO` / `SIMU_SYMBOL` 调整。
