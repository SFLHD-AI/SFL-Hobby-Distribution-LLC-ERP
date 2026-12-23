"""Preorders: sold against stock still on an open supplier order.

Every test here guards a number the owner cares about: on-hand quantity,
weighted average cost, COGS, and the profit on both bases. A preorder must
never move stock before it ships, never change an average cost, and never
show revenue or profit before the goods leave."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from accounting.ledger import ACCRUAL, CASH, Journal
from accounting.models import Account
from inventory.models import Product, Receipt, ReceiptLine, StockMovement, Supplier
from invoicing.models import Invoice
from orders.models import POLine, PurchaseOrder
from orders.tests import make_customer, stocked_product
from payments.models import Payment

D = Decimal
TODAY = timezone.localdate()
YEAR_START = TODAY.replace(month=1, day=1)


def pl(basis):
    j = Journal(basis, [TODAY])
    assert j.validate() == []
    pl = j.income_statement(YEAR_START, TODAY)
    bs = j.balance_sheet(TODAY)
    assert bs["balanced"], bs["difference"]
    inc = {r["account"].system_key: r["amount"] for r in pl["income"]}
    cogs = {r["account"].system_key: r["amount"] for r in pl["cogs"]}
    liab = {r["account"].system_key: r["amount"] for r in bs["liabilities"]}
    assets = {r["account"].system_key: r["amount"] for r in bs["assets"]}
    return inc, cogs, liab, assets, pl["net_income"]


class PreorderBase(TestCase):
    def setUp(self):
        Account.ensure_system_accounts()
        self.user = User.objects.create_superuser("own", password="x")
        self.sup = Supplier.objects.create(name="Tradepost")
        self.cust = make_customer("Card Shop")
        # 4 on hand at $100; 10 more coming at $120 (+ $50 freight → $125 landed)
        self.p = stocked_product("NT-CASE", qty=4, cost="100.00")
        self.rcv = Receipt.objects.create(supplier=self.sup, freight_cost=D("50"), expected_date=TODAY + timedelta(days=5))
        ReceiptLine.objects.create(receipt=self.rcv, product=self.p, qty=10, unit_cost=D("120.00"))

    def po(self, qty, price="200.00", preorder=True, receipt=None, confirm=True):
        po = PurchaseOrder.objects.create(customer=self.cust, is_preorder=preorder,
                                          preorder_receipt=receipt)
        POLine.objects.create(po=po, product=self.p, qty_ordered=qty, unit_price=D(price))
        if confirm:
            po.confirm(user=self.user)
        return po

    def fresh(self):
        return Product.objects.get(pk=self.p.pk)

    def assert_stock(self, on_hand, avg):
        p = self.fresh()
        self.assertEqual(p.qty_on_hand, on_hand)
        self.assertEqual(p.avg_cost, D(avg))
        self.assertEqual(sum(m.qty_delta for m in StockMovement.objects.filter(product=p)), on_hand)


class PreorderStockRules(PreorderBase):
    def test_preorder_holds_the_on_hand_part_and_promises_the_rest_from_incoming(self):
        po = self.po(12)                       # 4 on hand + 10 incoming = 14 ≥ 12
        self.assertTrue(po.awaiting_stock)
        line = po.live_lines.get()
        self.assertEqual((line.reserved_now, line.waiting_qty), (4, 8))
        p = self.fresh()
        self.assertEqual(p.qty_committed, 4)   # the 4 on the shelf are held for this customer
        self.assertEqual(p.qty_available, 0)   # nobody else can sell them
        self.assertEqual(p.qty_presold, 8)     # 8 are promised from the shipment
        self.assertEqual(p.qty_incoming_free, 2)
        self.assert_stock(4, "100.0000")       # nothing moved
        self.assertEqual(StockMovement.objects.filter(product=p).count(), 1)
        with self.assertRaises(ValidationError):
            self.po(1, preorder=False)         # a normal order cannot take the held units

    def test_preorder_refused_when_more_than_on_hand_plus_incoming(self):
        with self.assertRaises(ValidationError):
            self.po(15)                        # 4 + 10 = 14 < 15

    def test_second_preorder_only_gets_the_free_units(self):
        a = self.po(10)                        # holds the 4 on hand, promises 6 of the 10 incoming
        self.assertEqual(a.live_lines.get().reserved_now, 4)
        b = self.po(4)                         # ok: 4 free incoming left
        self.assertEqual(b.live_lines.get().reserved_now, 0)
        with self.assertRaises(ValidationError):
            self.po(1)                         # nothing left to promise

    def test_normal_order_still_blocked_by_on_hand_only(self):
        with self.assertRaises(ValidationError):
            self.po(5, preorder=False)         # 5 > 4 on hand even though 10 are incoming
        self.po(4, preorder=False)             # fine

    def test_cannot_pick_or_finalize_while_waiting(self):
        po = self.po(6)
        with self.assertRaises(ValidationError):
            po.start_picking(user=self.user)
        with self.assertRaises(ValidationError):
            po.finalize(user=self.user)
        self.assert_stock(4, "100.0000")

    def test_release_refused_until_stock_is_really_there(self):
        po = self.po(6)                        # holds 4, waits for 2
        with self.assertRaises(ValidationError):
            po.release_preorder(user=self.user)
        self.assertEqual([(l.product.sku, n) for l, n in po.preorder_shortfalls()], [("NT-CASE", 2)])

    def test_receipt_post_releases_and_then_normal_flow_costs_exactly(self):
        po = self.po(6, receipt=self.rcv)
        self.rcv.post(user=self.user)
        # avg: (4×100 + 10×125) / 14 = 1650/14 = 117.8571
        self.assert_stock(14, "117.8571")
        po.refresh_from_db()
        self.assertIsNotNone(po.preorder_released_at)
        self.assertFalse(po.awaiting_stock)
        p = self.fresh()
        self.assertEqual(p.qty_committed, 6)   # now it commits like any confirmed order
        self.assertEqual(p.qty_available, 8)
        self.assertEqual([x.pk for x in self.rcv.released_preorders], [po.pk])
        po.finalize(user=self.user)
        self.assert_stock(8, "117.8571")       # a sale never changes the average
        line = po.live_lines.get()
        self.assertEqual(line.cost_snapshot, D("117.8571"))

    def test_release_order_is_tied_receipt_first_then_oldest(self):
        other = Receipt.objects.create(supplier=self.sup)
        ReceiptLine.objects.create(receipt=other, product=self.p, qty=2, unit_cost=D("90"))
        a = self.po(6, receipt=None)           # any incoming, confirmed first
        b = self.po(6, receipt=self.rcv)       # tied to RCV; 4 + 10 + 2 = 16 ≥ 12
        self.rcv.post(user=self.user)          # 14 on hand: both fit (6 + 6)
        a.refresh_from_db(); b.refresh_from_db()
        self.assertIsNotNone(a.preorder_released_at); self.assertIsNotNone(b.preorder_released_at)

    def test_short_shipment_releases_only_what_fits(self):
        a = self.po(10, receipt=self.rcv)
        b = self.po(4, receipt=self.rcv)
        # only 5 of the 10 arrive: 9 on hand → b (4) fits, a (10) waits
        line = self.rcv.lines.get()
        self.rcv.receive_partially({line.pk: 5}, user=self.user, note="dispute")
        a.refresh_from_db(); b.refresh_from_db()
        self.assertIsNone(a.preorder_released_at); self.assertIsNotNone(b.preorder_released_at)
        self.assertEqual(self.fresh().qty_on_hand, 9)
        # a holds 4 on the shelf and waits for 6; b holds 0 and released with 4 → 9 − 4 − 4 = 1 free → short 5
        self.assertEqual([(l.product.sku, n) for l, n in a.preorder_shortfalls()], [("NT-CASE", 5)])
        # the rest arrives on the short order → a releases
        short = self.rcv.short_orders.get()
        short.post(user=self.user)
        a.refresh_from_db()
        self.assertIsNotNone(a.preorder_released_at)

    def test_cancelling_a_waiting_preorder_frees_held_and_incoming_units(self):
        po = self.po(10)                       # holds 4, promises 6
        self.assertEqual(self.fresh().qty_incoming_free, 4)
        self.assertEqual(self.fresh().qty_available, 0)
        po.cancel(user=self.user)
        self.assertEqual(self.fresh().qty_incoming_free, 10)
        self.assertEqual(self.fresh().qty_available, 4)
        self.assert_stock(4, "100.0000")


class PreorderSplitTests(PreorderBase):
    def test_split_ships_in_stock_part_now_and_balance_waits(self):
        other = stocked_product("ETB", qty=3, cost="50.00")
        po = PurchaseOrder.objects.create(customer=self.cust, is_preorder=True, preorder_receipt=self.rcv)
        POLine.objects.create(po=po, product=self.p, qty_ordered=6, unit_price=D("200"))   # 4 here, 2 coming
        POLine.objects.create(po=po, product=other, qty_ordered=2, unit_price=D("60"))     # all in stock
        po.confirm(user=self.user)
        self.assertTrue(po.can_ship_part_now)
        self.assertEqual([(l.product.sku, n, w) for l, n, w in po.ship_now_split()],
                         [("NT-CASE", 4, 2), ("ETB", 2, 0)])
        child = po.split_ship_now(user=self.user)
        po.refresh_from_db()
        # original: 4 cases + 2 ETB, released, normal from here
        self.assertFalse(po.awaiting_stock); self.assertIsNotNone(po.preorder_released_at)
        self.assertEqual({l.product.sku: l.qty_ordered for l in po.live_lines}, {"NT-CASE": 4, "ETB": 2})
        # child: 2 cases waiting on the same RCV, same price, no second shipping charge
        self.assertTrue(child.awaiting_stock); self.assertEqual(child.parent_id, po.pk)
        self.assertEqual(child.preorder_receipt_id, self.rcv.pk); self.assertFalse(child.charge_shipping)
        cl = child.live_lines.get()
        self.assertEqual((cl.product.sku, cl.qty_ordered, cl.unit_price, cl.reserved_now), ("NT-CASE", 2, D("200"), 0))
        p = self.fresh()
        self.assertEqual(p.qty_committed, 4); self.assertEqual(p.qty_presold, 2); self.assertEqual(p.qty_available, 0)
        # ship the original today; nothing about cost changes
        po.finalize(user=self.user)
        self.assert_stock(0, "100.0000")
        self.assertEqual(po.live_lines.get(product=self.p).cost_snapshot, D("100.0000"))
        inv = Invoice.build_from_pos([po], user=self.user)
        self.assertEqual(inv.total, D("920.00"))              # 4×200 + 2×60
        # the shipment lands → child releases, costed at the new average (10 × 125 / 10 = 125)
        self.rcv.post(user=self.user)
        child.refresh_from_db()
        self.assertIsNotNone(child.preorder_released_at)
        self.assert_stock(10, "125.0000")
        child.finalize(user=self.user)
        self.assert_stock(8, "125.0000")
        self.assertEqual(child.live_lines.get().cost_snapshot, D("125.0000"))

    def test_split_refused_with_preorder_invoice_or_nothing_in_stock(self):
        po = self.po(6)
        Invoice.build_preorder(po, user=self.user)
        with self.assertRaises(ValidationError):
            po.split_ship_now(user=self.user)
        po2 = self.po(2)                                        # all 4 on hand already held by po → 0 here
        self.assertEqual(po2.live_lines.get().reserved_now, 0)
        with self.assertRaises(ValidationError):
            po2.split_ship_now(user=self.user)

    def test_split_when_everything_is_in_stock_just_releases(self):
        po = self.po(3)                                         # 3 ≤ 4 on hand: nothing waiting
        self.assertFalse(po.can_ship_part_now)
        self.assertIsNone(po.split_ship_now(user=self.user))
        po.refresh_from_db(); self.assertIsNotNone(po.preorder_released_at)

    def test_page_offers_the_split(self):
        from django.test import Client
        po = self.po(6)
        c = Client(); c.force_login(self.user)
        html = c.get(f"/orders/{po.pk}/").content.decode()
        self.assertIn("Ship in-stock items now", html); self.assertIn("4 of 6", html)
        c.post(f"/orders/{po.pk}/", {"action": "split_ship_now"})
        po.refresh_from_db(); self.assertIsNotNone(po.preorder_released_at)
        child = po.backorders.get()
        html = c.get(f"/orders/{po.pk}/").content.decode()
        self.assertIn("balance waiting on stock", html); self.assertIn(child.number, html)

    def test_pick_queue_hides_waiting_preorders(self):
        from django.test import Client
        po = self.po(6)                                        # holds all 4 on hand
        other = stocked_product("ETB", qty=3, cost="50.00")
        normal = PurchaseOrder.objects.create(customer=self.cust)
        POLine.objects.create(po=normal, product=other, qty_ordered=2, unit_price=D("60"))
        normal.confirm(user=self.user)
        c = Client(); c.force_login(self.user)
        data = c.get("/api/pick/queue/").json()
        nums = [o["number"] for o in data["orders"]]
        self.assertIn(normal.number, nums); self.assertNotIn(po.number, nums)


class PreorderInvoicingAndBooks(PreorderBase):
    def test_preorder_sale_counts_now_with_estimated_cost_then_trues_up_at_shipping(self):
        po = self.po(6, receipt=self.rcv)
        inv = Invoice.build_preorder(po, user=self.user)
        self.assertTrue(inv.is_preorder and inv.awaiting_fulfilment)
        self.assertEqual(inv.total, D("1200.00"))
        self.assertEqual(inv.revenue_date, TODAY)                 # the sale is final today
        line = inv.lines.get()
        # expected landed cost: (4×100 on hand + 10×125 incoming) / 14 = 117.8571
        self.assertEqual(self.fresh().expected_unit_cost, D("117.8571"))
        self.assertEqual((line.cost_snapshot, line.cost_estimate, line.cost_is_estimate), (D("117.8571"), D("117.8571"), True))
        self.assertEqual(inv.cogs, D("707.14"))                   # 6 × 117.8571
        self.assertEqual(inv.gross_profit, D("1200.00") - D("707.14"))
        self.assert_stock(4, "100.0000")                           # invoicing moved no stock
        # accrual: revenue now, estimated cost now, product owed as a liability
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertEqual(assets.get("ar"), D("1200.00"))
        self.assertEqual(inc.get("sales"), D("1200.00"))
        self.assertEqual(cogs.get("cogs"), D("707.14"))
        self.assertEqual(liab.get("goods_owed"), D("707.14"))
        self.assertEqual(assets.get("inventory"), D("400.00"))    # the 4 on hand, untouched
        # customer pays in full now
        pay = Payment.objects.create(customer=self.cust, amount=D("1200.00"), method="zelle")
        pay.apply_to_invoice(inv, D("1200.00"))
        inc_c, cogs_c, liab_c, assets_c, net_c = pl(CASH)
        self.assertEqual(inc_c.get("sales"), D("1200.00"))        # cash basis: income when received
        self.assertNotIn("goods_owed", liab_c)
        # the boxes arrive and the order ships: estimate → actual, liability clears
        self.rcv.post(user=self.user)
        po.refresh_from_db(); po.finalize(user=self.user)
        po.refresh_from_db(); inv.refresh_from_db(); line.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.INVOICED)
        self.assertIsNotNone(inv.preorder_fulfilled_at)
        self.assertEqual((line.cost_snapshot, line.cost_is_estimate), (D("117.8571"), False))
        self.assert_stock(8, "117.8571")
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertEqual(inc.get("sales"), D("1200.00"))
        self.assertNotIn("goods_owed", liab)
        self.assertEqual(cogs.get("cogs"), D("707.14"))           # estimate reversed, actual movement booked
        self.assertEqual(assets.get("inventory"), D("942.86"))    # 8 × 117.8571
        self.assertEqual(inv.gross_profit, D("1200.00") - D("707.14"))

    def test_estimate_differs_from_actual_and_the_books_end_on_the_actual(self):
        # freight turns out higher than planned: estimate 117.8571, actual higher
        po = self.po(6, receipt=self.rcv)
        inv = Invoice.build_preorder(po, user=self.user)
        self.rcv.freight_cost = D("190"); self.rcv.save(update_fields=["freight_cost"])
        self.rcv.post(user=self.user)                              # landed 139 → avg (400+1390)/14 = 127.8571
        po.refresh_from_db(); po.finalize(user=self.user)
        line = inv.lines.get()
        self.assertEqual(line.cost_snapshot, D("127.8571")); self.assertEqual(line.cost_estimate, D("117.8571"))
        self.assertEqual(inv.cogs, D("767.14"))                   # 6 × 127.8571 — the real cost
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertEqual(cogs.get("cogs"), D("767.14"))           # books agree with the invoice
        self.assertNotIn("goods_owed", liab)

    def test_cannot_double_bill_a_preorder(self):
        po = self.po(6, receipt=self.rcv)
        Invoice.build_preorder(po, user=self.user)
        with self.assertRaises(ValidationError):
            Invoice.build_preorder(po, user=self.user)
        self.rcv.post(user=self.user); po.refresh_from_db(); po.finalize(user=self.user)
        with self.assertRaises(ValidationError):
            Invoice.build_from_pos([po], user=self.user)       # already invoiced as a preorder

    def test_preorder_invoice_only_for_confirmed_preorders(self):
        normal = self.po(2, preorder=False)
        with self.assertRaises(ValidationError):
            Invoice.build_from_pos([normal], user=self.user)   # a normal confirmed order is "not finalized"
        draft = self.po(2, confirm=False)
        with self.assertRaises(ValidationError):
            Invoice.build_from_pos([draft], user=self.user)

    def test_normal_invoice_screen_consolidates_preorders_with_shipped_orders(self):
        from django.test import Client
        other = stocked_product("ETB", qty=5, cost="50.00")
        shipped = PurchaseOrder.objects.create(customer=self.cust)
        POLine.objects.create(po=shipped, product=other, qty_ordered=2, unit_price=D("60"))
        shipped.confirm(user=self.user); shipped.finalize(user=self.user)
        pre = self.po(6, receipt=self.rcv)
        c = Client(); c.force_login(self.user)
        html = c.get(f"/invoices/new/?po={pre.pk}").content.decode()
        self.assertIn(pre.number, html); self.assertIn(shipped.number, html); self.assertIn("⏳ preorder", html)
        # one invoice for both, with a manual line, from the ordinary screen
        r = c.post("/invoices/new/", {"po_ids": [shipped.pk, pre.pk], "shipping_charge": "15.00",
                                       "m_desc": ["Sleeves"], "m_qty": ["10"], "m_price": ["1.50"]})
        inv = Invoice.objects.latest("pk")
        self.assertTrue(inv.is_preorder and inv.awaiting_fulfilment)
        self.assertEqual(inv.total, D("120.00") + D("1200.00") + D("15.00") + D("15.00"))
        self.assertEqual(shipped.__class__.objects.get(pk=shipped.pk).status, PurchaseOrder.INVOICED)
        self.assertEqual(PurchaseOrder.objects.get(pk=pre.pk).status, PurchaseOrder.CONFIRMED)
        self.assertEqual(inv.lines.get(po=shipped).cost_snapshot, D("50.0000"))
        pre_line = inv.lines.get(po=pre)
        self.assertEqual((pre_line.cost_snapshot, pre_line.cost_is_estimate), (D("117.8571"), True))
        # the whole sale counts now; only the preorder part is accrued as product owed
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertEqual(inc.get("sales"), inv.total - D("15.00"))   # everything but the shipping charge
        self.assertEqual(liab.get("goods_owed"), D("707.14"))
        self.assertEqual(cogs.get("cogs"), D("100.00") + D("707.14"))  # shipped ETBs real + preorder estimate
        self.rcv.post(user=self.user)
        pre.refresh_from_db(); pre.finalize(user=self.user)
        inv.refresh_from_db()
        self.assertIsNotNone(inv.preorder_fulfilled_at)
        self.assertEqual(inv.lines.get(po=pre).cost_snapshot, D("117.8571"))
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertNotIn("goods_owed", liab)
        self.assertEqual(cogs.get("cogs"), D("100.00") + D("707.14"))

    def test_two_preorders_on_one_invoice_wait_for_the_last_to_ship(self):
        other = stocked_product("ETB", qty=0, cost="50.00")
        r2 = Receipt.objects.create(supplier=self.sup)
        ReceiptLine.objects.create(receipt=r2, product=other, qty=5, unit_cost=D("40"))
        a = self.po(6, receipt=self.rcv)
        b = PurchaseOrder.objects.create(customer=self.cust, is_preorder=True, preorder_receipt=r2)
        POLine.objects.create(po=b, product=other, qty_ordered=3, unit_price=D("60"))
        b.confirm(user=self.user)
        inv = Invoice.build_from_pos([a, b], user=self.user)
        self.rcv.post(user=self.user); a.refresh_from_db(); a.finalize(user=self.user)
        inv.refresh_from_db()
        self.assertIsNone(inv.preorder_fulfilled_at)              # b still waiting
        self.assertEqual(inv.lines.get(po=a).cost_snapshot, D("117.8571"))
        self.assertEqual(PurchaseOrder.objects.get(pk=a.pk).status, PurchaseOrder.INVOICED)
        r2.post(user=self.user); b.refresh_from_db(); b.finalize(user=self.user)
        inv.refresh_from_db()
        self.assertIsNotNone(inv.preorder_fulfilled_at)
        self.assertEqual(inv.lines.get(po=b).cost_snapshot, D("40.0000"))

    def test_void_preorder_invoice_then_order_can_be_cancelled_or_rebilled(self):
        po = self.po(6)
        inv = Invoice.build_preorder(po, user=self.user)
        with self.assertRaises(ValidationError):
            po.cancel(user=self.user)                          # billed: void first
        inv.void(user=self.user)
        self.assertIsNone(PurchaseOrder.objects.get(pk=po.pk).preorder_invoice)
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertNotIn("goods_owed", liab); self.assertNotIn("ar", assets); self.assertNotIn("sales", inc)
        po.cancel(user=self.user)
        self.assertEqual(self.fresh().qty_incoming_free, 10)

    def test_unfinalize_returns_to_the_estimate_and_restores_stock(self):
        po = self.po(6, receipt=self.rcv)
        inv = Invoice.build_preorder(po, user=self.user)
        self.rcv.post(user=self.user); po.refresh_from_db(); po.finalize(user=self.user)
        po.refresh_from_db()
        po.unfinalize(user=self.user, reason="wrong cost")
        inv.refresh_from_db(); po.refresh_from_db()
        self.assertIsNone(inv.preorder_fulfilled_at); self.assertEqual(inv.revenue_date, TODAY)
        line = inv.lines.get()
        self.assertEqual((line.cost_snapshot, line.cost_is_estimate), (D("117.8571"), True))   # back to the estimate
        self.assertEqual(po.status, PurchaseOrder.CONFIRMED)
        self.assert_stock(14, "117.8571")
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertEqual(inc.get("sales"), D("1200.00")); self.assertEqual(cogs.get("cogs"), D("707.14"))
        self.assertEqual(liab.get("goods_owed"), D("707.14"))
        po.finalize(user=self.user)                            # and again, cleanly
        self.assert_stock(8, "117.8571")

    def test_preorder_without_early_invoice_bills_normally_after_shipping(self):
        po = self.po(6, receipt=self.rcv)
        self.rcv.post(user=self.user); po.refresh_from_db(); po.finalize(user=self.user)
        self.assertEqual(po.status, PurchaseOrder.FINALIZED)
        inv = Invoice.build_from_pos([po], user=self.user)
        self.assertFalse(inv.is_preorder); self.assertEqual(inv.revenue_date, TODAY)
        self.assertEqual(inv.lines.get().cost_snapshot, D("117.8571"))

    def test_profit_reports_show_the_preorder_sale_at_once(self):
        from django.test import Client
        po = self.po(6)
        Invoice.build_preorder(po, user=self.user)
        c = Client(); c.force_login(self.user)
        html = c.get("/reports/pnl/").content.decode()
        self.assertIn("1200.00", html)                         # the sale counts the day it is made
        self.assertIn("707.14", html)                          # at the estimated cost
        r = c.get("/").content.decode()
        self.assertIn("presold", r)                            # dashboard flags presold incoming units

    def test_pages_render(self):
        from django.test import Client
        po = self.po(6, receipt=self.rcv)
        inv = Invoice.build_preorder(po, user=self.user)
        c = Client(); c.force_login(self.user)
        html = c.get(f"/orders/{po.pk}/").content.decode()
        self.assertIn("Preorder waiting on stock", html); self.assertIn(f"RCV-{self.rcv.pk}", html)
        self.assertIn(inv.number, html); self.assertNotIn("Invoice preorder now", html)
        html = c.get(f"/inventory/receiving/{self.rcv.pk}/").content.decode()
        self.assertIn("customer preorder", html); self.assertIn(po.number, html)
        html = c.get(f"/invoices/{inv.pk}/").content.decode()
        self.assertIn("product not yet shipped", html)
        html = c.get(f"/inventory/{self.p.pk}/").content.decode()
        self.assertIn("2 presold", html)                        # 4 held on the shelf, 2 promised from the shipment
        html = c.get(f"/orders/{po.pk}/edit/").content.decode()
        self.assertIn("Preorder", html)


class FixPOLineQtyTests(PreorderBase):
    def test_confirmed_order_keeps_total(self):
        po = self.po(2, preorder=False)
        po.lines.get().fix_qty_keep_total(4, user=self.user)
        l = po.lines.get()
        self.assertEqual((l.qty_ordered, l.unit_price, l.line_total), (4, Decimal("100"), Decimal("400")))
        with self.assertRaises(ValidationError):
            po.lines.get().fix_qty_keep_total(9, user=self.user)     # only 4 on hand

    def test_waiting_preorder_refreshes_reservation(self):
        po = self.po(6)
        self.assertEqual(po.lines.get().preorder_reserved, 4)
        po.lines.get().fix_qty_keep_total(10, user=self.user)
        l = po.lines.get()
        self.assertEqual((l.qty_ordered, l.preorder_reserved, l.unit_price), (10, 4, Decimal("120")))
        self.assertEqual(l.line_total, Decimal("1200"))
        po.lines.get().fix_qty_keep_total(3, user=self.user)
        self.assertEqual(po.lines.get().preorder_reserved, 3)

    def test_finalized_is_refused(self):
        po = self.po(2, preorder=False)
        po.finalize(user=self.user)
        with self.assertRaises(ValidationError):
            po.lines.get().fix_qty_keep_total(3, user=self.user)
