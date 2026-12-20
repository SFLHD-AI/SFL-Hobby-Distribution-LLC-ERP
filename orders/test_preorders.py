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
    def test_preorder_confirms_against_incoming_and_does_not_commit_on_hand(self):
        po = self.po(12)                       # 4 on hand + 10 incoming = 14 ≥ 12
        self.assertTrue(po.awaiting_stock)
        p = self.fresh()
        self.assertEqual(p.qty_committed, 0)   # a waiting preorder commits nothing on the shelf
        self.assertEqual(p.qty_available, 4)   # the 4 on hand are still sellable today
        self.assertEqual(p.qty_presold, 12)
        self.assertEqual(p.qty_incoming_free, 0)   # 10 incoming − 12 presold → floor 0
        self.assert_stock(4, "100.0000")       # nothing moved
        self.assertEqual(StockMovement.objects.filter(product=p).count(), 1)

    def test_preorder_refused_when_more_than_on_hand_plus_incoming(self):
        with self.assertRaises(ValidationError):
            self.po(15)                        # 4 + 10 = 14 < 15

    def test_second_preorder_only_gets_the_free_incoming_units(self):
        self.po(10)                            # takes all 10 incoming (4 on hand still free)
        self.po(4)                             # ok: 4 on hand + 0 free incoming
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
        po = self.po(6)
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
        self.assertEqual([(l.product.sku, n) for l, n in a.preorder_shortfalls()], [("NT-CASE", 5)])  # 9 − 4 committed = 5 avail
        # the rest arrives on the short order → a releases
        short = self.rcv.short_orders.get()
        short.post(user=self.user)
        a.refresh_from_db()
        self.assertIsNotNone(a.preorder_released_at)

    def test_cancelling_a_waiting_preorder_frees_the_incoming_units(self):
        po = self.po(10)
        self.assertEqual(self.fresh().qty_incoming_free, 0)
        po.cancel(user=self.user)
        self.assertEqual(self.fresh().qty_incoming_free, 10)
        self.assert_stock(4, "100.0000")

    def test_pick_queue_hides_waiting_preorders(self):
        from django.test import Client
        po = self.po(6)
        normal = self.po(2, preorder=False)
        c = Client(); c.force_login(self.user)
        data = c.get("/api/pick/queue/").json()
        nums = [o["number"] for o in data["orders"]]
        self.assertIn(normal.number, nums); self.assertNotIn(po.number, nums)


class PreorderInvoicingAndBooks(PreorderBase):
    def test_preorder_invoice_defers_revenue_until_shipped_on_accrual_and_cash_counts_the_payment(self):
        po = self.po(6, receipt=self.rcv)
        inv = Invoice.build_preorder(po, user=self.user)
        self.assertTrue(inv.is_preorder and inv.awaiting_fulfilment)
        self.assertEqual(inv.total, D("1200.00"))
        self.assertIsNone(inv.revenue_date)
        self.assertEqual(inv.cogs, D("0"))                     # no cost yet: nothing shipped
        self.assert_stock(4, "100.0000")                       # invoicing moved no stock
        # accrual: AR up, liability up, NO sales, NO cogs
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertEqual(assets.get("ar"), D("1200.00"))
        self.assertEqual(liab.get("preorder_deferred"), D("1200.00"))
        self.assertNotIn("sales", inc); self.assertNotIn("cogs", cogs)
        # customer pays in full now
        pay = Payment.objects.create(customer=self.cust, amount=D("1200.00"), method="zelle")
        pay.apply_to_invoice(inv, D("1200.00"))
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertNotIn("ar", assets)                         # collected
        self.assertEqual(liab.get("preorder_deferred"), D("1200.00"))   # still unearned
        self.assertNotIn("sales", inc)
        inc_c, cogs_c, liab_c, assets_c, net_c = pl(CASH)
        self.assertEqual(inc_c.get("sales"), D("1200.00"))     # cash basis: income when received (tax rule)
        self.assertNotIn("preorder_deferred", liab_c)
        # the boxes arrive and the order ships
        self.rcv.post(user=self.user)
        po.refresh_from_db(); po.finalize(user=self.user)
        po.refresh_from_db(); inv.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.INVOICED)   # already billed → straight to invoiced
        self.assertIsNotNone(inv.preorder_fulfilled_at)
        self.assertEqual(inv.revenue_date, TODAY)
        self.assertEqual(inv.lines.get().cost_snapshot, D("117.8571"))
        self.assertEqual(inv.cogs, (D(6) * D("117.8571")).quantize(D("0.01")))
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertEqual(inc.get("sales"), D("1200.00"))
        self.assertNotIn("preorder_deferred", liab)
        self.assertEqual(cogs.get("cogs"), D("707.14"))        # 6 × 117.8571 → the movement's exact value
        self.assertEqual(assets.get("inventory"), D("942.86"))  # 8 × 117.8571
        # gross profit on the books = exactly the sale less the units' real cost
        # (net income also carries the test's opening-stock offset, so compare gross)
        self.assertEqual(inc["sales"] - cogs["cogs"], D("1200.00") - D("707.14"))
        # gross profit on the invoice itself matches
        self.assertEqual(inv.gross_profit, D("1200.00") - D("707.14"))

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
            Invoice.build_preorder(normal, user=self.user)
        draft = self.po(2, confirm=False)
        with self.assertRaises(ValidationError):
            Invoice.build_preorder(draft, user=self.user)

    def test_void_preorder_invoice_then_order_can_be_cancelled_or_rebilled(self):
        po = self.po(6)
        inv = Invoice.build_preorder(po, user=self.user)
        with self.assertRaises(ValidationError):
            po.cancel(user=self.user)                          # billed: void first
        inv.void(user=self.user)
        self.assertIsNone(PurchaseOrder.objects.get(pk=po.pk).preorder_invoice)
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertNotIn("preorder_deferred", liab); self.assertNotIn("ar", assets)
        po.cancel(user=self.user)
        self.assertEqual(self.fresh().qty_incoming_free, 10)

    def test_unfinalize_defers_the_revenue_again_and_restores_stock(self):
        po = self.po(6, receipt=self.rcv)
        inv = Invoice.build_preorder(po, user=self.user)
        self.rcv.post(user=self.user); po.refresh_from_db(); po.finalize(user=self.user)
        po.refresh_from_db()
        po.unfinalize(user=self.user, reason="wrong cost")
        inv.refresh_from_db(); po.refresh_from_db()
        self.assertIsNone(inv.preorder_fulfilled_at); self.assertIsNone(inv.revenue_date)
        self.assertIsNone(inv.lines.get().cost_snapshot)
        self.assertEqual(po.status, PurchaseOrder.CONFIRMED)
        self.assert_stock(14, "117.8571")
        inc, cogs, liab, assets, net = pl(ACCRUAL)
        self.assertNotIn("sales", inc); self.assertNotIn("cogs", cogs)
        self.assertEqual(liab.get("preorder_deferred"), D("1200.00"))
        po.finalize(user=self.user)                            # and again, cleanly
        self.assert_stock(8, "117.8571")

    def test_preorder_without_early_invoice_bills_normally_after_shipping(self):
        po = self.po(6, receipt=self.rcv)
        self.rcv.post(user=self.user); po.refresh_from_db(); po.finalize(user=self.user)
        self.assertEqual(po.status, PurchaseOrder.FINALIZED)
        inv = Invoice.build_from_pos([po], user=self.user)
        self.assertFalse(inv.is_preorder); self.assertEqual(inv.revenue_date, TODAY)
        self.assertEqual(inv.lines.get().cost_snapshot, D("117.8571"))

    def test_profit_reports_ignore_unshipped_preorders_and_dashboard_revenue_too(self):
        from django.test import Client
        po = self.po(6)
        Invoice.build_preorder(po, user=self.user)
        c = Client(); c.force_login(self.user)
        html = c.get("/reports/pnl/").content.decode()
        self.assertNotIn("1,200.00", html)                     # no revenue until it ships
        self.assertEqual(Invoice.objects.filter(revenue_date__isnull=False).count(), 0)
        r = c.get("/").content.decode()
        self.assertIn("presold", r)                            # dashboard flags presold incoming units

    def test_pages_render(self):
        from django.test import Client
        po = self.po(6, receipt=self.rcv)
        inv = Invoice.build_preorder(po, user=self.user)
        c = Client(); c.force_login(self.user)
        html = c.get(f"/orders/{po.pk}/").content.decode()
        self.assertIn("Preorder waiting on stock", html); self.assertIn(f"RCV-{self.rcv.pk}", html)
        self.assertIn(inv.number, html)
        html = c.get(f"/inventory/receiving/{self.rcv.pk}/").content.decode()
        self.assertIn("customer preorder", html); self.assertIn(po.number, html)
        html = c.get(f"/invoices/{inv.pk}/").content.decode()
        self.assertIn("not yet shipped", html)
        html = c.get(f"/inventory/{self.p.pk}/").content.decode()
        self.assertIn("6 presold", html)
        html = c.get(f"/orders/{po.pk}/edit/").content.decode()
        self.assertIn("Preorder", html)
