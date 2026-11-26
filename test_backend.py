"""backend.py 的规则测试：幂等收款、分点履约、退货核对、结算与权限。"""

from http.client import HTTPConnection
import json
from threading import Thread
import unittest

from backend import BackendServer, StubEvidenceClient
from partner_feed import PartnerFeed


class Client:
    def __init__(self, server, token=None):
        self.server = server
        self.token = token

    def _conn(self):
        return HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)

    def call(self, method, path, body=None):
        connection = self._conn()
        try:
            headers = {"Content-Type": "application/json"}
            if self.token:
                headers["Authorization"] = "Bearer " + self.token
            payload = json.dumps(body).encode("utf-8") if body is not None else None
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            data = json.loads(raw) if raw else {}
            return response.status, data
        finally:
            connection.close()

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body):
        return self.call("POST", path, body)


class BackendTestBase(unittest.TestCase):
    def setUp(self):
        import secrets
        self.evidence = StubEvidenceClient()
        self.server = BackendServer(0, self.evidence, secrets.token_hex(8))
        self.addCleanup(self.server.server_close)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.admin = Client(self.server, self.server.admin_token)
        self._seed_actors()

    def make_actor(self, actor_id, role, name=None):
        status, data = self.admin.post("/admin/actors",
                                       {"actor_id": actor_id, "role": role,
                                        "name": name or actor_id})
        self.assertEqual(status, 201, data)
        return Client(self.server, data["token"])

    def _seed_actors(self):
        self.farm_a = self.make_actor("farm-a", "merchant")
        self.farm_b = self.make_actor("farm-b", "merchant")
        self.hill = self.make_actor("hill-shop", "site")
        self.town = self.make_actor("town-pickup", "site")
        self.clerk = self.make_actor("clerk-1", "clerk")
        self.buyer = self.make_actor("buyer-1", "customer")
        self.buyer2 = self.make_actor("buyer-2", "customer")

    def seed_catalog(self):
        self.assertEqual(self.farm_a.post("/products",
                         {"product_id": "honey", "unit_cents": 900})[0], 201)
        self.assertEqual(self.farm_b.post("/products",
                         {"product_id": "bacon", "unit_cents": 2600})[0], 201)
        self.assertEqual(self.hill.post("/inventory",
                         {"product_id": "honey", "units": 3})[0], 200)
        self.assertEqual(self.town.post("/inventory",
                         {"product_id": "honey", "units": 2})[0], 200)
        self.assertEqual(self.hill.post("/inventory",
                         {"product_id": "bacon", "units": 1})[0], 200)

    def make_order(self, order_id="order-1"):
        body = {
            "order_id": order_id,
            "customer": "buyer-1",
            "lines": [
                {"line_id": "L1", "product_id": "honey", "units": 2,
                 "site_id": "hill-shop"},
                {"line_id": "L2", "product_id": "bacon", "units": 1,
                 "site_id": "hill-shop"},
            ],
        }
        status, data = self.farm_a.post("/orders", body)
        self.assertEqual(status, 201, data)
        return data


class AuthAndCatalogTest(BackendTestBase):
    def test_admin_only_creates_actors_and_roles_are_enforced(self):
        status, _ = self.farm_a.post("/admin/actors",
                                     {"actor_id": "x", "role": "site", "name": "x"})
        self.assertEqual(status, 401)
        status, _ = self.hill.post("/products",
                                   {"product_id": "p", "unit_cents": 10})
        self.assertEqual(status, 403)
        status, _ = self.clerk.post("/inventory",
                                    {"product_id": "honey", "units": 1})
        self.assertEqual(status, 403)
        # 健康检查公开；业务接口无 token / 未知 token 一律拒绝
        status, data = Client(self.server).call("GET", "/health")
        self.assertEqual((status, data), (200, {"status": "ok"}))
        status, _ = Client(self.server).get("/merchant/overview")
        self.assertEqual(status, 401)
        status, _ = Client(self.server, "bad-token").get("/merchant/overview")
        self.assertEqual(status, 401)

    def test_health_is_public(self):
        # 健康检查不经过业务鉴权
        status, data = Client(self.server).call("GET", "/health")
        # _actor 在 health 分支之后不会执行
        self.assertEqual((status, data), (200, {"status": "ok"}))

    def test_stock_reservation_blocks_oversell(self):
        self.seed_catalog()
        body = {"order_id": "big", "customer": "buyer-1",
                "lines": [{"line_id": "L1", "product_id": "honey",
                           "units": 4, "site_id": "hill-shop"}]}
        status, data = self.farm_a.post("/orders", body)
        self.assertEqual(status, 409)
        self.assertEqual(data["error"], "insufficient_stock")

        self.make_order()
        # 占用后 hill 点蜂蜜可分只剩 1 件（3 - 2）
        status, overview = self.hill.get("/site/overview")
        self.assertEqual(status, 200)
        honey = next(s for s in overview["stock"] if s["product_id"] == "honey")
        self.assertEqual((honey["on_hand"], honey["reserved"]), (3, 2))
        body2 = {"order_id": "big2", "customer": "buyer-1",
                 "lines": [{"line_id": "L1", "product_id": "honey",
                            "units": 2, "site_id": "hill-shop"}]}
        self.assertEqual(self.farm_a.post("/orders", body2)[0], 409)


class ReceiptIdempotencyTest(BackendTestBase):
    def test_duplicate_receipt_is_idempotent_and_conflict_rejected(self):
        self.seed_catalog()
        self.make_order()
        payload = {"tx_ref": "tx-7", "order_id": "order-1", "lines": ["L1", "L2"]}
        status, first = self.clerk.post("/receipts", payload)
        self.assertEqual((status, first["state"]), (201, "unverified"))
        # 断网重传同一张凭条：回放，不新增权益
        status, replay = self.clerk.post("/receipts", payload)
        self.assertEqual(status, 201)
        self.assertTrue(replay["replay"])
        # 同一 tx_ref 却指向不同订单行 -> 冲突
        status, data = self.clerk.post(
            "/receipts", {"tx_ref": "tx-7", "order_id": "order-1", "lines": ["L1"]})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"], "receipt_ref_conflict")
        # 库里仍然只有一张凭条
        status, order = self.clerk.get("/orders/order-1")
        self.assertEqual(len(order["receipts"]), 1)

    def test_concurrent_duplicate_receipts_register_once(self):
        self.seed_catalog()
        self.make_order()
        results = []

        def submit():
            results.append(self.clerk.post(
                "/receipts", {"tx_ref": "tx-race", "order_id": "order-1",
                              "lines": ["L1"]}))

        threads = [Thread(target=submit) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        created = [r for r in results if r[0] == 201 and not r[1].get("replay")]
        replayed = [r for r in results if r[0] == 201 and r[1].get("replay")]
        self.assertEqual(len(created), 1)
        self.assertEqual(len(replayed), 7)
        status, order = self.clerk.get("/orders/order-1")
        self.assertEqual(len(order["receipts"]), 1)

    def test_unverified_blocks_second_payment_failed_allows_retry(self):
        self.seed_catalog()
        self.make_order()
        self.clerk.post("/receipts", {"tx_ref": "tx-a", "order_id": "order-1",
                                      "lines": ["L1", "L2"]})
        # 状态未核实前不能诱导二次付款
        status, data = self.clerk.post(
            "/receipts", {"tx_ref": "tx-b", "order_id": "order-1", "lines": ["L1"]})
        self.assertEqual((status, data["error"]), (409, "payment_pending_verification"))
        status, order = self.buyer.get("/me/orders/order-1")
        self.assertEqual(order["payment_state"], "unverified")
        self.assertFalse(order["retry_allowed"])

        # 对端确认该款确实未成交 -> 可提示客户再付
        self.evidence.scripted[("rural-payment", "settlement", "tx-a")] = \
            [("ok", {"state": "failed"})]
        status, verified = self.clerk.post(
            "/receipts/tx-a/verifications", {"tx_ref": "tx-a"})
        self.assertEqual((status, verified["state"]), (200, "failed"))
        status, order = self.buyer.get("/me/orders/order-1")
        self.assertTrue(order["retry_allowed"])
        status, _ = self.clerk.post(
            "/receipts", {"tx_ref": "tx-c", "order_id": "order-1",
                          "lines": ["L1", "L2"]})
        self.assertEqual(status, 201)

    def test_credited_line_cannot_be_paid_again(self):
        self.seed_catalog()
        self.make_order()
        self.clerk.post("/receipts", {"tx_ref": "tx-a", "order_id": "order-1",
                                      "lines": ["L1"]})
        self.evidence.scripted[("rural-payment", "settlement", "tx-a")] = \
            [("ok", {"state": "credited", "paid_at": 10,
                     "line_amounts": {"L1": 1800}})]
        status, _ = self.clerk.post("/receipts/tx-a/verifications",
                                    {"tx_ref": "tx-a"})
        self.assertEqual(status, 200)
        # L1 已核实到账，另一张凭条再带 L1 必须被拒
        status, data = self.clerk.post(
            "/receipts", {"tx_ref": "tx-d", "order_id": "order-1", "lines": ["L1"]})
        self.assertEqual((status, data["error"]), (409, "lines_already_paid"))
        # 未付款的 L2 仍可单独受理
        status, _ = self.clerk.post(
            "/receipts", {"tx_ref": "tx-e", "order_id": "order-1", "lines": ["L2"]})
        self.assertEqual(status, 201)

    def test_delayed_evidence_keeps_unverified_then_credits(self):
        self.seed_catalog()
        self.make_order()
        self.clerk.post("/receipts", {"tx_ref": "tx-7", "order_id": "order-1",
                                      "lines": ["L1", "L2"]})
        self.evidence.scripted[("rural-payment", "settlement", "tx-7")] = [
            ("unavailable", None),
            ("ok", {"state": "credited", "paid_at": 10,
                    "line_amounts": {"L1": 1800, "L2": 2600}}),
        ]
        status, pending = self.clerk.post("/receipts/tx-7/verifications",
                                          {"tx_ref": "tx-7"})
        self.assertEqual(status, 202)
        status, order = self.clerk.get("/orders/order-1")
        self.assertEqual(order["payment_state"], "unverified")
        status, verified = self.clerk.post("/receipts/tx-7/verifications",
                                           {"tx_ref": "tx-7"})
        self.assertEqual((status, verified["state"]), (200, "credited"))
        status, order = self.buyer.get("/me/orders/order-1")
        self.assertTrue(order["lines"]["L1"]["paid"])
        self.assertTrue(order["retry_allowed"] is False)


class FulfillmentTest(BackendTestBase):
    def test_pickup_works_without_payment_and_consumes_stock(self):
        self.seed_catalog()
        self.make_order()
        # 收款还没核实，柜台照样可以把预留货交给确认过的买家
        status, data = self.hill.post(
            "/orders/order-1/pickups",
            {"line_id": "L1", "units": 1, "holder": "buyer-1"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["lines"]["L1"]["picked"], 1)
        status, overview = self.hill.get("/site/overview")
        honey = next(s for s in overview["stock"] if s["product_id"] == "honey")
        # 出 1 件后：库存 3->2，占用 2->1
        self.assertEqual((honey["on_hand"], honey["reserved"]), (2, 1))

    def test_other_site_cannot_hand_out_reserved_stock(self):
        self.seed_catalog()
        self.make_order()
        status, data = self.town.post(
            "/orders/order-1/pickups",
            {"line_id": "L1", "units": 1, "holder": "buyer-1"})
        self.assertEqual((status, data["error"]), (409, "not_reserved_here"))

    def test_move_only_undelivered_and_keeps_signed_site(self):
        self.seed_catalog()
        self.make_order()
        # hill 先签收 1 件 L1
        self.assertEqual(self.hill.post(
            "/orders/order-1/pickups",
            {"line_id": "L1", "units": 1, "holder": "buyer-1"})[0], 200)
        # 调点晚于对端响应：未交货的 1 件可以改到 town
        status, moved = self.hill.post(
            "/orders/order-1/moves",
            {"line_id": "L1", "units": 1, "to_site": "town-pickup"})
        self.assertEqual(status, 200, moved)
        legs = {(leg["site_id"], leg["units"])
                for leg in moved["lines"]["L1"]["undelivered_legs"]}
        self.assertEqual(legs, {("town-pickup", 1)})
        # 已签收记录保留原 hill 点
        self.assertEqual(moved["lines"]["L1"]["signings"][0]["site_id"], "hill-shop")
        # 想把已经签收的 1 件也调走 -> 被拒
        status, data = self.hill.post(
            "/orders/order-1/moves",
            {"line_id": "L1", "units": 2, "to_site": "town-pickup"})
        self.assertEqual((status, data["error"]), (409, "units_already_delivered"))
        # town 现在可以交这 1 件，hill 无法再交
        status, data = self.hill.post(
            "/orders/order-1/pickups",
            {"line_id": "L1", "units": 1, "holder": "buyer-1"})
        self.assertEqual(status, 409)
        status, data = self.town.post(
            "/orders/order-1/pickups",
            {"line_id": "L1", "units": 1, "holder": "buyer-1"})
        self.assertEqual(status, 200, data)

    def test_move_respects_destination_stock(self):
        self.seed_catalog()
        self.make_order()
        # town 蜂蜜只有 2 件可分，且无占用；调 2 件过去可以
        status, data = self.hill.post(
            "/orders/order-1/moves",
            {"line_id": "L1", "units": 2, "to_site": "town-pickup"})
        self.assertEqual(status, 200, data)
        # 第二个订单只订蜂蜜，预留于 hill
        body = {"order_id": "order-2", "customer": "buyer-1",
                "lines": [{"line_id": "L1", "product_id": "honey",
                           "units": 1, "site_id": "hill-shop"}]}
        status, second = self.farm_a.post("/orders", body)
        self.assertEqual(status, 201, second)
        # town 可分 2 件已被 order-1 占满，再调 1 件过去被拒
        status, data = self.hill.post(
            "/orders/order-2/moves",
            {"line_id": "L1", "units": 1, "to_site": "town-pickup"})
        self.assertEqual((status, data["error"]), (409, "insufficient_stock"))


class ReturnAndRefundTest(BackendTestBase):
    def _paid_and_picked_l1(self, units=1):
        self.seed_catalog()
        self.make_order()
        self.clerk.post("/receipts", {"tx_ref": "tx-7", "order_id": "order-1",
                                      "lines": ["L1", "L2"]})
        self.evidence.scripted[("rural-payment", "settlement", "tx-7")] = \
            [("ok", {"state": "credited", "paid_at": 10,
                     "line_amounts": {"L1": 1800, "L2": 2600}})]
        self.clerk.post("/receipts/tx-7/verifications", {"tx_ref": "tx-7"})
        self.hill.post("/orders/order-1/pickups",
                       {"line_id": "L1", "units": units, "holder": "buyer-1"})
        self.hill.post("/orders/order-1/pickups",
                       {"line_id": "L2", "units": 1, "holder": "buyer-1"})

    def test_pending_return_blocks_stock_and_refund_shows_checking(self):
        self._paid_and_picked_l1()
        status, record = self.hill.post(
            "/orders/order-1/returns",
            {"line_id": "L1", "units": 1, "evidence_ref": "L1"})
        self.assertEqual((status, record["condition"]), (201, "pending"))
        # 尚未核实的退货不能增加可售库存
        overview = self.hill.get("/site/overview")[1]
        honey = next(s for s in overview["stock"] if s["product_id"] == "honey")
        # 初始 3，签收 1 后为 2；pending 退货不回补
        self.assertEqual(honey["on_hand"], 2)
        self.assertEqual(honey["pending_return"], 1)
        # 支付经办可以登记退款，状态为核对中、可查
        status, refund = self.clerk.post(
            "/refunds", {"order_id": "order-1", "line_id": "L1", "units": 1})
        self.assertEqual((status, refund["state"], refund["cents"]),
                         (201, "checking", 900))
        listing = self.clerk.get("/clerk/refunds?state=checking")[1]
        self.assertEqual([r["refund_id"] for r in listing["refunds"]],
                         [refund["refund_id"]])

    def test_resellable_return_restocks_and_approves_refund(self):
        self._paid_and_picked_l1()
        record = self.hill.post(
            "/orders/order-1/returns",
            {"line_id": "L1", "units": 1, "evidence_ref": "L1"})[1]
        refund = self.clerk.post(
            "/refunds", {"order_id": "order-1", "line_id": "L1", "units": 1})[1]
        self.evidence.scripted[("inventory-return", "hill-shop", "L1")] = \
            [("unavailable", None), ("ok", {"returned": 1, "resellable": True})]
        # 资料端暂不可查：保持 pending
        status, delayed = self.clerk.post(
            "/returns/" + record["return_id"] + "/verifications", {})
        self.assertEqual(status, 202)
        status, verified = self.clerk.post(
            "/returns/" + record["return_id"] + "/verifications", {})
        self.assertEqual(status, 200, verified)
        self.assertEqual(verified["condition"], "resellable")
        overview = self.hill.get("/site/overview")[1]
        honey = next(s for s in overview["stock"] if s["product_id"] == "honey")
        self.assertEqual(honey["on_hand"], 3)  # 2 + 1 回补
        # 核对结论自动解锁退款
        status, refreshed = self.clerk.post(
            "/refunds/" + refund["refund_id"] + "/evaluations", {})
        self.assertEqual((status, refreshed["state"]), (200, "approved"))
        self.assertEqual(refreshed["original_tx"], "tx-7")

    def test_rejected_return_denies_refund_but_other_merchant_settles(self):
        self._paid_and_picked_l1()
        record = self.hill.post(
            "/orders/order-1/returns",
            {"line_id": "L1", "units": 1, "evidence_ref": "L1"})[1]
        refund = self.clerk.post(
            "/refunds", {"order_id": "order-1", "line_id": "L1", "units": 1})[1]
        self.evidence.scripted[("inventory-return", "hill-shop", "L1")] = \
            [("ok", {"returned": 1, "resellable": False})]
        status, verified = self.clerk.post(
            "/returns/" + record["return_id"] + "/verifications", {})
        self.assertEqual((status, verified["condition"]), (200, "rejected"))
        # 库存不回补
        overview = self.hill.get("/site/overview")[1]
        honey = next(s for s in overview["stock"] if s["product_id"] == "honey")
        self.assertEqual(honey["on_hand"], 2)
        status, refreshed = self.clerk.post(
            "/refunds/" + refund["refund_id"] + "/evaluations", {})
        self.assertEqual((refreshed["state"], refreshed["reason"]),
                         ("denied", "returned_goods_not_resellable"))
        # farm-b 的 L2 已签收且已付款，照常结算
        status, settle_b = self.clerk.post(
            "/settlements", {"merchant_id": "farm-b"})
        self.assertEqual(status, 200)
        self.assertEqual((settle_b["sales_cents"], settle_b["refund_cents"],
                          settle_b["net_cents"]), (2600, 0, 2600))
        # farm-a 销售 1 件（900），退款被拒不计
        status, settle_a = self.clerk.post(
            "/settlements", {"merchant_id": "farm-a"})
        self.assertEqual((settle_a["sales_cents"], settle_a["refund_cents"],
                          settle_a["net_cents"]), (900, 0, 900))

    def test_refund_without_credited_payment_is_denied(self):
        self.seed_catalog()
        self.make_order()
        self.hill.post("/orders/order-1/pickups",
                       {"line_id": "L1", "units": 1, "holder": "buyer-1"})
        self.hill.post("/orders/order-1/returns",
                       {"line_id": "L1", "units": 1, "evidence_ref": "L1"})
        status, refund = self.clerk.post(
            "/refunds", {"order_id": "order-1", "line_id": "L1", "units": 1})
        self.assertEqual((status, refund["state"], refund["reason"]),
                         (201, "denied", "original_payment_not_credited"))

    def test_refund_cannot_exceed_physically_returned(self):
        self._paid_and_picked_l1()
        status, data = self.clerk.post(
            "/refunds", {"order_id": "order-1", "line_id": "L1", "units": 1})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"], "refund_exceeds_returned")


class VisibilityTest(BackendTestBase):
    def test_customer_sees_only_own_orders_and_receipts(self):
        self.seed_catalog()
        self.make_order()
        self.clerk.post("/receipts", {"tx_ref": "tx-7", "order_id": "order-1",
                                      "lines": ["L1"]})
        # buyer-1 能看自己的
        status, mine = self.buyer.get("/me/orders")
        self.assertEqual(status, 200)
        self.assertEqual([o["order_id"] for o in mine["orders"]], ["order-1"])
        status, receipt = self.buyer.get("/me/receipts/tx-7")
        self.assertEqual(status, 200)
        # 别的顾客看不到
        status, _ = self.buyer2.get("/me/orders/order-1")
        self.assertEqual(status, 403)
        status, _ = self.buyer2.get("/me/receipts/tx-7")
        self.assertEqual(status, 403)
        # 顾客不能办业务
        status, _ = self.buyer.post(
            "/orders/order-1/pickups",
            {"line_id": "L1", "units": 1, "holder": "buyer-1"})
        self.assertEqual(status, 403)

    def test_merchant_overview_tracks_occupancy_sales_and_refund_diff(self):
        self.seed_catalog()
        self.make_order()
        status, overview = self.farm_a.get("/merchant/overview")
        self.assertEqual(status, 200)
        self.assertEqual(overview["products"][0]["product_id"], "honey")
        occ = next(o for o in overview["occupancy"]
                   if o["site_id"] == "hill-shop" and o["product_id"] == "honey")
        self.assertEqual((occ["on_hand"], occ["reserved"]), (3, 2))
        # 无关联商户看不到该订单
        farm_c = self.make_actor("farm-c", "merchant")
        status, _ = farm_c.get("/orders/order-1")
        self.assertEqual(status, 403)
        # 无已付款销售时差额为 0
        self.assertEqual(overview["completed_sales"]["cents"], 0)


class EndToEndWithFeedTest(unittest.TestCase):
    """用真实 partner_feed 资料端跑通 samples 里的整段故事。"""

    def setUp(self):
        self.feed = PartnerFeed(0)
        self.addCleanup(self.feed.server_close)
        feed_thread = Thread(target=self.feed.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        feed_thread.start()
        self.addCleanup(feed_thread.join, 2)
        self.addCleanup(self.feed.shutdown)

        import secrets
        from backend import EvidenceClient
        evidence = EvidenceClient(f"http://127.0.0.1:{self.feed.server_port}")
        self.server = BackendServer(0, evidence, secrets.token_hex(8))
        self.addCleanup(self.server.server_close)
        server_thread = Thread(target=self.server.serve_forever,
                               kwargs={"poll_interval": 0.02}, daemon=True)
        server_thread.start()
        self.addCleanup(server_thread.join, 2)
        self.addCleanup(self.server.shutdown)

        self.admin = Client(self.server, self.server.admin_token)

    def actor(self, actor_id, role):
        status, data = self.admin.post("/admin/actors",
                                       {"actor_id": actor_id, "role": role,
                                        "name": actor_id})
        self.assertEqual(status, 201, data)
        return Client(self.server, data["token"])

    def test_full_intake_story_against_real_feed(self):
        farm_a = self.actor("farm-a", "merchant")
        farm_b = self.actor("farm-b", "merchant")
        hill = self.actor("hill-shop", "site")
        town = self.actor("town-pickup", "site")
        clerk = self.actor("clerk-1", "clerk")
        buyer = self.actor("buyer-1", "customer")

        farm_a.post("/products", {"product_id": "honey", "unit_cents": 900})
        farm_b.post("/products", {"product_id": "bacon", "unit_cents": 2600})
        hill.post("/inventory", {"product_id": "honey", "units": 3})
        hill.post("/inventory", {"product_id": "bacon", "units": 1})
        town.post("/inventory", {"product_id": "honey", "units": 2})

        # 合单含两个商户的货，预留于 hill 点
        order = farm_a.post("/orders", {
            "order_id": "order-7", "customer": "buyer-1",
            "lines": [
                {"line_id": "L1", "product_id": "honey", "units": 2,
                 "site_id": "hill-shop"},
                {"line_id": "L2", "product_id": "bacon", "units": 1,
                 "site_id": "hill-shop"},
            ]})[1]

        # 凭条先到，资料端首次查询 503（delayed）
        clerk.post("/receipts", {"tx_ref": "tx-7", "order_id": "order-7",
                                 "lines": ["L1", "L2"]})
        status, pending = clerk.post("/receipts/tx-7/verifications",
                                     {"tx_ref": "tx-7"})
        self.assertEqual(status, 202)
        # 未核实不允许第二张凭条
        self.assertEqual(clerk.post(
            "/receipts", {"tx_ref": "tx-dup", "order_id": "order-7",
                          "lines": ["L1"]})[0], 409)

        # 履约独立于收款：先改点再签收 1 件 L1
        moved = hill.post("/orders/order-7/moves",
                          {"line_id": "L1", "units": 2,
                           "to_site": "town-pickup"})[1]
        self.assertEqual(moved["lines"]["L1"]["undelivered_legs"],
                         [{"site_id": "town-pickup", "units": 2}])
        picked = town.post("/orders/order-7/pickups",
                           {"line_id": "L1", "units": 1,
                            "holder": "buyer"})[1]
        self.assertEqual(picked["lines"]["L1"]["signings"][0]["site_id"],
                         "town-pickup")
        # L2 培根未调点，在原 hill 点签收
        hill.post("/orders/order-7/pickups",
                  {"line_id": "L2", "units": 1, "holder": "buyer"})

        # 资料端恢复：凭条核实到账，按订单行金额入账
        verified = clerk.post("/receipts/tx-7/verifications",
                              {"tx_ref": "tx-7"})[1]
        self.assertEqual(verified["state"], "credited")

        # 已签收 1 件改点必须被拒，未交货 1 件仍可改回 hill
        self.assertEqual(town.post(
            "/orders/order-7/moves",
            {"line_id": "L1", "units": 2, "to_site": "hill-shop"})[0], 409)
        town.post("/orders/order-7/moves",
                  {"line_id": "L1", "units": 1, "to_site": "hill-shop"})

        # 退货 1 件 L1 到 town（从 town 签收的那一件）
        record = town.post("/orders/order-7/returns",
                           {"line_id": "L1", "units": 1,
                            "evidence_ref": "L1"})[1]
        refund = clerk.post("/refunds",
                            {"order_id": "order-7", "line_id": "L1",
                             "units": 1})[1]
        # 资料端证据为 resellable=false：退款被拒，库存不回补
        verified_return = clerk.post(
            "/returns/" + record["return_id"] + "/verifications", {})[1]
        self.assertEqual(verified_return["condition"], "rejected")
        refreshed = clerk.post(
            "/refunds/" + refund["refund_id"] + "/evaluations", {})[1]
        self.assertEqual(refreshed["state"], "denied")

        # 顾客视图：付款已核实、能看到签收与退货各段履约
        view = buyer.get("/me/orders/order-7")[1]
        self.assertEqual(view["payment_state"], "credited")
        self.assertFalse(view["retry_allowed"])
        self.assertEqual(view["lines"]["L1"]["picked"], 1)
        self.assertEqual(view["lines"]["L1"]["returned"], 1)

        # 两商户独立结算；farm-b 的 bacon 不受退货影响
        settle_b = clerk.post("/settlements",
                              {"merchant_id": "farm-b"})[1]
        self.assertEqual(settle_b["net_cents"], 2600)
        settle_a = clerk.post("/settlements",
                              {"merchant_id": "farm-a"})[1]
        self.assertEqual(settle_a["sales_cents"], 900)
        self.assertEqual(settle_a["refund_cents"], 0)
        self.assertEqual(settle_a["net_cents"], 900)

        # 各点继续受理下一批团购：库存与占用没有互相串。
        # town 原 2 件蜂蜜，签收 1 件后实物出库剩 1 件；order-7 剩余的
        # 未交货腿已移回 hill，town 无占用；rejected 退货不回补。
        town_view = town.get("/site/overview")[1]
        honey_stock = next(s for s in town_view["stock"]
                           if s["product_id"] == "honey")
        self.assertEqual((honey_stock["on_hand"], honey_stock["reserved"]), (1, 0))
        # 2 件的新单超过 town 可分库存，被拒
        too_big = farm_a.post("/orders", {
            "order_id": "order-8", "customer": "buyer-1",
            "lines": [{"line_id": "L1", "product_id": "honey", "units": 2,
                       "site_id": "town-pickup"}]})
        self.assertEqual(too_big[0], 409)
        next_order = farm_a.post("/orders", {
            "order_id": "order-9", "customer": "buyer-1",
            "lines": [{"line_id": "L1", "product_id": "honey", "units": 1,
                       "site_id": "town-pickup"}]})
        self.assertEqual(next_order[0], 201, next_order[1])


if __name__ == "__main__":
    unittest.main()
