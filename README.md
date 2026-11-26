# 乡村团购的离线收款、分点履约与退货

商户金额以分计，取货点记录实物数量，款项回执则列具体订单行。账务时刻和柜台领货不是同一来源。

所有资料供本地联调，为合成记录。`samples/register.json` 是基础台账，`samples/intake.json` 是送达的业务事实，`samples/receipts.json` 是对端查询合同。

## 本地资料端

使用 Python 3.11.2 标准库。服务只监听回环地址。

```sh
python3 -m unittest -v
python3 partner_feed.py --port 8765
```

- `GET /register` 读取台账。
- `GET /intake?since=0&limit=50` 读取一页到达记录，将返回的 `cursor` 传给下一次查询的 `since`。消息含 `sequence`、`at`、`source`、`facts`，其中 `at` 是收到记录的时间，业务发生时间可在 `facts` 中明确报告。
- `GET /receipt?action=操作&desk=经办方&ref=编号` 以三项值匹配样例。对端返回 `evidence` 作为独立事实。标记 `delayed` 的样例首次查询返回 503，后续可以读取回执。未知编号返回 404。联调端不会自行办理业务操作。

通过 `--samples` 指定另一组同名资料可换样例。临时不可查的状态按联调进程保存。

## 业务后端

`backend.py` 是办理订单的后端，资料端只提供独立证据，后端按证据落账。同样只用标准库、只监听回环地址：

```sh
python3 partner_feed.py --port 8765      # 资料端
python3 backend.py --port 8770 --evidence-url http://127.0.0.1:8765
```

除 `GET /health` 与 `POST /admin/actors`（管理员令牌，见 `--admin-token`）外，所有接口要求 `Authorization: Bearer <token>`，令牌在建身份时发放。角色为 `merchant`、`site`、`clerk`、`customer`，跨角色调用返回 403。

### 核心规则

- **凭条幂等**：同一 `tx_ref` 重复送达只受理一次，重复请求回放原记录（带 `replay: true`），不产生第二份发货权益；同号凭条指向不同订单行返回 409。
- **付款三态**：`unverified` → 凭对端证据转 `credited` 或 `failed`。未核实前拒绝第二张凭条（`payment_pending_verification`），订单视图的 `retry_allowed` 保持 false；只有确认 `failed` 且无未核实凭条时才置 true，允许提示客户再付。已 `credited` 的订单行不能再次收款。
- **证据核实**：`POST /receipts/{tx_ref}/verifications` 向资料端查 `rural-payment/settlement`。对端 503 或 404 时返回 202 且业务状态不变，可稍后重试；网络调用在锁外执行，结论再入锁落账。
- **履约独立于收款**：移库（`POST /orders/{id}/moves`）、代领签收（`/pickups`）不看付款状态。移库只作用于未交货数量，超过未交货量返回 `units_already_delivered`，已签收记录保留原取货点。每个未交货腿在所在点形成库存占用，别的点无法把它当可分库存；签收同时扣减实物库存与占用。
- **退货以实物核对为准**：`/returns` 先登记为 `pending`，不回补库存；`POST /returns/{id}/verifications` 查 `inventory-return` 证据，`resellable=true` 才增量回补可售库存，`false` 则记 `rejected` 且库存不变。
- **退款由支付经办判断**：`POST /refunds` 按已结算商户、原付款（必须有 `credited` 凭条覆盖该订单行）和对应订单行评估。退货仍在核对时退款为 `checking`，核对结论落定后自动转 `approved`/`denied`；其他商户已签收的货不受影响，照常结算。退款数量不能超过实物收回数量。
- **权限范围**：商户可复查自己的商品占用、完成销售与退款差额（`GET /merchant/overview`）；顾客只能查自己的凭证（`GET /me/orders`、`/me/receipts/{tx_ref}`）；取货点看本点库存、预留与退货（`GET /site/overview`）。
- **结算**：`POST /settlements` 按商户汇总已核实到账且已签收的销售额，扣减已批准的退款，输出净额并把退款标记为 `settled`。

### 接口一览

| 方法与路径 | 角色 | 用途 |
| --- | --- | --- |
| `POST /admin/actors` | 管理员 | 建商户/取货点/经办/顾客身份并发放令牌 |
| `POST /products` | merchant | 登记商品与单价（分） |
| `POST /inventory` | site | 设置/增减本点可售库存，低于占用时拒绝 |
| `POST /orders` | merchant | 组复合订单（可含多商户商品），逐行预留到取货点 |
| `POST /orders/{id}/moves` | site/merchant/clerk | 未交货数量改取货点 |
| `POST /orders/{id}/pickups` | site | 代领确认、签收出库 |
| `POST /orders/{id}/returns` | site | 收回退货，先记 pending |
| `POST /returns/{id}/verifications` | site/clerk | 按资料端证据核对退货能否再卖 |
| `POST /receipts` | clerk | 受理收款凭条（幂等） |
| `POST /receipts/{tx_ref}/verifications` | clerk | 核实到账状态 |
| `POST /refunds` | clerk | 登记并评估退款 |
| `POST /refunds/{id}/evaluations` | clerk | 退货结论变化后重新评估 |
| `POST /settlements` | clerk | 按商户结算销售与退款差额 |
| `GET /merchant/overview`、`/site/overview`、`/clerk/refunds` | 对应角色 | 分项复查 |
| `GET /orders/{id}` | 有权限的相关方 | 订单全貌（腿、签收、退货、凭条、退款） |
| `GET /me/orders[/{id}]`、`/me/receipts/{tx_ref}` | customer | 顾客只查自己的凭证与各段履约 |

`test_backend.py` 含 20 个用例，其中 `EndToEndWithFeedTest` 会启动真实资料端，按 `samples/` 的故事跑通凭条延迟、调点签收、退货拒收回补与两商户独立结算。
