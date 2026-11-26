"""乡村团购后端：离线收款、分点履约、退货与对账。

角色：
- merchant 商户（村口门店/集市摊点）：建商品、组复合订单、复查占用与销售退款差额
- site 取货点：管库存、移库、代领签收、收回退货并核对
- clerk 对账/支付经办：受理收款凭条、向资料端核实到账、判断退款、按商户结算
- customer 顾客：仅用自己的凭证查付款状态与各段履约

关键约束：
- 同一张收款凭条（tx_ref）重复送达只生效一次，不产生第二份发货权益
- 付款状态 unverified / credited / failed 三态；未核实前不允许诱导二次付款，
  只有确认 failed 的款才能提示再付
- 移库、签收独立于收款凭条；移库只作用于未交货数量，已签收部分保留原取货点
- 退货以实物核对为准：未核实不增加可售库存；退款由支付经办按原付款、订单行、
  商户判断，核对中可查，其他商户的已签收货照常结算
"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPConnection
import json
import secrets
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit


class ApiError(Exception):
    def __init__(self, status, code, message=None):
        super().__init__(message or code)
        self.status = status
        self.code = code


# --------------------------------------------------------------------------- 资料端证据


class EvidenceClient:
    """查询本地资料端 partner_feed 的回执证据。

    lookup 返回 (outcome, evidence)：
    - ("ok", evidence)          对端已给出证据
    - ("unavailable", None)     对端暂不可查（HTTP 503），业务状态保持不变
    - ("missing", None)         对端无此编号（HTTP 404）
    """

    def __init__(self, base_url, timeout=2.0):
        parts = urlsplit(base_url)
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or 80
        self.timeout = timeout

    def lookup(self, action, desk, ref):
        query = urlencode({"action": action, "desk": desk, "ref": ref})
        connection = HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            connection.request("GET", "/receipt?" + query)
            response = connection.getresponse()
            body = json.loads(response.read().decode("utf-8"))
            if response.status == 200:
                return "ok", body["evidence"]
            if response.status == 503:
                return "unavailable", None
            if response.status == 404:
                return "missing", None
            return "unavailable", None
        except (OSError, ValueError, KeyError):
            return "unavailable", None
        finally:
            connection.close()


class StubEvidenceClient:
    """测试用证据端：按 (action, desk, ref) 取预置应答，支持先 503 后成功。"""

    def __init__(self, scripted=None):
        self.scripted = scripted or {}

    def lookup(self, action, desk, ref):
        queued = self.scripted.get((action, desk, ref))
        if not queued:
            return "missing", None
        outcome, evidence = queued.pop(0)
        if not queued:
            self.scripted.pop((action, desk, ref), None)
        return outcome, evidence


# --------------------------------------------------------------------------- 领域存储


class Store:
    """全部业务状态。单个 RLock 串行化写入，保证检查与变更原子。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.actors = {}          # actor_id -> {id, role, name}
        self.tokens = {}          # token -> actor_id
        self.products = {}        # product_id -> {product_id, seller, unit_cents}
        self.inventory = {}       # (site_id, product_id) -> 可售库存整数
        self.orders = {}          # order_id -> order dict
        self.receipts = {}        # tx_ref -> receipt dict
        self.refunds = {}         # refund_id -> refund dict
        self.settlements = {}     # merchant_id -> [settlement dict]
        self._counter = 0

    def _new_id(self, prefix):
        self._counter += 1
        return f"{prefix}-{self._counter}"

    # -- 身份与权限 ---------------------------------------------------------

    def create_actor(self, actor_id, role, name):
        if role not in ("merchant", "site", "clerk", "customer"):
            raise ApiError(400, "invalid_role")
        with self.lock:
            if actor_id in self.actors:
                raise ApiError(409, "actor_exists")
            token = secrets.token_hex(16)
            self.actors[actor_id] = {"id": actor_id, "role": role, "name": name}
            self.tokens[token] = actor_id
            return {"token": token, "actor_id": actor_id, "role": role, "name": name}

    def authenticate(self, token):
        if not token:
            raise ApiError(401, "unauthorized")
        actor_id = self.tokens.get(token)
        if actor_id is None:
            raise ApiError(401, "unauthorized")
        return self.actors[actor_id]

    def require_role(self, actor, *roles):
        if actor["role"] not in roles:
            raise ApiError(403, "forbidden")

    def _get_order(self, order_id):
        order = self.orders.get(order_id)
        if order is None:
            raise ApiError(404, "order_not_found")
        return order

    def _get_line(self, order, line_id):
        line = order["lines"].get(line_id)
        if line is None:
            raise ApiError(404, "line_not_found")
        return line

    def _get_receipt(self, tx_ref):
        receipt = self.receipts.get(tx_ref)
        if receipt is None:
            raise ApiError(404, "receipt_not_found")
        return receipt

    # -- 商品与库存 ---------------------------------------------------------

    def create_product(self, actor, product_id, unit_cents):
        self.require_role(actor, "merchant")
        if not isinstance(unit_cents, int) or unit_cents <= 0:
            raise ApiError(400, "invalid_unit_cents")
        with self.lock:
            if product_id in self.products:
                raise ApiError(409, "product_exists")
            product = {"product_id": product_id, "seller": actor["id"],
                       "unit_cents": unit_cents}
            self.products[product_id] = product
            return dict(product)

    def set_inventory(self, actor, product_id, units=None, delta=None):
        self.require_role(actor, "site")
        if product_id not in self.products:
            raise ApiError(404, "product_not_found")
        if units is None and delta is None:
            raise ApiError(400, "missing_units")
        key = (actor["id"], product_id)
        with self.lock:
            current = self.inventory.get(key, 0)
            if units is not None:
                if not isinstance(units, int) or units < 0:
                    raise ApiError(400, "invalid_units")
                new_value = units
            else:
                if not isinstance(delta, int):
                    raise ApiError(400, "invalid_delta")
                new_value = current + delta
            reserved = self.reserved_qty(actor["id"], product_id)
            if new_value < reserved:
                raise ApiError(409, "stock_below_reserved",
                               f"可售库存不能低于已占用数量 {reserved}")
            self.inventory[key] = new_value
            return {"site_id": actor["id"], "product_id": product_id,
                    "on_hand": new_value, "reserved": reserved}

    def reserved_qty(self, site_id, product_id):
        """某点某商品当前被未交货订单腿占用的数量。"""
        total = 0
        for order in self.orders.values():
            for line in order["lines"].values():
                if line["product_id"] != product_id:
                    continue
                for leg in line["legs"]:
                    if leg["site_id"] == site_id:
                        total += leg["units"]
        return total

    def pending_return_qty(self, site_id, product_id):
        total = 0
        for order in self.orders.values():
            for line in order["lines"].values():
                if line["product_id"] != product_id:
                    continue
                for ret in line["returns"]:
                    if ret["site_id"] == site_id and ret["condition"] == "pending":
                        total += ret["units"]
        return total

    # -- 订单与占用 ---------------------------------------------------------

    def create_order(self, actor, order_id, customer_id, lines):
        self.require_role(actor, "merchant")
        with self.lock:
            if order_id in self.orders:
                raise ApiError(409, "order_exists")
            customer = self.actors.get(customer_id)
            if customer is None or customer["role"] != "customer":
                raise ApiError(400, "customer_not_found")
            if not isinstance(lines, list) or not lines:
                raise ApiError(400, "invalid_lines")
            built = {}
            for row in lines:
                line_id = row.get("line_id")
                product_id = row.get("product_id")
                units = row.get("units")
                site_id = row.get("site_id")
                if not line_id or line_id in built:
                    raise ApiError(400, "invalid_line_id")
                product = self.products.get(product_id)
                if product is None:
                    raise ApiError(404, "product_not_found")
                site = self.actors.get(site_id)
                if site is None or site["role"] != "site":
                    raise ApiError(400, "site_not_found")
                if not isinstance(units, int) or units <= 0:
                    raise ApiError(400, "invalid_units")
                key = (site_id, product_id)
                on_hand = self.inventory.get(key, 0)
                if on_hand - self.reserved_qty(site_id, product_id) < units:
                    raise ApiError(409, "insufficient_stock",
                                   f"{site_id} 的 {product_id} 可分库存不足")
                built[line_id] = {
                    "line_id": line_id,
                    "product_id": product_id,
                    "seller": product["seller"],
                    "units": units,
                    "unit_cents": product["unit_cents"],
                    "cents": units * product["unit_cents"],
                    "picked": 0,
                    "returned": 0,
                    "legs": [{"site_id": site_id, "units": units}],
                    "signings": [],
                    "returns": [],
                    "moves": [],
                }
            order = {
                "order_id": order_id,
                "customer": customer_id,
                "created_at": time.time(),
                "lines": built,
            }
            self.orders[order_id] = order
            return self.order_view(order)

    def move_line(self, actor, order_id, line_id, units, to_site):
        with self.lock:
            order = self._get_order(order_id)
            line = self._get_line(order, line_id)
            target = self.actors.get(to_site)
            if target is None or target["role"] != "site":
                raise ApiError(400, "site_not_found")
            if actor["role"] == "site":
                involved = set(leg["site_id"] for leg in line["legs"])
                involved.update(item["site_id"] for item in line["signings"])
                involved.update(item["site_id"] for item in line["returns"])
                if actor["id"] not in involved:
                    raise ApiError(403, "forbidden")
                source_site = actor["id"]
            elif actor["role"] in ("merchant", "clerk"):
                source_site = None
            else:
                raise ApiError(403, "forbidden")
            if not isinstance(units, int) or units <= 0:
                raise ApiError(400, "invalid_units")
            undelivered = sum(leg["units"] for leg in line["legs"])
            if units > undelivered:
                # 已签收的数量必须保留原签领取货点，不能随调点搬走
                raise ApiError(409, "units_already_delivered",
                               f"未交货仅 {undelivered} 件，已签收部分不得改点")
            remaining = units
            for leg in line["legs"]:
                if source_site is not None and leg["site_id"] != source_site:
                    continue
                take = min(leg["units"], remaining)
                if take:
                    leg["units"] -= take
                    self._reserve_at(line, to_site, take)
                    line["moves"].append({"units": take, "from_site": leg["site_id"],
                                          "to_site": to_site, "at": time.time()})
                    remaining -= take
                if remaining == 0:
                    break
            if remaining:
                raise ApiError(409, "insufficient_stock", "来源点没有足够的未交货数量")
            line["legs"] = [leg for leg in line["legs"] if leg["units"] > 0]
            return self.order_view(order)

    def _reserve_at(self, line, site_id, units):
        """把未交货数量挂到目标点，并先校验目标点可分库存。"""
        product_id = line["product_id"]
        on_hand = self.inventory.get((site_id, product_id), 0)
        if on_hand - self.reserved_qty(site_id, product_id) < units:
            raise ApiError(409, "insufficient_stock",
                           f"{site_id} 的 {product_id} 可分库存不足")
        for leg in line["legs"]:
            if leg["site_id"] == site_id:
                leg["units"] += units
                return
        line["legs"].append({"site_id": site_id, "units": units})

    def pickup(self, actor, order_id, line_id, units, holder):
        self.require_role(actor, "site")
        with self.lock:
            order = self._get_order(order_id)
            line = self._get_line(order, line_id)
            if not isinstance(units, int) or units <= 0 or not holder:
                raise ApiError(400, "invalid_pickup")
            leg = next((leg for leg in line["legs"] if leg["site_id"] == actor["id"]), None)
            if leg is None or leg["units"] < units:
                raise ApiError(409, "not_reserved_here",
                               "本取货点没有这么多已预留未交货的货")
            leg["units"] -= units
            line["legs"] = [item for item in line["legs"] if item["units"] > 0]
            line["picked"] += units
            line["signings"].append({"units": units, "site_id": actor["id"],
                                     "holder": holder, "at": time.time()})
            # 实物出库：可售库存与占用同时下降，其他点本来就看不到这点的货
            key = (actor["id"], line["product_id"])
            self.inventory[key] = self.inventory.get(key, 0) - units
            return self.order_view(order)

    def accept_return(self, actor, order_id, line_id, units, evidence_ref=None):
        self.require_role(actor, "site")
        with self.lock:
            order = self._get_order(order_id)
            line = self._get_line(order, line_id)
            if not isinstance(units, int) or units <= 0:
                raise ApiError(400, "invalid_units")
            if line["picked"] - line["returned"] < units:
                raise ApiError(409, "return_exceeds_pickup")
            return_id = self._new_id("ret")
            record = {
                "return_id": return_id,
                "units": units,
                "site_id": actor["id"],
                "condition": "pending",
                "evidence_ref": evidence_ref or return_id,
                "created_at": time.time(),
                "verified_at": None,
            }
            line["returns"].append(record)
            line["returned"] += units
            # pending 阶段不动可售库存，等实物核对结论
            return dict(record)

    def apply_return_evidence(self, return_id, resellable):
        with self.lock:
            for order in self.orders.values():
                for line in order["lines"].values():
                    for record in line["returns"]:
                        if record["return_id"] != return_id:
                            continue
                        if record["condition"] != "pending":
                            raise ApiError(409, "return_already_verified")
                        record["condition"] = "resellable" if resellable else "rejected"
                        record["verified_at"] = time.time()
                        if resellable:
                            key = (record["site_id"], line["product_id"])
                            self.inventory[key] = self.inventory.get(key, 0) + record["units"]
                        # 退货核对结论可能解锁正在核对的退款
                        for refund in self.refunds.values():
                            if refund["order_id"] == order["order_id"] and \
                                    refund["line_id"] == line["line_id"] and \
                                    refund["state"] == "checking":
                                self._evaluate_refund(refund)
                        return dict(record)
            raise ApiError(404, "return_not_found")

    # -- 收款凭条 -----------------------------------------------------------

    def register_receipt(self, actor, tx_ref, order_id, line_ids):
        self.require_role(actor, "clerk")
        with self.lock:
            existing = self.receipts.get(tx_ref)
            if existing is not None:
                # 断网重传同一张凭条：幂等返回原记录，不产生第二份发货权益
                if existing["order_id"] != order_id or \
                        set(existing["lines"]) != set(line_ids):
                    raise ApiError(409, "receipt_ref_conflict")
                replay = dict(existing)
                replay["replay"] = True
                return replay
            order = self._get_order(order_id)
            if not isinstance(line_ids, list) or not line_ids:
                raise ApiError(400, "invalid_lines")
            for line_id in line_ids:
                self._get_line(order, line_id)
            for receipt in self.receipts.values():
                if receipt["order_id"] != order_id:
                    continue
                if receipt["state"] == "unverified":
                    raise ApiError(409, "payment_pending_verification",
                                   "原凭条尚未核实到账，不能受理第二笔款")
            credited_lines = self.credited_lines(order_id)
            duplicated = sorted(set(line_ids) & credited_lines)
            if duplicated:
                raise ApiError(409, "lines_already_paid",
                               f"订单行已核实到账：{duplicated}")
            receipt = {
                "tx_ref": tx_ref,
                "order_id": order_id,
                "lines": list(line_ids),
                "state": "unverified",
                "evidence": None,
                "paid_at": None,
                "registered_at": time.time(),
            }
            self.receipts[tx_ref] = receipt
            return dict(receipt)

    def credited_lines(self, order_id):
        result = set()
        for receipt in self.receipts.values():
            if receipt["order_id"] == order_id and receipt["state"] == "credited":
                result.update(receipt["lines"])
        return result

    def apply_payment_evidence(self, tx_ref, evidence):
        with self.lock:
            receipt = self._get_receipt(tx_ref)
            state = evidence.get("state")
            if state not in ("credited", "failed"):
                raise ApiError(400, "invalid_evidence_state")
            receipt["state"] = state
            receipt["evidence"] = evidence
            if state == "credited":
                receipt["paid_at"] = evidence.get("paid_at", time.time())
            return dict(receipt)

    # -- 退款与结算 ---------------------------------------------------------

    def create_refund(self, actor, order_id, line_id, units):
        self.require_role(actor, "clerk")
        with self.lock:
            order = self._get_order(order_id)
            line = self._get_line(order, line_id)
            if not isinstance(units, int) or units <= 0:
                raise ApiError(400, "invalid_units")
            already = sum(r["units"] for r in self.refunds.values()
                          if r["order_id"] == order_id and r["line_id"] == line_id)
            if already + units > line["returned"]:
                raise ApiError(409, "refund_exceeds_returned",
                               "退款数量不能超过已实物收回的数量")
            refund = {
                "refund_id": self._new_id("refund"),
                "order_id": order_id,
                "line_id": line_id,
                "merchant": line["seller"],
                "units": units,
                "unit_cents": line["unit_cents"],
                "cents": units * line["unit_cents"],
                "state": "checking",
                "reason": None,
                "original_tx": None,
                "created_at": time.time(),
            }
            self.refunds[refund["refund_id"]] = refund
            self._evaluate_refund(refund)
            return dict(refund)

    def _evaluate_refund(self, refund):
        """按已结算商户、原付款及对应订单行判断退款；退货未核实则保持核对中。"""
        order = self.orders[refund["order_id"]]
        line = order["lines"][refund["line_id"]]
        credited_tx = [r["tx_ref"] for r in self.receipts.values()
                       if r["order_id"] == refund["order_id"]
                       and r["state"] == "credited"
                       and refund["line_id"] in r["lines"]]
        if not credited_tx:
            refund["state"] = "denied"
            refund["reason"] = "original_payment_not_credited"
            return
        refund["original_tx"] = credited_tx[0]
        # 同一订单行上先建的退款先占用退货记录，按时间序逐条核对
        remaining = refund["units"]
        for record in line["returns"]:
            if remaining == 0:
                break
            if record["condition"] == "pending":
                refund["state"] = "checking"
                refund["reason"] = "return_under_verification"
                return
            if record["condition"] == "rejected":
                refund["state"] = "denied"
                refund["reason"] = "returned_goods_not_resellable"
                return
            remaining -= min(remaining, record["units"])
        if remaining:
            # 前置退款已占用退货记录：等新的退货实物核对，保持核对中
            refund["state"] = "checking"
            refund["reason"] = "awaiting_return_verification"
            return
        refund["state"] = "approved"
        refund["reason"] = None

    def evaluate_refund(self, actor, refund_id):
        self.require_role(actor, "clerk")
        with self.lock:
            refund = self.refunds.get(refund_id)
            if refund is None:
                raise ApiError(404, "refund_not_found")
            if refund["state"] in ("approved", "settled", "denied"):
                return dict(refund)
            self._evaluate_refund(refund)
            return dict(refund)

    def run_settlement(self, actor, merchant_id):
        self.require_role(actor, "clerk")
        with self.lock:
            if self.actors.get(merchant_id, {}).get("role") != "merchant":
                raise ApiError(404, "merchant_not_found")
            sales_cents = 0
            sales_detail = []
            for order in self.orders.values():
                for line in order["lines"].values():
                    if line["seller"] != merchant_id or line["picked"] == 0:
                        continue
                    if line["line_id"] not in self.credited_lines(order["order_id"]):
                        continue
                    cents = line["picked"] * line["unit_cents"]
                    sales_cents += cents
                    sales_detail.append({"order_id": order["order_id"],
                                         "line_id": line["line_id"],
                                         "picked": line["picked"], "cents": cents})
            refund_cents = 0
            settled_ids = []
            for refund in self.refunds.values():
                if refund["merchant"] != merchant_id:
                    continue
                if refund["state"] == "approved":
                    refund["state"] = "settled"
                if refund["state"] == "settled":
                    refund_cents += refund["cents"]
                    settled_ids.append(refund["refund_id"])
            snapshot = {
                "merchant": merchant_id,
                "sales_cents": sales_cents,
                "refund_cents": refund_cents,
                "net_cents": sales_cents - refund_cents,
                "sales_detail": sales_detail,
                "settled_refund_ids": settled_ids,
                "at": time.time(),
            }
            self.settlements.setdefault(merchant_id, []).append(snapshot)
            return dict(snapshot)

    # -- 查询视图与权限范围 -------------------------------------------------

    def order_view(self, order):
        lines = {}
        for line_id, line in order["lines"].items():
            lines[line_id] = {
                "line_id": line_id,
                "product_id": line["product_id"],
                "seller": line["seller"],
                "units": line["units"],
                "unit_cents": line["unit_cents"],
                "cents": line["cents"],
                "picked": line["picked"],
                "returned": line["returned"],
                "undelivered_legs": [dict(leg) for leg in line["legs"]],
                "signings": [dict(item) for item in line["signings"]],
                "returns": [dict(item) for item in line["returns"]],
                "moves": [dict(item) for item in line["moves"]],
                "paid": line_id in self.credited_lines(order["order_id"]),
            }
        receipts = [dict(r) for r in self.receipts.values()
                    if r["order_id"] == order["order_id"]]
        has_unverified = any(r["state"] == "unverified" for r in receipts)
        has_failed = any(r["state"] == "failed" for r in receipts)
        unpaid_lines = [lid for lid in order["lines"]
                        if lid not in self.credited_lines(order["order_id"])]
        return {
            "order_id": order["order_id"],
            "customer": order["customer"],
            "created_at": order["created_at"],
            "lines": lines,
            "receipts": receipts,
            "payment_state": self._payment_state(receipts),
            "retry_allowed": bool(has_failed and not has_unverified and unpaid_lines),
            "refunds": [dict(r) for r in self.refunds.values()
                        if r["order_id"] == order["order_id"]],
        }

    @staticmethod
    def _payment_state(receipts):
        if any(r["state"] == "unverified" for r in receipts):
            return "unverified"
        if any(r["state"] == "credited" for r in receipts):
            return "credited"
        if any(r["state"] == "failed" for r in receipts):
            return "failed"
        return "none"

    def _assert_order_visible(self, actor, order):
        if actor["role"] == "clerk":
            return
        if actor["role"] == "customer" and order["customer"] == actor["id"]:
            return
        if actor["role"] == "merchant" and \
                any(line["seller"] == actor["id"] for line in order["lines"].values()):
            return
        if actor["role"] == "site":
            involved = set()
            for line in order["lines"].values():
                involved.update(leg["site_id"] for leg in line["legs"])
                involved.update(item["site_id"] for item in line["signings"])
                involved.update(item["site_id"] for item in line["returns"])
            if actor["id"] in involved:
                return
        raise ApiError(403, "forbidden")

    def get_order(self, actor, order_id):
        with self.lock:
            order = self._get_order(order_id)
            self._assert_order_visible(actor, order)
            return self.order_view(order)

    def customer_orders(self, actor):
        self.require_role(actor, "customer")
        with self.lock:
            return [self.order_view(order) for order in self.orders.values()
                    if order["customer"] == actor["id"]]

    def customer_receipt(self, actor, tx_ref):
        self.require_role(actor, "customer")
        with self.lock:
            receipt = self._get_receipt(tx_ref)
            order = self._get_order(receipt["order_id"])
            if order["customer"] != actor["id"]:
                raise ApiError(403, "forbidden")
            return dict(receipt)

    def merchant_overview(self, actor):
        self.require_role(actor, "merchant")
        with self.lock:
            own_products = [dict(p) for p in self.products.values()
                            if p["seller"] == actor["id"]]
            occupancy = []
            for product in own_products:
                for site in self.actors.values():
                    if site["role"] != "site":
                        continue
                    reserved = self.reserved_qty(site["id"], product["product_id"])
                    pending = self.pending_return_qty(site["id"], product["product_id"])
                    on_hand = self.inventory.get((site["id"], product["product_id"]), 0)
                    if reserved or pending or on_hand:
                        occupancy.append({"site_id": site["id"],
                                          "product_id": product["product_id"],
                                          "on_hand": on_hand, "reserved": reserved,
                                          "pending_return": pending})
            sales_units = sales_cents = 0
            refund_approved = refund_settled = refund_checking = 0
            for order in self.orders.values():
                for line in order["lines"].values():
                    if line["seller"] != actor["id"]:
                        continue
                    if line["line_id"] in self.credited_lines(order["order_id"]):
                        sales_units += line["picked"]
                        sales_cents += line["picked"] * line["unit_cents"]
            for refund in self.refunds.values():
                if refund["merchant"] != actor["id"]:
                    continue
                if refund["state"] in ("approved", "settled"):
                    refund_approved += refund["cents"]
                if refund["state"] == "settled":
                    refund_settled += refund["cents"]
                if refund["state"] == "checking":
                    refund_checking += refund["cents"]
            return {
                "merchant": actor["id"],
                "products": own_products,
                "occupancy": occupancy,
                "completed_sales": {"units": sales_units, "cents": sales_cents},
                "refunds": {"checking_cents": refund_checking,
                            "approved_cents": refund_approved,
                            "settled_cents": refund_settled},
                "net_position_cents": sales_cents - refund_approved,
                "settlements": list(self.settlements.get(actor["id"], [])),
            }

    def site_overview(self, actor):
        self.require_role(actor, "site")
        with self.lock:
            stock = []
            for (site_id, product_id), on_hand in sorted(self.inventory.items()):
                if site_id != actor["id"]:
                    continue
                stock.append({"product_id": product_id, "on_hand": on_hand,
                              "reserved": self.reserved_qty(site_id, product_id),
                              "pending_return": self.pending_return_qty(site_id, product_id)})
            reservations = []
            for order in self.orders.values():
                for line in order["lines"].values():
                    for leg in line["legs"]:
                        if leg["site_id"] == actor["id"]:
                            reservations.append({"order_id": order["order_id"],
                                                  "line_id": line["line_id"],
                                                  "product_id": line["product_id"],
                                                  "units": leg["units"]})
            pending_returns = []
            for order in self.orders.values():
                for line in order["lines"].values():
                    for record in line["returns"]:
                        if record["site_id"] == actor["id"]:
                            pending_returns.append(
                                {"order_id": order["order_id"], "line_id": line["line_id"],
                                 **record})
            return {"site_id": actor["id"], "stock": stock,
                    "reservations": reservations, "returns": pending_returns}

    def clerk_refunds(self, actor, state=None):
        self.require_role(actor, "clerk")
        with self.lock:
            items = [dict(r) for r in self.refunds.values()]
            if state:
                items = [r for r in items if r["state"] == state]
            return {"refunds": items}

    def find_return(self, return_id):
        with self.lock:
            for order in self.orders.values():
                for line in order["lines"].values():
                    for record in line["returns"]:
                        if record["return_id"] == return_id:
                            return record, line, order
            raise ApiError(404, "return_not_found")


# --------------------------------------------------------------------------- HTTP 层


class BackendServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, evidence, admin_token):
        self.store = Store()
        self.evidence = evidence
        self.admin_token = admin_token
        super().__init__(("127.0.0.1", port), BackendHandler)


class BackendHandler(BaseHTTPRequestHandler):
    def _send(self, status, data):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "invalid_json")
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_body")
        return data

    def _actor(self, admin=False):
        header = self.headers.get("Authorization", "")
        token = header[7:] if header.startswith("Bearer ") else ""
        if admin:
            if not secrets.compare_digest(token, self.server.admin_token):
                raise ApiError(401, "unauthorized")
            return {"id": "admin", "role": "admin", "name": "admin"}
        return self.server.store.authenticate(token)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        try:
            url = urlsplit(self.path)
            parts = [p for p in url.path.split("/") if p]
            query = parse_qs(url.query)
            body = self._body() if method == "POST" else {}
            self._route(method, parts, query, body)
        except ApiError as exc:
            self._send(exc.status, {"error": exc.code, "message": str(exc)})
        except Exception:
            self._send(500, {"error": "internal_error"})

    def _route(self, method, parts, query, body):
        store = self.server.store
        if method == "GET" and parts == ["health"]:
            self._send(200, {"status": "ok"})
            return

        if method == "POST" and parts == ["admin", "actors"]:
            self._actor(admin=True)
            self._send(201, store.create_actor(
                body.get("actor_id"), body.get("role"), body.get("name")))
            return

        actor = self._actor()

        if method == "POST" and parts == ["products"]:
            self._send(201, store.create_product(
                actor, body["product_id"], body.get("unit_cents")))
        elif method == "POST" and parts == ["inventory"]:
            self._send(200, store.set_inventory(
                actor, body["product_id"], body.get("units"), body.get("delta")))
        elif method == "POST" and parts == ["orders"]:
            self._send(201, store.create_order(
                actor, body["order_id"], body["customer"], body.get("lines", [])))
        elif method == "POST" and len(parts) == 3 and parts[2] == "moves":
            self._send(200, store.move_line(
                actor, parts[1], body["line_id"], body.get("units"), body["to_site"]))
        elif method == "POST" and len(parts) == 3 and parts[2] == "pickups":
            self._send(200, store.pickup(
                actor, parts[1], body["line_id"], body.get("units"), body.get("holder")))
        elif method == "POST" and len(parts) == 3 and parts[2] == "returns":
            record = store.accept_return(
                actor, parts[1], body["line_id"], body.get("units"),
                body.get("evidence_ref"))
            self._send(201, record)
        elif method == "POST" and len(parts) == 3 and parts[0] == "returns":
            self._verify_return(parts[1])
        elif method == "POST" and parts == ["receipts"]:
            self._send(201, store.register_receipt(
                actor, body["tx_ref"], body["order_id"], body.get("lines", [])))
        else:
            self._route_more(method, parts, query, body, actor)

    def _route_more(self, method, parts, query, body, actor):
        store = self.server.store
        if method == "POST" and len(parts) == 3 and parts[0] == "receipts" \
                and parts[2] == "verifications":
            self._verify_payment(parts[1])
        elif method == "POST" and parts == ["refunds"]:
            self._send(201, store.create_refund(
                actor, body["order_id"], body["line_id"], body.get("units")))
        elif method == "POST" and len(parts) == 3 and parts[0] == "refunds" \
                and parts[2] == "evaluations":
            self._send(200, store.evaluate_refund(actor, parts[1]))
        elif method == "POST" and parts == ["settlements"]:
            self._send(200, store.run_settlement(actor, body["merchant_id"]))
        elif method == "GET" and parts == ["merchant", "overview"]:
            self._send(200, store.merchant_overview(actor))
        elif method == "GET" and parts == ["site", "overview"]:
            self._send(200, store.site_overview(actor))
        elif method == "GET" and parts == ["clerk", "refunds"]:
            self._send(200, store.clerk_refunds(actor, query.get("state", [None])[0]))
        elif method == "GET" and parts[:2] == ["me", "orders"] and len(parts) == 2:
            self._send(200, {"orders": store.customer_orders(actor)})
        elif method == "GET" and parts[:2] == ["me", "orders"] and len(parts) == 3:
            self._send(200, store.get_order(actor, parts[2]))
        elif method == "GET" and len(parts) == 3 and parts[:2] == ["me", "receipts"]:
            self._send(200, store.customer_receipt(actor, parts[2]))
        elif method == "GET" and len(parts) == 2 and parts[0] == "orders":
            self._send(200, store.get_order(actor, parts[1]))
        else:
            self._send(404, {"error": "not_found"})

    # -- 证据核实：网络调用在锁外做，结论再入锁落账 --------------------------

    def _verify_payment(self, tx_ref):
        actor = self._actor()
        store = self.server.store
        store.require_role(actor, "clerk")
        receipt = store._get_receipt(tx_ref)
        outcome, evidence = self.server.evidence.lookup(
            "rural-payment", "settlement", tx_ref)
        if outcome == "unavailable":
            self._send(202, {"tx_ref": tx_ref, "state": receipt["state"],
                             "error": "evidence_temporarily_unavailable"})
            return
        if outcome == "missing":
            self._send(202, {"tx_ref": tx_ref, "state": receipt["state"],
                             "error": "evidence_not_found"})
            return
        self._send(200, store.apply_payment_evidence(tx_ref, evidence))

    def _verify_return(self, return_id):
        actor = self._actor()
        store = self.server.store
        record, line, _order = store.find_return(return_id)
        store.require_role(actor, "site", "clerk")
        if actor["role"] == "site" and record["site_id"] != actor["id"]:
            raise ApiError(403, "forbidden")
        outcome, evidence = self.server.evidence.lookup(
            "inventory-return", record["site_id"], record["evidence_ref"])
        if outcome == "unavailable":
            self._send(202, {"return_id": return_id, "state": "pending",
                             "error": "evidence_temporarily_unavailable"})
            return
        if outcome == "missing":
            self._send(202, {"return_id": return_id, "state": "pending",
                             "error": "evidence_not_found"})
            return
        self._send(200, store.apply_return_evidence(
            return_id, bool(evidence.get("resellable"))))

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=8770, type=int)
    parser.add_argument("--evidence-url", default="http://127.0.0.1:8765")
    parser.add_argument("--admin-token", default="local-admin-token")
    args = parser.parse_args()
    evidence = EvidenceClient(args.evidence_url)
    with BackendServer(args.port, evidence, args.admin_token) as service:
        print(f"团购后端 http://127.0.0.1:{service.server_port}", flush=True)
        service.serve_forever()


if __name__ == "__main__":
    main()
