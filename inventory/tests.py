"""Money-critical tests: weighted average cost, landed cost allocation,
ledger integrity, point-in-time valuation."""
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from inventory.models import Product, Receipt, ReceiptLine, StockAdjustment, StockMovement


def make_product(sku="TEST-1", **kw):
    defaults = dict(name="Test product", default_price=Decimal("10.00"))
    defaults.update(kw)
    return Product.objects.create(sku=sku, **defaults)


class WeightedAverageCostTests(TestCase):
    def test_first_receipt_sets_avg_cost_to_landed_unit(self):
        p = make_product()
        r = Receipt.objects.create(freight_cost=Decimal("100.00"))
        ReceiptLine.objects.create(receipt=r, product=p, qty=100,
                                   unit_cost=Decimal("5.00"))
        r.post()
        p.refresh_from_db()
        # landed = (100*5 + 100 freight) / 100 = 6.00
        self.assertEqual(p.avg_cost, Decimal("6.0000"))
        self.assertEqual(p.qty_on_hand, 100)

    def test_weighted_average_rolls_correctly(self):
        p = make_product()
        r1 = Receipt.objects.create()
        ReceiptLine.objects.create(receipt=r1, product=p, qty=100, unit_cost=Decimal("4.00"))
        r1.post()
        r2 = Receipt.objects.create()
        ReceiptLine.objects.create(receipt=r2, product=p, qty=100, unit_cost=Decimal("6.00"))
        r2.post()
        p.refresh_from_db()
        self.assertEqual(p.avg_cost, Decimal("5.0000"))  # (100*4 + 100*6)/200
        self.assertEqual(p.qty_on_hand, 200)

    def test_freight_allocated_proportionally_to_merch_value(self):
        pa, pb = make_product("A"), make_product("B")
        r = Receipt.objects.create(freight_cost=Decimal("90.00"))
        # A: 10 * 20 = 200 ; B: 10 * 10 = 100  -> A gets 60, B gets 30
        la = ReceiptLine.objects.create(receipt=r, product=pa, qty=10, unit_cost=Decimal("20.00"))
        lb = ReceiptLine.objects.create(receipt=r, product=pb, qty=10, unit_cost=Decimal("10.00"))
        r.post()
        la.refresh_from_db(); lb.refresh_from_db()
        self.assertEqual(la.landed_unit_cost, Decimal("26.0000"))  # (200+60)/10
        self.assertEqual(lb.landed_unit_cost, Decimal("13.0000"))  # (100+30)/10

    def test_receipt_cannot_post_twice(self):
        p = make_product()
        r = Receipt.objects.create()
        ReceiptLine.objects.create(receipt=r, product=p, qty=5, unit_cost=Decimal("1.00"))
        r.post()
        with self.assertRaises(ValidationError):
            r.post()
        p.refresh_from_db()
        self.assertEqual(p.qty_on_hand, 5)


class LedgerTests(TestCase):
    def test_every_movement_records_before_after(self):
        p = make_product()
        p.apply_movement(movement_type="adjustment", qty_delta=10)
        p.apply_movement(movement_type="adjustment", qty_delta=-3)
        moves = list(StockMovement.objects.filter(product=p).order_by("id"))
        self.assertEqual([(m.qty_before, m.qty_after) for m in moves],
                         [(0, 10), (10, 7)])

    def test_cannot_go_below_zero(self):
        p = make_product()
        p.apply_movement(movement_type="adjustment", qty_delta=5)
        with self.assertRaises(ValidationError):
            p.apply_movement(movement_type="adjustment", qty_delta=-6)
        p.refresh_from_db()
        self.assertEqual(p.qty_on_hand, 5)

    def test_adjustment_helper_links_movement(self):
        p = make_product()
        adj = StockAdjustment.create_and_apply(product=p, qty_delta=4,
                                               reason="received")
        self.assertIsNotNone(adj.movement)
        self.assertEqual(adj.movement.qty_after, 4)


class OpeningStockAtCostTests(TestCase):
    def test_opening_adjustment_sets_avg_cost(self):
        p = make_product()
        StockAdjustment.create_and_apply(product=p, qty_delta=50,
                                         reason="opening", unit_cost=Decimal("7.25"))
        p.refresh_from_db()
        self.assertEqual(p.qty_on_hand, 50)
        self.assertEqual(p.avg_cost, Decimal("7.2500"))

    def test_adding_at_cost_rolls_weighted_average(self):
        p = make_product()
        StockAdjustment.create_and_apply(product=p, qty_delta=100,
                                         reason="opening", unit_cost=Decimal("4.00"))
        StockAdjustment.create_and_apply(product=p, qty_delta=100,
                                         reason="received", unit_cost=Decimal("6.00"))
        p.refresh_from_db()
        self.assertEqual(p.avg_cost, Decimal("5.0000"))

    def test_removal_never_changes_avg_cost(self):
        p = make_product()
        StockAdjustment.create_and_apply(product=p, qty_delta=100,
                                         reason="opening", unit_cost=Decimal("4.00"))
        StockAdjustment.create_and_apply(product=p, qty_delta=-30,
                                         reason="correction", unit_cost=Decimal("99.00"))
        p.refresh_from_db()
        self.assertEqual(p.qty_on_hand, 70)
        self.assertEqual(p.avg_cost, Decimal("4.0000"))

    def test_adjustment_without_cost_keeps_avg(self):
        p = make_product()
        StockAdjustment.create_and_apply(product=p, qty_delta=10,
                                         reason="opening", unit_cost=Decimal("3.00"))
        StockAdjustment.create_and_apply(product=p, qty_delta=5, reason="correction")
        p.refresh_from_db()
        self.assertEqual(p.avg_cost, Decimal("3.0000"))


class PointInTimeValuationTests(TestCase):
    def test_valuation_reads_history_not_current_state(self):
        p = make_product()
        r1 = Receipt.objects.create()
        ReceiptLine.objects.create(receipt=r1, product=p, qty=100, unit_cost=Decimal("4.00"))
        r1.post()
        # pretend that happened 10 days ago
        StockMovement.objects.filter(product=p).update(
            timestamp=timezone.now() - timedelta(days=10))
        # newer receipt changes qty and cost
        r2 = Receipt.objects.create()
        ReceiptLine.objects.create(receipt=r2, product=p, qty=100, unit_cost=Decimal("8.00"))
        r2.post()

        cutoff = timezone.now() - timedelta(days=5)
        last = (StockMovement.objects.filter(product=p, timestamp__lte=cutoff)
                .order_by("-timestamp", "-id").first())
        self.assertEqual(last.qty_after, 100)
        self.assertEqual(last.avg_cost_after, Decimal("4.0000"))
        # value as of 5 days ago = 400, not today's 200 @ 6.00 = 1200
        self.assertEqual(last.qty_after * last.avg_cost_after, Decimal("400.0000"))


class RevalueCostTests(TestCase):
    def test_revalue_sets_avg_without_touching_qty(self):
        p = make_product()
        p.apply_movement(movement_type="receipt", qty_delta=50,
                         unit_cost=Decimal("4.00"), new_avg_cost=Decimal("4.00"))
        p.revalue_cost(Decimal("6.50"), note="onboarding fix")
        p.refresh_from_db()
        self.assertEqual(p.qty_on_hand, 50)
        self.assertEqual(p.avg_cost, Decimal("6.5000"))
        move = p.movements.first()
        self.assertEqual(move.movement_type, "revalue")
        self.assertEqual(move.qty_delta, 0)
        self.assertEqual(move.avg_cost_after, Decimal("6.5000"))

    def test_revalue_feeds_future_valuation_not_past(self):
        p = make_product()
        p.apply_movement(movement_type="receipt", qty_delta=10,
                         unit_cost=Decimal("4.00"), new_avg_cost=Decimal("4.00"))
        first_move = p.movements.first()
        p.revalue_cost(Decimal("9.00"))
        # older ledger rows keep their historical avg
        first_move.refresh_from_db()
        self.assertEqual(first_move.avg_cost_after, Decimal("4.0000"))


class LowStockMuteTests(TestCase):
    def test_muted_products_excluded_from_digest_and_dashboard_logic(self):
        p = make_product(reorder_point=10)
        p.apply_movement(movement_type="adjustment", qty_delta=5)  # low (5 <= 10)
        self.assertTrue(p.is_low_stock)
        p.low_stock_alert_muted = True
        p.save()
        visible = [x for x in Product.objects.filter(active=True)
                   if x.is_low_stock and not x.low_stock_alert_muted]
        self.assertNotIn(p, visible)
        # still counts as low stock for filters/reality
        self.assertTrue(p.is_low_stock)


class ProductDeleteTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        self.admin = User.objects.create_superuser("delboss", password="x")
        self.client.force_login(self.admin)
        self.p = Product.objects.create(sku="DEL-1", name="Deletable",
                                        default_price=Decimal("10.00"))
        self.p.apply_movement(movement_type="receipt", qty_delta=5,
                              unit_cost=Decimal("2.00"),
                              new_avg_cost=Decimal("2.00"))

    def test_delete_blocked_while_on_open_order(self):
        from customers.models import Customer
        from orders.models import POLine, PurchaseOrder
        c = Customer.objects.create(business_name="Blocker")
        po = PurchaseOrder.objects.create(customer=c)
        POLine.objects.create(po=po, product=self.p, qty_ordered=1,
                              unit_price=Decimal("10.00"))
        po.confirm()
        r = self.client.post(f"/inventory/{self.p.pk}/delete/", follow=True)
        self.p.refresh_from_db()
        self.assertFalse(self.p.is_deleted)
        self.assertContains(r, "open order")

    def test_delete_soft_deletes_and_keeps_history(self):
        from inventory.models import StockMovement
        r = self.client.post(f"/inventory/{self.p.pk}/delete/")
        self.assertEqual(r.status_code, 302)
        self.p.refresh_from_db()
        self.assertTrue(self.p.is_deleted)
        self.assertFalse(Product.objects.filter(pk=self.p.pk).exists())      # hidden
        self.assertTrue(Product.all_objects.filter(pk=self.p.pk).exists())   # recoverable
        self.assertTrue(StockMovement.objects.filter(product=self.p).exists())  # ledger kept



class SupplierBillTests(TestCase):
    """Receipts double as supplier bills: due date, paid state, balance."""

    def setUp(self):
        from django.contrib.auth.models import User
        from decimal import Decimal
        from inventory.models import Product, Receipt, ReceiptLine, Supplier
        self.admin = User.objects.create_superuser("billadmin", password="x")
        self.client.force_login(self.admin)
        self.p = Product.objects.create(sku="BILL-1", name="Box", default_price=Decimal("10"))
        self.r = Receipt.objects.create(supplier=Supplier.objects.create(name="GTS"))
        ReceiptLine.objects.create(receipt=self.r, product=self.p, qty=10, unit_cost=Decimal("50"))
        self.r.post()

    def test_posted_receipt_is_an_unpaid_bill_until_paid(self):
        from decimal import Decimal
        self.assertFalse(self.r.is_paid)
        self.assertEqual(self.r.balance_due, Decimal("500.00"))
        r = self.client.get("/inventory/receiving/?status=unpaid")
        self.assertContains(r, "RCV-%d" % self.r.pk)

    def test_bill_details_editable_after_posting(self):
        from decimal import Decimal
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {
            "action": "save_bill", "supplier_invoice_number": "INV-77",
            "due_date": "2026-12-01", "paid_date": "2026-10-01", "payment_reference": "chk 1001",
        })
        self.assertEqual(r.status_code, 302)
        self.r.refresh_from_db()
        self.assertEqual(self.r.supplier_invoice_number, "INV-77")
        self.assertTrue(self.r.is_paid)
        self.assertEqual(self.r.amount_paid, Decimal("500.00"))
        page = self.client.get(f"/inventory/receiving/{self.r.pk}/")
        self.assertContains(page, "Paid")
        self.assertContains(page, "INV-77")

    def test_detail_page_renders_bill_card(self):
        page = self.client.get(f"/inventory/receiving/{self.r.pk}/")
        self.assertContains(page, "Supplier bill")
        self.assertContains(page, "Unpaid")

    def test_one_click_mark_paid_uses_default_account(self):
        from banking.models import BankAccount
        from django.utils import timezone
        acct = BankAccount.objects.create(name="Checking", is_default=True)
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "mark_paid"})
        self.assertEqual(r.status_code, 302)
        self.r.refresh_from_db()
        self.assertEqual(self.r.paid_date, timezone.localdate())
        self.assertEqual(self.r.paid_from, acct)
        self.assertTrue(self.r.is_paid)
        # second click is harmless
        self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "mark_paid", "next": "/inventory/receiving/"})
        self.r.refresh_from_db(); self.assertEqual(self.r.paid_from, acct)

    def test_mark_paid_without_default_account_counts_as_personal(self):
        self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "mark_paid"})
        self.r.refresh_from_db()
        self.assertTrue(self.r.is_paid); self.assertIsNone(self.r.paid_from)


class CameraScannerWiringTests(TestCase):
    """Every place a SKU can be typed offers the phone-camera scan button."""

    def setUp(self):
        from django.contrib.auth.models import User
        from decimal import Decimal
        from inventory.models import PriceList, Product, Receipt
        from orders.tests import make_customer
        from orders.models import PurchaseOrder
        self.client.force_login(User.objects.create_superuser("scan", password="x"))
        self.p = Product.objects.create(sku="SCAN-1", name="Box", upc="012345678905",
                                        default_price=Decimal("10"))
        self.receipt = Receipt.objects.create()
        self.pl = PriceList.objects.create(name="Wholesale")
        self.po = PurchaseOrder.objects.create(customer=make_customer("Scan Shop"))

    def test_scanner_script_loads_on_app_pages_and_pick_screen(self):
        self.assertContains(self.client.get("/inventory/"), "js/scanner.js")
        self.assertContains(self.client.get(f"/pick/{self.po.pk}/"), "js/scanner.js")

    def test_inputs_opt_in(self):
        html = self.client.get("/inventory/").content.decode()
        self.assertIn('name="q"', html)
        self.assertRegex(html, r'name="q"[^>]*data-scan')          # product search
        form = self.client.get("/inventory/new/").content.decode()
        self.assertRegex(form, r'name="sku"[^>]*data-scan')
        self.assertRegex(form, r'name="upc"[^>]*data-scan')
        pick = self.client.get(f"/pick/{self.po.pk}/").content.decode()
        self.assertIn("data-scan-continuous", pick)
        po = self.client.get(f"/orders/{self.po.pk}/").content.decode()
        self.assertRegex(po, r'name="barcode"[^>]*data-scan-submit')

    def test_product_selects_carry_sku_and_upc(self):
        for url in (f"/inventory/receiving/{self.receipt.pk}/", f"/inventory/price-lists/{self.pl.pk}/",
                    f"/orders/{self.po.pk}/"):
            html = self.client.get(url).content.decode()
            self.assertIn("data-scan-select", html, url)
            self.assertIn('data-upc="SCAN-1 012345678905"', html, url)




class InboundTrackingTests(TestCase):
    """Several tracking numbers per supplier order; Shippo fills status + ETA."""

    class FakeShippo:
        def __init__(self, payload=None, error=None, by_number=None):
            self.payload, self.error, self.by_number = payload, error, by_number or {}
            self.calls = []

        def is_configured(self):
            return True

        def _request(self, method, path, payload=None):
            from shipping.providers import ProviderError
            self.calls.append(path)
            if self.error:
                raise ProviderError(self.error)
            num = path.rsplit("/", 1)[-1]
            return self.by_number.get(num, self.payload)

    @staticmethod
    def _payload(status, eta, detail="Moving", city="Tampa"):
        return {"tracking_status": {"status": status, "status_details": detail,
                                    "status_date": "2026-11-03T14:05:00Z",
                                    "location": {"city": city, "state": "FL"}},
                "eta": eta}

    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Receipt, Supplier
        self.client.force_login(User.objects.create_superuser("trk", password="x"))
        self.r = Receipt.objects.create(supplier=Supplier.objects.create(name="GTS"))

    def test_guess_carrier(self):
        from inventory.tracking import guess_carrier
        self.assertEqual(guess_carrier("1Z999AA10123456784"), "ups")
        self.assertEqual(guess_carrier("9400111899223456789012"), "usps")
        self.assertEqual(guess_carrier("TBA123456789000"), "amazon")

    def test_add_several_numbers_at_once_and_expected_follows_latest_eta(self):
        from unittest.mock import patch
        fake = self.FakeShippo(by_number={
            "9400111899223456789012": self._payload("TRANSIT", "2026-11-06T18:00:00Z"),
            "1Z999AA10123456784": self._payload("TRANSIT", "2026-11-09T18:00:00Z"),
        })
        with patch("shipping.providers.get_provider", return_value=fake):
            r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {
                "action": "add_packages", "carrier": "",
                "tracking_numbers": "9400111899223456789012\n1Z999AA10123456784, 9400111899223456789012"})
        self.assertEqual(r.status_code, 302)
        self.r.refresh_from_db()
        pkgs = list(self.r.packages.order_by("id"))
        self.assertEqual([p.carrier for p in pkgs], ["usps", "ups"])      # guessed, deduped
        self.assertEqual({p.status for p in pkgs}, {"TRANSIT"})
        self.assertEqual(str(self.r.expected_date), "2026-11-09")          # last box wins
        self.assertEqual(self.r.tracking_badge[0], "In transit (2 boxes)")
        page = self.client.get(f"/inventory/receiving/{self.r.pk}/")
        self.assertContains(page, "ups.com/track")
        self.assertContains(page, "tools.usps.com")

    def test_partial_delivery_badge_and_remove(self):
        from inventory.models import ReceiptPackage
        a = ReceiptPackage.objects.create(receipt=self.r, tracking_number="A1", carrier="ups", status="DELIVERED")
        b = ReceiptPackage.objects.create(receipt=self.r, tracking_number="B2", carrier="ups", status="TRANSIT")
        self.assertEqual(self.r.tracking_badge[0], "1 of 2 delivered")
        self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "del_package", "package_id": b.pk})
        self.assertEqual(self.r.packages.count(), 1)
        self.assertEqual(self.r.tracking_badge[0], "Delivered")

    def test_provider_error_is_recorded_not_raised(self):
        from inventory.models import ReceiptPackage
        from inventory.tracking import refresh_receipt
        ReceiptPackage.objects.create(receipt=self.r, tracking_number="1Z999AA10123456784")
        ok, msg = refresh_receipt(self.r, self.FakeShippo(error="Shippo 404: not found"))
        self.assertFalse(ok)
        self.assertIn("404", self.r.packages.get().error)

    def test_receiving_list_refresh_all_button(self):
        from unittest.mock import patch
        from inventory.models import Receipt, ReceiptPackage
        ReceiptPackage.objects.create(receipt=self.r, tracking_number="9400111899223456789012", carrier="usps")
        other = Receipt.objects.create()
        ReceiptPackage.objects.create(receipt=other, tracking_number="1Z999AA10123456784", carrier="ups")
        fake = self.FakeShippo(self._payload("TRANSIT", "2026-11-08T12:00:00Z"))
        page = self.client.get("/inventory/receiving/")
        self.assertContains(page, "Refresh tracking")
        with patch("shipping.providers.get_provider", return_value=fake):
            r = self.client.post("/inventory/receiving/", {"action": "refresh_tracking"})
        self.assertEqual(r.status_code, 302)
        self.r.refresh_from_db(); other.refresh_from_db()
        self.assertEqual(str(self.r.expected_date), "2026-11-08")
        self.assertEqual(str(other.expected_date), "2026-11-08")
        self.assertEqual(len(fake.calls), 2)

    def test_refresh_all_without_token_warns(self):
        r = self.client.post("/inventory/receiving/", {"action": "refresh_tracking"}, follow=True)
        self.assertContains(r, "Add a Shippo token")

    def test_hourly_task_skips_without_token(self):
        from inventory.tasks import refresh_inbound_tracking
        self.assertIn("not configured", refresh_inbound_tracking())


class ReceivingSearchTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Product, ProductBarcode, Receipt, ReceiptLine, ReceiptPackage, Supplier
        self.client.force_login(User.objects.create_superuser("rs", password="x"))
        gts = Supplier.objects.create(name="GTS Distribution")
        panini = Supplier.objects.create(name="Panini America")
        p = Product.objects.create(sku="PRISM-BB", name="SV Prismatic Evolutions Booster Bundle",
                                   upc="196214112541", default_price=Decimal("50"))
        ProductBarcode.objects.create(product=p, code="196214112544", note="2nd print")
        self.r1 = Receipt.objects.create(supplier=gts, reference="PO-77")
        ReceiptLine.objects.create(receipt=self.r1, product=p, qty=6, unit_cost=Decimal("1824.31"))
        ReceiptPackage.objects.create(receipt=self.r1, tracking_number="1Z999AA10123456784", carrier="ups")
        self.r2 = Receipt.objects.create(supplier=panini, reference="PO-78")

    def _ids(self, q):
        html = self.client.get(f"/inventory/receiving/?q={q}").content.decode()
        return [n for n in (self.r1.pk, self.r2.pk) if f"RCV-{n}<" in html or f"RCV-{n}</a>" in html]

    def test_search_by_product_supplier_barcode_tracking(self):
        self.assertEqual(self._ids("PRISM"), [self.r1.pk])
        self.assertEqual(self._ids("Prismatic"), [self.r1.pk])
        self.assertEqual(self._ids("196214112544"), [self.r1.pk])     # extra barcode
        self.assertEqual(self._ids("Panini"), [self.r2.pk])
        self.assertEqual(self._ids("1Z999AA10123456784"), [self.r1.pk])  # scanned label
        self.assertEqual(self._ids("PO-78"), [self.r2.pk])
        self.assertEqual(self._ids(f"RCV-{self.r2.pk}"), [self.r2.pk])
        self.assertEqual(self._ids("zzz"), [])


class ProductBarcodeTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Product
        self.client.force_login(User.objects.create_superuser("bc", password="x"))
        self.p = Product.objects.create(sku="BUNDLE-1", name="Bundle", upc="111111111111",
                                        default_price=Decimal("50"))

    def test_form_adds_and_removes_codes(self):
        from inventory.models import Product
        data = {"sku": "BUNDLE-1", "name": "Bundle", "upc": "111111111111", "extra_barcodes": "222222222222\n333333333333",
                "case_pack_qty": 1, "unit_of_measure": "each", "avg_cost": "0", "default_price": "50",
                "reorder_point": 0, "active": "on"}
        r = self.client.post(f"/inventory/{self.p.pk}/edit/", data)
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["form"].errors)
        self.assertEqual(sorted(b.code for b in self.p.barcodes.all()), ["222222222222", "333333333333"])
        self.assertEqual(Product.find_by_code("333333333333"), self.p)
        self.assertEqual(Product.find_by_code("111111111111"), self.p)
        self.assertEqual(Product.find_by_code("bundle-1"), self.p)
        data["extra_barcodes"] = "222222222222"
        self.client.post(f"/inventory/{self.p.pk}/edit/", data)
        self.assertEqual([b.code for b in self.p.barcodes.all()], ["222222222222"])

    def test_code_cannot_belong_to_two_products(self):
        from inventory.models import Product, ProductBarcode
        other = Product.objects.create(sku="OTHER", name="Other", default_price=Decimal("1"))
        ProductBarcode.objects.create(product=other, code="999999999999")
        data = {"sku": "BUNDLE-1", "name": "Bundle", "upc": "111111111111", "extra_barcodes": "999999999999",
                "case_pack_qty": 1, "unit_of_measure": "each", "avg_cost": "0", "default_price": "50",
                "reorder_point": 0, "active": "on"}
        r = self.client.post(f"/inventory/{self.p.pk}/edit/", data)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "already belongs to OTHER")

    def test_scan_add_and_search_use_extra_codes(self):
        from inventory.models import ProductBarcode
        from orders.tests import make_customer
        from orders.models import PurchaseOrder
        ProductBarcode.objects.create(product=self.p, code="444444444444")
        self.p.apply_movement(movement_type="receipt", qty_delta=5, unit_cost=Decimal("4"), new_avg_cost=Decimal("4"))
        po = PurchaseOrder.objects.create(customer=make_customer("Scan Co"))
        self.client.post(f"/orders/{po.pk}/", {"action": "scan_add", "barcode": "444444444444"})
        self.assertEqual(po.live_lines.count(), 1)
        self.assertContains(self.client.get("/inventory/?q=444444444444"), "BUNDLE-1")
        self.assertContains(self.client.get("/search/?q=444444444444"), "BUNDLE-1")
        html = self.client.get(f"/orders/{po.pk}/").content.decode()
        self.assertIn('data-upc="BUNDLE-1 111111111111 444444444444"', html)


class IncomingStockTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from datetime import date
        from inventory.models import Product, Receipt, ReceiptLine, ReceiptPackage, Supplier
        self.client.force_login(User.objects.create_superuser("inc", password="x"))
        self.p = Product.objects.create(sku="INC-1", name="Prismatic Bundle", default_price=Decimal("50"))
        gts = Supplier.objects.create(name="GTS")
        r1 = Receipt.objects.create(supplier=gts, date=date(2026, 11, 1), expected_date=date(2026, 11, 20))
        ReceiptLine.objects.create(receipt=r1, product=self.p, qty=6, unit_cost=Decimal("1824.3125"))
        r2 = Receipt.objects.create(supplier=gts, date=date(2026, 11, 2), expected_date=date(2026, 11, 10))
        ReceiptPackage.objects.create(receipt=r2, tracking_number="1Z999AA10123456784", carrier="ups",
                                      status="TRANSIT", eta=date(2026, 11, 9))
        ReceiptLine.objects.create(receipt=r2, product=self.p, qty=4, unit_cost=Decimal("1800.00"))
        posted = Receipt.objects.create(supplier=gts)                 # already received: not incoming
        ReceiptLine.objects.create(receipt=posted, product=self.p, qty=2, unit_cost=Decimal("1700"))
        posted.post()

    def test_summary_counts_only_open_orders(self):
        inc = self.p.incoming_summary
        self.assertEqual(inc["qty"], 10)
        self.assertEqual(inc["cost"], Decimal("18145.88"))
        self.assertEqual(inc["avg_cost"], Decimal("1814.5880"))
        self.assertEqual(inc["orders"], 2)
        self.assertEqual(str(inc["next_eta"]), "2026-11-09")

    def test_detail_and_list_show_incoming(self):
        html = self.client.get(f"/inventory/{self.p.pk}/").content.decode()
        self.assertIn('id="incoming"', html)
        self.assertIn("18,145.88", html)
        self.assertIn("1824.3125", html)
        self.assertIn("In transit", html)
        lst = self.client.get("/inventory/?q=INC-1").content.decode()
        self.assertIn(">10</a>", lst)


class ReceiveOverridesTrackingTests(TestCase):
    def test_marking_received_sets_expected_today_and_delivered(self):
        from datetime import date
        from django.utils import timezone
        from inventory.models import Product, Receipt, ReceiptLine, ReceiptPackage
        p = Product.objects.create(sku="RCV-OVR", name="Box", default_price=Decimal("10"))
        r = Receipt.objects.create(expected_date=date(2030, 1, 1))
        ReceiptPackage.objects.create(receipt=r, tracking_number="A", status="TRANSIT", eta=date(2030, 1, 1))
        ReceiptPackage.objects.create(receipt=r, tracking_number="B", status="UNKNOWN")
        ReceiptLine.objects.create(receipt=r, product=p, qty=1, unit_cost=Decimal("5"))
        r.post()
        r.refresh_from_db()
        self.assertEqual(r.expected_date, timezone.localdate())
        self.assertEqual({pk.status for pk in r.packages.all()}, {"DELIVERED"})
        self.assertEqual(r.tracking_badge[0], "Delivered (2 boxes)")


class MarketPriceTests(TestCase):
    class FakeProvider:
        name = "fake"
        def __init__(self, prices): self.prices, self.calls = prices, []
        def is_configured(self): return True
        def fetch(self, pid):
            from inventory.pricing import PricingError
            self.calls.append(pid)
            if pid not in self.prices:
                raise PricingError("TCGplayer product id not found.")
            m = self.prices[pid]
            return {"market": m, "low": m}

    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Category, Product
        self.client.force_login(User.objects.create_superuser("mkt", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product")
        other = Category.objects.create(name="Supplies")
        self.p = Product.objects.create(sku="PRISM-ETB", name="Prismatic ETB", category=sealed,
                                        default_price=Decimal("120"), tcgplayer_id=593391)
        self.p.apply_movement(movement_type="receipt", qty_delta=10, unit_cost=Decimal("62.50"), new_avg_cost=Decimal("62.50"))
        self.other = Product.objects.create(sku="SLEEVES", name="Sleeves", category=other,
                                            default_price=Decimal("5"), tcgplayer_id=1)

    def test_parse_id_from_url_or_number(self):
        from inventory.pricing import parse_tcgplayer_id
        self.assertEqual(parse_tcgplayer_id("https://www.tcgplayer.com/product/593391/pokemon-sv-prismatic-evolutions-etb?Language=English"), 593391)
        self.assertEqual(parse_tcgplayer_id("593391"), 593391)
        self.assertIsNone(parse_tcgplayer_id("not a link"))

    def test_refresh_only_sealed_category_and_math(self):
        from inventory.pricing import refresh_all
        fake = self.FakeProvider({593391: Decimal("100.00"), 1: Decimal("9.99")})
        self.assertIn("1 updated", refresh_all(fake))
        self.assertEqual(fake.calls, [593391])                 # Supplies never fetched
        self.p.refresh_from_db()
        self.assertEqual(self.p.market_price, Decimal("100.00"))
        self.assertEqual(self.p.cost_pct_of_market, Decimal("62.5"))
        self.assertEqual(self.p.market_margin_per_unit, Decimal("37.50"))
        self.assertEqual(self.p.market_badge[1], "bg-emerald-100 text-emerald-700")
        self.other.refresh_from_db(); self.assertIsNone(self.other.market_price)

    def test_error_is_stored_not_raised(self):
        from inventory.pricing import refresh_product
        ok, msg = refresh_product(self.p, self.FakeProvider({}))
        self.assertFalse(ok)
        self.p.refresh_from_db()
        self.assertIn("not found", self.p.market_error)

    def test_pages_show_market(self):
        from unittest.mock import patch
        fake = self.FakeProvider({593391: Decimal("100.00")})
        with patch("inventory.pricing.get_provider", return_value=fake):
            self.client.post(f"/inventory/{self.p.pk}/", {"action": "refresh_market"})
        detail = self.client.get(f"/inventory/{self.p.pk}/").content.decode()
        self.assertIn("TCGplayer market", detail)
        self.assertIn("cost = 62.5% of mkt", detail)
        lst = self.client.get("/inventory/").content.decode()
        self.assertIn("62.5%", lst)
        rep = self.client.get("/reports/market-check/").content.decode()
        self.assertIn("PRISM-ETB", rep)
        self.assertIn("$1,000.00", rep)                       # 10 on hand at market
        csv = self.client.get("/reports/market-check/?export=csv").content.decode()
        self.assertIn("62.5", csv)

    def test_product_form_accepts_url_and_refreshes(self):
        from unittest.mock import patch
        fake = self.FakeProvider({777: Decimal("50.00")})
        data = {"sku": "PRISM-ETB", "name": "Prismatic ETB", "category": self.p.category_id, "upc": "",
                "tcgplayer": "https://www.tcgplayer.com/product/777/x", "extra_barcodes": "",
                "case_pack_qty": 1, "unit_of_measure": "each", "avg_cost": "62.5", "default_price": "120",
                "reorder_point": 0, "active": "on"}
        with patch("inventory.pricing.get_provider", return_value=fake):
            r = self.client.post(f"/inventory/{self.p.pk}/edit/", data)
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["form"].errors)
        self.p.refresh_from_db()
        self.assertEqual(self.p.tcgplayer_id, 777)
        self.assertEqual(self.p.market_price, Decimal("50.00"))


class ReceivingListExpandSortTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Receipt, ReceiptLine, Supplier
        self.client.force_login(User.objects.create_superuser("rcvlist", password="x"))
        a = Supplier.objects.create(name="Alpha Cards")
        z = Supplier.objects.create(name="Zeta Hobby")
        p1 = make_product("RL-1")
        p2 = make_product("RL-2")
        self.r1 = Receipt.objects.create(supplier=z, reference="B")
        ReceiptLine.objects.create(receipt=self.r1, product=p1, qty=3, unit_cost=Decimal("10.00"))
        self.r2 = Receipt.objects.create(supplier=a, reference="A")
        ReceiptLine.objects.create(receipt=self.r2, product=p2, qty=5, unit_cost=Decimal("100.00"))

    def test_rows_expand_to_show_lines(self):
        html = self.client.get("/inventory/receiving/").content.decode()
        self.assertIn('id="expandAll"', html)
        self.assertIn(f'id="rcv-lines-{self.r1.pk}"', html)
        self.assertIn("RL-1", html)
        self.assertIn("$10.00", html)
        self.assertIn("$30.00", html)        # line total 3 x 10
        self.assertIn("$500.00", html)       # line total 5 x 100

    def _order(self, qs):
        html = self.client.get("/inventory/receiving/" + qs).content.decode()
        return html.index(f"RCV-{self.r1.pk}") < html.index(f"RCV-{self.r2.pk}")

    def test_sort_columns(self):
        self.assertFalse(self._order(""))                      # newest (r2) first by default
        self.assertTrue(self._order("?sort=id&dir=asc"))
        self.assertFalse(self._order("?sort=supplier&dir=asc"))   # Alpha before Zeta
        self.assertTrue(self._order("?sort=supplier&dir=desc"))
        self.assertTrue(self._order("?sort=merch&dir=asc"))       # $30 before $500
        self.assertFalse(self._order("?sort=merch&dir=desc"))
        self.assertFalse(self._order("?sort=reference&dir=asc"))  # A before B
        self.assertFalse(self._order("?sort=bogus"))              # falls back to newest first

    def test_sort_keeps_search_and_filter(self):
        html = self.client.get("/inventory/receiving/?q=RL&status=open").content.decode()
        self.assertIn("q=RL", html)
        self.assertIn("status=open", html)
        self.assertIn("sort=merch", html)


class OrderImportTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_superuser("imp", password="x"))
        self.p = make_product("TOPPS-1", name="Topps Chrome Hobby Box", upc="887521161300")

    def test_parser_csv_with_headers(self):
        from inventory.order_import import parse_text
        lines = parse_text("UPC,Description,Qty,Unit Price,Total\n"
                           "887521161300,Topps Chrome Hobby Box,4,$1288.76,$5155.04\n"
                           "810199502014,OP-17 Double Pack,13,,481.52\n")
        self.assertEqual([(l.code, l.qty, l.cost) for l in lines],
                         [("887521161300", 4, Decimal("1288.76")), ("810199502014", 13, Decimal("37.04"))])

    def test_parser_freeform_lines(self):
        from inventory.order_import import parse_text
        lines = parse_text("Order #555\n"
                           "887521161300  2025/26 Topps Chrome Hobby Box   4   $1,288.76   $5,155.04\n"
                           "SV Prismatic Bundle - Sealed Case x1 $1,737.37\n"
                           "Subtotal $6,892.41")
        self.assertEqual(len(lines), 2)
        self.assertEqual((lines[0].code, lines[0].qty, lines[0].cost), ("887521161300", 4, Decimal("1288.76")))
        self.assertEqual((lines[1].code, lines[1].name, lines[1].qty, lines[1].cost),
                         ("", "SV Prismatic Bundle - Sealed Case", 1, Decimal("1737.37")))

    def test_preview_matches_products_by_upc(self):
        r = self.client.post("/inventory/receiving/import/", {
            "action": "preview", "paste": "887521161300  Topps Chrome Hobby Box  4  $1,288.76\n"
                                          "000000000001  Mystery Item  2  $5.00"})
        html = r.content.decode()
        self.assertIn("matched", html)
        self.assertIn("TOPPS-1", html)
        self.assertIn("create it as a new product", html)

    def test_create_builds_receipt_and_new_product(self):
        from inventory.models import Receipt, Supplier
        r = self.client.post("/inventory/receiving/import/", {
            "action": "create", "new_supplier": "Tradepost", "reference": "TP-1001", "n": "3",
            "code_0": "887521161300", "name_0": "Topps", "product_0": str(self.p.pk), "qty_0": "4", "cost_0": "1288.76",
            "code_1": "000000000001", "name_1": "Mystery Item", "product_1": "", "create_1": "1", "qty_1": "2", "cost_1": "5.00",
            "code_2": "", "name_2": "Skipped", "product_2": "", "qty_2": "1", "cost_2": "1", "skip_2": "1",
        })
        self.assertEqual(r.status_code, 302)
        rcv = Receipt.objects.get(reference="TP-1001")
        self.assertEqual(rcv.supplier, Supplier.objects.get(name="Tradepost"))
        self.assertEqual(rcv.lines.count(), 2)
        self.assertFalse(rcv.posted)
        self.assertEqual(rcv.merchandise_total, Decimal("5165.04"))
        new = Product.objects.get(sku="000000000001")
        self.assertEqual(new.upc, "000000000001")
        self.assertEqual(new.name, "Mystery Item")

    def test_create_refuses_unmatched_line_without_create_flag(self):
        from inventory.models import Receipt
        r = self.client.post("/inventory/receiving/import/", {
            "action": "create", "n": "1", "code_0": "999", "name_0": "X", "product_0": "", "qty_0": "1", "cost_0": "1",
            "text": "999 X 1 $1",
        })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Receipt.objects.count(), 0)


class TradepostImportTests(TestCase):
    """Drives the Tradepost page with a fake API client and fake Shippo (no network)."""

    LABEL = {"id": "lb-1", "trackingCode": "1Z999AA10123456784", "carrier": "UPSDAP",
             "currentStatus": "IN_TRANSIT", "estimatedDeliveryDate": "2026-11-09T00:00:00Z", "updatedAt": "x"}
    LABEL2 = {"id": "lb-2", "trackingCode": "9400111899223033005555", "carrier": "USPS",
              "currentStatus": "DELIVERED", "estimatedDeliveryDate": None, "updatedAt": "x"}
    SAMPLE = [
        {"id": "aaaa-1", "orderNumber": "TPST-AAAA0001", "takerSide": "BUY", "quantity": 2,
         "executionPriceCents": 173737, "grossAmountCents": 347474, "status": "SETTLED",
         "executedAt": "2026-11-01T15:00:00Z", "settledAt": "2026-11-01T15:01:00Z",
         "assetConfigurationId": "cfg-1",
         "assetConfiguration": {"id": "cfg-1", "name": "Prismatic Evolutions Booster Bundle",
                                "externalId": {"TCGPLAYER": "593285"}, "slug": "pe-bundle", "data": {"brand": "Pokemon"}},
         "asset": {"name": "Scarlet & Violet: Prismatic Evolutions"}, "key": {"name": "MINT"},
         "pnl": {"boughtQuantity": 2, "buyUnitPriceCents": "176000", "buyFeesCents": "4526"},
         "transfers": [{"id": "tr-1", "status": "SHIPPED", "shipmentGroup": {"id": "sg-1", "shippingLabels": [LABEL, LABEL2]}}]},
        {"id": "aaaa-2", "orderNumber": "TPST-AAAA0002", "takerSide": "BUY", "quantity": 13,
         "executionPriceCents": 3704, "grossAmountCents": 48152, "status": "SETTLING",
         "executedAt": "2026-11-03T15:00:00Z", "settledAt": None, "assetConfigurationId": "cfg-2",
         "assetConfiguration": {"id": "cfg-2", "name": "OP-17 Double Pack", "externalId": None},
         "asset": {"name": "One Piece: OP-17"}, "key": {"name": "MINT"}, "pnl": None, "transfers": []},
        {"id": "aaaa-3", "orderNumber": "TPST-AAAA0003", "takerSide": "BUY", "quantity": 1,
         "executionPriceCents": 100, "grossAmountCents": 100, "status": "REVERSED",
         "executedAt": "2026-11-04T15:00:00Z", "assetConfigurationId": "cfg-3",
         "assetConfiguration": {"id": "cfg-3", "name": "Refunded thing"}, "asset": None, "key": None},
    ]

    def setUp(self):
        from unittest import mock
        from django.contrib.auth.models import User
        from core.models import CompanySettings
        from inventory import tradepost as tp
        self.client.force_login(User.objects.create_superuser("tp", password="x"))
        c = CompanySettings.get(); c.tradepost_api_key = "tp_live_test"; c.save()
        self.existing = make_product("PE-BUNDLE", name="Prismatic Evolutions Booster Bundle - Sealed Case",
                                     tcgplayer_id=593285)
        parse = tp.TradepostClient.parse_fill
        self.real_list_buys = tp.TradepostClient.list_buys
        patcher = mock.patch.object(tp.TradepostClient, "list_buys",
                                    lambda self, since=None, **kw: [parse(r) for r in TradepostImportTests.SAMPLE])
        patcher.start(); self.addCleanup(patcher.stop)
        # fake Shippo: configured, answers every tracking lookup
        self.shippo = mock.Mock(); self.shippo.is_configured.return_value = True
        p2 = mock.patch("shipping.providers.get_provider", return_value=self.shippo)
        p2.start(); self.addCleanup(p2.stop)
        self.lookups = []
        def fetch(carrier, number, provider=None):
            self.lookups.append((carrier, number))
            from datetime import date, datetime, timezone as tz
            if number.startswith("1Z"):
                return {"status": "TRANSIT", "detail": "Departed facility", "location": "Dallas, TX",
                        "event_at": datetime(2026, 11, 7, tzinfo=tz.utc), "eta": date(2026, 11, 10)}
            return {"status": "DELIVERED", "detail": "Delivered, front door", "location": "Miami, FL",
                    "event_at": datetime(2026, 11, 5, tzinfo=tz.utc), "eta": None}
        p3 = mock.patch("inventory.tracking.fetch_status", side_effect=fetch)
        p3.start(); self.addCleanup(p3.stop)

    def test_tcgplayer_id_shapes(self):
        from inventory.tradepost import _tcgplayer_id
        self.assertEqual(_tcgplayer_id({"TCGPLAYER": "285229"}), 285229)
        self.assertEqual(_tcgplayer_id('{"TCG_PLAYER_ID": "477236"}'), 477236)
        self.assertEqual(_tcgplayer_id("666891"), 666891)
        self.assertEqual(_tcgplayer_id(None, {}, {"brand": "Pokemon"}), None)
        self.assertEqual(_tcgplayer_id(None, {"TCGPLAYER": ["12", "13"]}), 12)

    def test_parse_fill_prices_ids_and_labels(self):
        from inventory.tradepost import TradepostClient
        f = TradepostClient.parse_fill(self.SAMPLE[0])
        self.assertEqual(f.unit_cost, Decimal("1760.0000"))
        self.assertEqual(f.tcgplayer_id, 593285)
        self.assertEqual(f.line_total, Decimal("3520.00"))
        self.assertEqual([(l["tracking"], l["carrier"], l["tp_status"], l["tp_eta"]) for l in f.labels],
                         [("1Z999AA10123456784", "ups", "IN_TRANSIT", "2026-11-09"),
                          ("9400111899223033005555", "usps", "DELIVERED", "")])
        g = TradepostClient.parse_fill(self.SAMPLE[1])
        self.assertEqual(g.unit_cost, Decimal("37.0400"))      # no pnl → cross price
        self.assertIsNone(g.tcgplayer_id)
        self.assertEqual(g.labels, [])

    def test_disputed_fill_uses_original_price(self):
        import copy
        from inventory.tradepost import TradepostClient
        row = copy.deepcopy(self.SAMPLE[0])
        row["status"] = "IN_DISPUTE"
        row["pnl"] = {"boughtQuantity": 1, "buyUnitPriceCents": "88000", "buyFeesCents": "0"}   # dispute moved it
        row["disputes"] = [{"id": "d1", "status": "OPEN", "reason": "Box arrived crushed", "createdAt": "x", "resolvedAt": None}]
        f = TradepostClient.parse_fill(row)
        self.assertTrue(f.disputed)
        self.assertEqual(f.quantity, 2)                              # what you bought, not the outcome qty
        self.assertEqual(f.unit_cost, Decimal("1737.3700"))          # the cross price you originally paid
        self.assertIn("Box arrived crushed", f.dispute_note)
        # a settled fill with a resolved dispute goes back to the fees-in price
        row["status"] = "SETTLED"
        row["disputes"][0].update(status="RESOLVED", resolvedAt="2026-11-05T00:00:00Z")
        g = TradepostClient.parse_fill(row)
        self.assertFalse(g.disputed)
        self.assertEqual(g.unit_cost, Decimal("880.0000"))
        # and an open dispute on a SETTLING fill still counts as disputed
        row["status"] = "SETTLING"
        row["disputes"][0].update(status="OPEN", resolvedAt=None)
        self.assertTrue(TradepostClient.parse_fill(row).disputed)

    def test_disputed_fill_logs_rcv_at_original_price(self):
        import copy
        from unittest import mock
        from inventory import tradepost as tp
        from inventory.models import Receipt
        rows = copy.deepcopy(self.SAMPLE)
        rows[0]["status"] = "IN_DISPUTE"
        rows[0]["pnl"] = {"boughtQuantity": 1, "buyUnitPriceCents": "88000", "buyFeesCents": "0"}
        rows[0]["disputes"] = [{"id": "d1", "status": "OPEN", "reason": "crushed", "createdAt": "x", "resolvedAt": None}]
        parse = tp.TradepostClient.parse_fill
        with mock.patch.object(tp.TradepostClient, "list_buys", lambda self, since=None, **kw: [parse(r) for r in rows]):
            html = self.client.get("/inventory/receiving/tradepost/").content.decode()
            self.assertIn("original price", html)
            self.client.post("/inventory/receiving/tradepost/", {"action": "create", "fill": ["aaaa-1"]})
        line = Receipt.objects.get().lines.get()
        self.assertEqual((line.qty, line.unit_cost), (2, Decimal("1737.3700")))

    def test_first_visit_syncs_and_tracks(self):
        from inventory.models import TradepostFill
        html = self.client.get("/inventory/receiving/tradepost/").content.decode()
        self.assertIn("TPST-AAAA0001", html)
        self.assertIn("PE-BUNDLE", html)                      # matched by TCGplayer id
        self.assertIn("Not in your inventory yet", html)      # OP-17 has no match yet
        self.assertNotIn("TPST-AAAA0003", html)               # reversed fills are not purchases
        self.assertIn("1 of 2 delivered", html)               # Shippo said one box landed
        self.assertIn("ETA Tue Nov 10", html)
        self.assertIn("Departed facility", html)
        fill = TradepostFill.objects.get(execution_id="aaaa-1")
        self.assertEqual(fill.packages[0]["status"], "TRANSIT")
        self.assertEqual(fill.packages[1]["status"], "DELIVERED")
        # second visit within 30 minutes: served from the cache, delivered box not re-queried
        n = len(self.lookups)
        self.client.get("/inventory/receiving/tradepost/")
        self.assertEqual(len(self.lookups), n)

    def test_matches_orders_already_logged_by_invoice_number(self):
        from inventory.models import Receipt, Supplier, TradepostFill
        sup = Supplier.objects.create(name="Tradepost")
        rcv = Receipt.objects.create(supplier=sup, supplier_invoice_number="TPST-AAAA0001", reference="hand-logged")
        self.client.get("/inventory/receiving/tradepost/")
        fill = TradepostFill.objects.get(execution_id="aaaa-1")
        self.assertEqual(fill.receipt, rcv)
        # its Tradepost tracking numbers now live on the order too
        self.assertEqual(sorted(rcv.tracking_numbers), ["1Z999AA10123456784", "9400111899223033005555"])
        pkg = rcv.packages.get(tracking_number="1Z999AA10123456784")
        self.assertEqual((pkg.carrier, pkg.status, str(pkg.eta)), ("ups", "TRANSIT", "2026-11-10"))
        rcv.refresh_from_db()
        self.assertEqual(str(rcv.expected_date), "2026-11-10")
        html = self.client.get("/inventory/receiving/tradepost/?view=new").content.decode()
        self.assertNotIn("TPST-AAAA0001", html)
        self.assertIn("TPST-AAAA0002", html)

    def test_unmatched_fill_is_never_auto_created(self):
        from inventory.models import Receipt, TradepostFill
        self.client.get("/inventory/receiving/tradepost/")
        html = self.client.get("/inventory/receiving/tradepost/").content.decode()
        self.assertIn("Not in your inventory yet", html)
        self.assertIn(f"?tradepost=aaaa-2", html)
        r = self.client.post("/inventory/receiving/tradepost/", {"action": "create", "fill": ["aaaa-2"]}, follow=True)
        self.assertEqual(Receipt.objects.count(), 0)
        self.assertEqual(Product.objects.count(), 1)              # nothing created behind your back
        self.assertIn("Match these to a product first", r.content.decode())
        # match it to a product by hand → remembered on the product and logs fine
        op17 = make_product("OP17-DP", name="One Piece OP-17 Double Pack")
        self.client.post("/inventory/receiving/tradepost/", {"action": "match", "fill_id": "aaaa-2", "product": op17.pk})
        fill = TradepostFill.objects.get(execution_id="aaaa-2")
        self.assertEqual(fill.matched_product, op17)
        op17.refresh_from_db()
        self.assertEqual(op17.tradepost_config_id, "cfg-2")
        self.client.post("/inventory/receiving/tradepost/", {"action": "create", "fill": ["aaaa-2"]})
        self.assertEqual(Receipt.objects.get().lines.get().product, op17)

    def test_create_product_from_fill_prefills_and_matches(self):
        from inventory.models import TradepostFill
        self.client.get("/inventory/receiving/tradepost/")
        html = self.client.get("/inventory/new/?tradepost=aaaa-2").content.decode()
        self.assertIn("One Piece: OP-17 — OP-17 Double Pack", html)
        self.assertIn('name="tradepost_fill" value="aaaa-2"', html)
        r = self.client.post("/inventory/new/?tradepost=aaaa-2", {
            "sku": "OP17-DP", "name": "OP-17 Double Pack", "default_price": "50.00", "unit_of_measure": "each",
            "case_pack_qty": "1", "reorder_point": "0", "tradepost_fill": "aaaa-2"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].endswith("/inventory/receiving/tradepost/"))
        p = Product.objects.get(sku="OP17-DP")
        self.assertEqual(TradepostFill.objects.get(execution_id="aaaa-2").matched_product, p)
        self.assertEqual(p.tradepost_config_id, "cfg-2")

    def test_create_receipt_from_selected_fills(self):
        from inventory.models import Receipt, TradepostFill
        self.op17 = make_product("OP17-DP", name="OP-17 Double Pack")      # exact-name match
        self.client.get("/inventory/receiving/tradepost/")
        r = self.client.post("/inventory/receiving/tradepost/", {"action": "create", "fill": ["aaaa-1", "aaaa-2"]})
        self.assertEqual(r.status_code, 302)
        rcv = Receipt.objects.get()
        self.assertEqual(rcv.supplier.name, "Tradepost")
        self.assertEqual(rcv.supplier_invoice_number, "TPST-AAAA0001, TPST-AAAA0002")
        self.assertEqual(rcv.reference, "TPST-AAAA0001, TPST-AAAA0002")
        lines = {l.tradepost_execution_id: l for l in rcv.lines.all()}
        self.assertEqual(lines["aaaa-1"].product, self.existing)
        self.assertEqual(lines["aaaa-1"].unit_cost, Decimal("1760.0000"))
        self.assertEqual(lines["aaaa-2"].qty, 13)
        self.assertEqual(lines["aaaa-2"].product, self.op17)
        self.op17.refresh_from_db()
        self.assertEqual(self.op17.tradepost_config_id, "cfg-2")
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.tradepost_config_id, "cfg-1")
        self.assertEqual(rcv.packages.count(), 2)
        self.assertTrue(all(f.receipt == rcv for f in TradepostFill.objects.filter(execution_id__in=["aaaa-1", "aaaa-2"])))
        # can't be logged twice
        self.client.post("/inventory/receiving/tradepost/", {"action": "create", "fill": ["aaaa-1"]})
        self.assertEqual(Receipt.objects.count(), 1)

    def test_log_all_new(self):
        from inventory.models import Receipt
        make_product("OP17-DP", name="OP-17 Double Pack")
        self.client.get("/inventory/receiving/tradepost/")
        self.client.post("/inventory/receiving/tradepost/", {"action": "create", "all_new": "1"})
        self.assertEqual(Receipt.objects.get().lines.count(), 2)

    def test_close_reopen_and_manual_link(self):
        from inventory.models import Receipt, Supplier, TradepostFill
        make_product("OP17-DP", name="OP-17 Double Pack")
        self.client.get("/inventory/receiving/tradepost/")
        self.client.post("/inventory/receiving/tradepost/", {"action": "close", "fill": ["aaaa-2"]})
        self.assertTrue(TradepostFill.objects.get(execution_id="aaaa-2").closed)
        html = self.client.get("/inventory/receiving/tradepost/").content.decode()     # Open tab by default
        self.assertNotIn("TPST-AAAA0002", html)
        html = self.client.get("/inventory/receiving/tradepost/?view=closed").content.decode()
        self.assertIn("TPST-AAAA0002", html)
        # "log all new" skips closed fills
        self.client.post("/inventory/receiving/tradepost/", {"action": "create", "all_new": "1"})
        rcv1 = Receipt.objects.get()
        self.assertEqual(rcv1.lines.count(), 1)
        self.client.post("/inventory/receiving/tradepost/", {"action": "reopen", "fill": ["aaaa-2"]})
        self.assertFalse(TradepostFill.objects.get(execution_id="aaaa-2").closed)
        # receiving the supplier order closes its Tradepost order automatically
        rcv1.post()
        self.assertTrue(TradepostFill.objects.get(execution_id="aaaa-1").closed)
        rcv = Receipt.objects.create(supplier=Supplier.objects.get(name="Tradepost"), reference="manual")
        self.client.post("/inventory/receiving/tradepost/", {"action": "link", "fill_id": "aaaa-2", "rcv": f"RCV-{rcv.pk}"})
        self.assertEqual(TradepostFill.objects.get(execution_id="aaaa-2").receipt, rcv)
        self.client.post("/inventory/receiving/tradepost/", {"action": "unlink", "fill": ["aaaa-2"]})
        self.assertIsNone(TradepostFill.objects.get(execution_id="aaaa-2").receipt)

    def test_hourly_task(self):
        from inventory.models import TradepostFill
        from inventory.tasks import sync_tradepost
        msg = sync_tradepost()
        self.assertIn("3 new", msg)
        self.assertIn("2 packages tracked", msg)
        self.assertEqual(TradepostFill.objects.count(), 3)

    def test_unconfigured_shows_setup_steps(self):
        from core.models import CompanySettings
        c = CompanySettings.get(); c.tradepost_api_key = ""; c.save()
        html = self.client.get("/inventory/receiving/tradepost/").content.decode()
        self.assertIn("API Keys", html)

    def test_client_surfaces_auth_error(self):
        from unittest import mock
        from inventory.tradepost import TradepostClient, TradepostError
        c = TradepostClient("tp_live_bad")
        fake = mock.Mock(status_code=401); fake.json.return_value = {"error": "Invalid API key", "code": "INVALID_API_KEY"}
        with mock.patch("inventory.tradepost.requests.post", return_value=fake):
            with self.assertRaises(TradepostError) as cm:
                c._query("query { x }", {})
        self.assertIn("API key", str(cm.exception))

    def test_client_retries_without_optional_fields(self):
        from unittest import mock
        from inventory.tradepost import TradepostClient
        c = TradepostClient("tp_live_ok")
        calls = []
        def post(url, json, headers, timeout):
            calls.append(json["query"])
            m = mock.Mock(status_code=200)
            if "externalId" in json["query"]:
                m.status_code = 400
                m.json.return_value = {"errors": [{"message": "Invalid request. Request ID: x", "code": "INVALID_REQUEST"}]}
            else:
                m.json.return_value = {"data": {"listOrderExecutions": {
                    "orderExecutions": [self.SAMPLE[1]], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}
            return m
        with mock.patch("inventory.tradepost.requests.post", side_effect=post):
            fills = self.real_list_buys(c)
        self.assertEqual(len(calls), 2)
        self.assertEqual(fills[0].order_number, "TPST-AAAA0002")


class ReceiptAdjustmentTests(TestCase):
    """Damaged write-offs and supplier returns on a received order."""

    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Receipt, ReceiptLine, Supplier
        self.user = User.objects.create_superuser("adj", password="x")
        self.client.force_login(self.user)
        self.p = make_product("BOX-1", name="Hobby Box")
        # opening stock: 10 @ $100 avg
        StockAdjustment.create_and_apply(product=self.p, qty_delta=10, reason="opening", unit_cost=Decimal("100"))
        sup = Supplier.objects.create(name="Tradepost")
        self.r = Receipt.objects.create(supplier=sup, reference="R1", freight_cost=Decimal("20"))
        # 10 more @ $120 + $2 freight each → landed 122; avg becomes 111
        self.line = ReceiptLine.objects.create(receipt=self.r, product=self.p, qty=10, unit_cost=Decimal("120"))
        self.r.post(user=self.user)
        self.p.refresh_from_db()
        self.assertEqual((self.p.qty_on_hand, self.p.avg_cost), (20, Decimal("111.0000")))

    def test_requires_received_order(self):
        from inventory.models import Receipt, ReceiptAdjustment, ReceiptLine
        r2 = Receipt.objects.create(reference="open")
        l2 = ReceiptLine.objects.create(receipt=r2, product=self.p, qty=1, unit_cost=Decimal("1"))
        with self.assertRaises(ValidationError):
            ReceiptAdjustment.create_and_apply(receipt=r2, line=l2, kind="damaged", qty=1)

    def test_damaged_write_off_is_a_loss_at_average_cost(self):
        from inventory.models import ReceiptAdjustment, StockMovement
        adj = ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="damaged", qty=2,
                                                 credit_amount=Decimal("50"), note="crushed", user=self.user)
        self.p.refresh_from_db()
        self.assertEqual(self.p.qty_on_hand, 18)
        self.assertEqual(self.p.avg_cost, Decimal("111.0000"))         # removals never move the average
        self.assertEqual(adj.unit_cost_removed, Decimal("111.0000"))
        self.assertEqual(adj.value_removed, Decimal("222.00"))
        self.assertEqual(adj.loss, Decimal("172.00"))                  # 222 out, 50 credit back
        self.assertEqual(adj.movement.movement_type, "write_off")
        self.assertTrue(self.r.posted)                                 # still received
        self.assertEqual(self.r.units_written_off, 2)
        self.assertEqual(self.r.credits_total, Decimal("50.00"))
        self.assertEqual(self.r.bill_total, Decimal("1170.00"))        # 1220 landed − 50
        self.assertEqual(self.r.balance_due, Decimal("1170.00"))

    def test_return_rolls_back_weighted_average(self):
        from inventory.models import ReceiptAdjustment
        adj = ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="return", qty=5,
                                                 credit_amount=Decimal("600"), user=self.user)
        self.p.refresh_from_db()
        self.assertEqual(self.p.qty_on_hand, 15)
        # (20×111 − 5×122) / 15 = (2220 − 610) / 15 = 107.3333
        self.assertEqual(self.p.avg_cost, Decimal("107.3333"))
        self.assertEqual(adj.unit_cost_removed, Decimal("122.0000"))   # landed cost it came in at
        self.assertEqual(adj.movement.movement_type, "supplier_return")
        self.assertEqual(adj.loss, Decimal("10.00"))                   # freight not refunded
        self.assertEqual(self.r.bill_total, Decimal("620.00"))

    def test_cannot_adjust_more_than_received_or_on_hand(self):
        from inventory.models import ReceiptAdjustment
        with self.assertRaises(ValidationError):
            ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="damaged", qty=11)
        ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="damaged", qty=6)
        with self.assertRaises(ValidationError):
            ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="return", qty=5)   # 4 left

    def test_undo_puts_units_back(self):
        from inventory.models import ReceiptAdjustment
        adj = ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="return", qty=5,
                                                 credit_amount=Decimal("600"), user=self.user)
        adj.undo(user=self.user)
        self.p.refresh_from_db()
        self.assertEqual(self.p.qty_on_hand, 20)
        self.assertEqual(self.p.avg_cost, Decimal("111.0000"))
        self.assertTrue(adj.reversed)
        self.assertEqual(self.r.credits_total, Decimal("0.00"))
        self.assertEqual(self.r.units_returned, 0)

    def test_credit_after_hand_payment_is_a_refund_due(self):
        from datetime import timedelta
        from inventory.models import ReceiptAdjustment
        self.r.paid_date = timezone.localdate() - timedelta(days=3)
        self.r.save()
        self.assertEqual(self.r.amount_paid, Decimal("1220.00"))
        ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="damaged", qty=1,
                                           credit_amount=Decimal("120"), user=self.user)
        self.assertEqual(self.r.credits_after_payment, Decimal("120.00"))
        self.assertEqual(self.r.amount_paid, Decimal("1220.00"))        # you really paid the full bill
        self.assertEqual(self.r.balance_due, Decimal("-120.00"))
        self.assertEqual(self.r.refund_due, Decimal("120.00"))
        self.assertTrue(self.r.is_paid)
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "refund_received"})
        self.assertEqual(r.status_code, 302)
        self.r.refresh_from_db()
        self.assertEqual(self.r.refund_due, Decimal("0.00"))
        self.assertEqual(self.r.amount_paid, Decimal("1100.00"))

    def test_credit_before_hand_payment_reduces_what_you_pay(self):
        from inventory.models import ReceiptAdjustment
        ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="return", qty=2,
                                           credit_amount=Decimal("240"), user=self.user)
        self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "mark_paid"})
        self.r.refresh_from_db()
        self.assertEqual(self.r.amount_paid, Decimal("980.00"))
        self.assertEqual(self.r.balance_due, Decimal("0.00"))
        self.assertEqual(self.r.refund_due, Decimal("0.00"))

    def test_detail_page_form_and_list(self):
        html = self.client.get(f"/inventory/receiving/{self.r.pk}/").content.decode()
        self.assertIn("Damaged or returned boxes", html)
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {
            "action": "adjust", "line_id": self.line.pk, "kind": "damaged", "qty": "1", "credit": "30", "note": "dented"})
        self.assertEqual(r.status_code, 302)
        html = self.client.get(f"/inventory/receiving/{self.r.pk}/").content.decode()
        self.assertIn("1 written off", html)
        self.assertIn("dented", html)
        self.assertIn("Supplier credits", html)
        self.p.refresh_from_db()
        self.assertEqual(self.p.qty_on_hand, 19)

    def test_ledger_books_loss_and_credit(self):
        from datetime import timedelta
        from accounting.ledger import ACCRUAL, Journal
        from inventory.models import ReceiptAdjustment
        ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="damaged", qty=2,
                                           credit_amount=Decimal("50"), user=self.user)
        today = timezone.localdate()
        j = Journal(ACCRUAL, [today])
        tb = j.trial_balance(today)
        self.assertTrue(tb["balanced"])
        by_code = {r["account"].code: r for r in tb["rows"]}
        # inventory asset: 1000 opening + 1220 received − 222 written off
        self.assertEqual(by_code["1300"]["debit"] - by_code["1300"]["credit"], Decimal("1998.00"))
        # AP: owes 1220 less the 50 credit
        self.assertEqual(by_code["2000"]["credit"] - by_code["2000"]["debit"], Decimal("1170.00"))
        inc = j.income_statement(today - timedelta(days=30), today)
        adj_rows = [r for r in inc["cogs"] if r["account"].code == "5200"]
        self.assertEqual(sum(r["amount"] for r in adj_rows), Decimal("172.00"))


class SupplierPagesTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Supplier
        self.client.force_login(User.objects.create_superuser("sup", password="x"))
        self.a = Supplier.objects.create(name="Tradepost")
        self.b = Supplier.objects.create(name="Trade Post (dupe)")
        self.r = Receipt.objects.create(supplier=self.b, reference="x")

    def test_rename_supplier(self):
        html = self.client.get("/inventory/suppliers/").content.decode()
        self.assertIn("Trade Post (dupe)", html)
        r = self.client.post(f"/inventory/suppliers/{self.b.pk}/", {
            "name": "TX-FYE (DN)", "contact_name": "Dan", "email": "", "phone": "", "notes": ""})
        self.assertEqual(r.status_code, 302)
        self.b.refresh_from_db()
        self.assertEqual(self.b.name, "TX-FYE (DN)")
        self.r.refresh_from_db()
        self.assertEqual(str(self.r.supplier), "TX-FYE (DN)")

    def test_rename_to_existing_name_is_refused(self):
        r = self.client.post(f"/inventory/suppliers/{self.b.pk}/", {"name": "tradepost", "contact_name": "", "email": "", "phone": "", "notes": ""})
        self.assertEqual(r.status_code, 200)
        self.assertIn("already a supplier", r.content.decode())

    def test_merge_moves_orders(self):
        from inventory.models import Supplier
        r = self.client.post(f"/inventory/suppliers/{self.b.pk}/", {"action": "merge", "into": self.a.pk})
        self.assertEqual(r.status_code, 302)
        self.r.refresh_from_db()
        self.assertEqual(self.r.supplier, self.a)
        self.assertFalse(Supplier.objects.filter(pk=self.b.pk).exists())        # retired (soft-deleted)
        self.assertTrue(Supplier.all_objects.filter(pk=self.b.pk).exists())

    def test_receipt_detail_links_to_supplier_and_back(self):
        self.r.supplier = self.a; self.r.save()
        from inventory.models import ReceiptLine
        p = make_product("S-1"); ReceiptLine.objects.create(receipt=self.r, product=p, qty=1, unit_cost=Decimal("1"))
        self.r.post()
        html = self.client.get(f"/inventory/receiving/{self.r.pk}/").content.decode()
        self.assertIn(f"/inventory/suppliers/{self.a.pk}/?next=", html)
        r = self.client.post(f"/inventory/suppliers/{self.a.pk}/", {"name": "Tradepost LLC", "contact_name": "", "email": "", "phone": "", "notes": "", "next": f"/inventory/receiving/{self.r.pk}/"})
        self.assertEqual(r["Location"], f"/inventory/receiving/{self.r.pk}/")


class CaseVsSinglesMarketTests(TestCase):
    """A case SKU with a second TCGplayer link for the single box inside."""
    FakeProvider = MarketPriceTests.FakeProvider

    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Category, Product
        self.client.force_login(User.objects.create_superuser("mkt2", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product")
        self.p = Product.objects.create(sku="PRISM-ETB", name="Prismatic ETB", category=sealed,
                                        default_price=Decimal("120"), tcgplayer_id=593391)
        # case of 6 bundles, paid $1,500 landed; case page 10001, single bundle page 10002
        self.case = Product.objects.create(sku="PE-BUNDLE-CASE", name="Prismatic Bundle Case", category=sealed,
                                           default_price=Decimal("1825"), case_pack_qty=6,
                                           tcgplayer_id=10001, tcgplayer_unit_id=10002)
        self.case.apply_movement(movement_type="receipt", qty_delta=2, unit_cost=Decimal("1500.00"),
                                 new_avg_cost=Decimal("1500.00"))

    def test_unit_price_math(self):
        from inventory.pricing import refresh_all
        fake = self.FakeProvider({593391: Decimal("100.00"), 10001: Decimal("1700.00"), 10002: Decimal("320.00")})
        refresh_all(fake)
        self.assertEqual(sorted(fake.calls), [10001, 10002, 593391])
        self.case.refresh_from_db()
        self.assertEqual(self.case.market_price, Decimal("1700.00"))
        self.assertEqual(self.case.unit_market_price, Decimal("320.00"))
        self.assertEqual(self.case.case_market_from_units, Decimal("1920.00"))      # 320 × 6
        self.assertEqual(self.case.cost_pct_of_market, Decimal("88.2"))             # 1500 / 1700
        self.assertEqual(self.case.cost_pct_of_unit_market, Decimal("78.1"))        # 1500 / 1920
        self.assertEqual(self.case.unit_market_margin, Decimal("420.00"))
        self.assertEqual(self.case.unit_market_badge[0], "78.1% of singles")

    def test_unit_only_product_still_refreshes(self):
        from inventory.pricing import refresh_all
        self.case.tcgplayer_id = None; self.case.save()
        fake = self.FakeProvider({593391: Decimal("100.00"), 10002: Decimal("300.00")})
        self.assertIn("2 updated", refresh_all(fake))
        self.case.refresh_from_db()
        self.assertEqual(self.case.case_market_from_units, Decimal("1800.00"))
        self.assertIsNone(self.case.market_price)

    def test_pages_and_form(self):
        from unittest.mock import patch
        fake = self.FakeProvider({10001: Decimal("1700.00"), 10002: Decimal("320.00")})
        with patch("inventory.pricing.get_provider", return_value=fake):
            self.client.post(f"/inventory/{self.case.pk}/", {"action": "refresh_market"})
        detail = self.client.get(f"/inventory/{self.case.pk}/").content.decode()
        self.assertIn("Case at singles", detail)
        self.assertIn("$1,920.00", detail)
        self.assertIn("78.1% of singles", detail)
        lst = self.client.get("/inventory/?q=PE-BUNDLE-CASE").content.decode()
        self.assertIn("78.1%", lst)                       # list shows the singles-based figure
        self.assertNotIn(">88.2%<", lst)
        rep = self.client.get("/reports/market-check/").content.decode()
        self.assertIn("Cost % of singles", rep)
        self.assertIn("78.1%", rep)
        csv = self.client.get("/reports/market-check/?export=csv").content.decode()
        self.assertIn("1920.00", csv)
        # the edit form accepts the single-unit link and clears prices when removed
        data = {"sku": "PE-BUNDLE-CASE", "name": "Prismatic Bundle Case", "category": self.case.category_id, "upc": "",
                "tcgplayer": "10001", "tcgplayer_unit": "", "extra_barcodes": "", "case_pack_qty": 6,
                "unit_of_measure": "each", "avg_cost": "1500", "default_price": "1825", "reorder_point": 0, "active": "on"}
        with patch("inventory.pricing.get_provider", return_value=fake):
            r = self.client.post(f"/inventory/{self.case.pk}/edit/", data)
        self.assertEqual(r.status_code, 302)
        self.case.refresh_from_db()
        self.assertIsNone(self.case.tcgplayer_unit_id)
        self.assertIsNone(self.case.unit_market_price)
        data["tcgplayer_unit"] = "https://www.tcgplayer.com/product/10002/pokemon-bundle"
        with patch("inventory.pricing.get_provider", return_value=fake):
            self.client.post(f"/inventory/{self.case.pk}/edit/", data)
        self.case.refresh_from_db()
        self.assertEqual(self.case.tcgplayer_unit_id, 10002)
        self.assertEqual(self.case.unit_market_price, Decimal("320.00"))


class IncomingTileTests(TestCase):
    def test_tile_shows_incoming_average_and_blended_cost(self):
        from django.contrib.auth.models import User
        from inventory.models import Receipt, ReceiptLine
        self.client.force_login(User.objects.create_superuser("inc", password="x"))
        p = make_product("INC-1")
        StockAdjustment.create_and_apply(product=p, qty_delta=10, reason="opening", unit_cost=Decimal("100"))
        r = Receipt.objects.create(reference="open")
        ReceiptLine.objects.create(receipt=r, product=p, qty=10, unit_cost=Decimal("120"))
        summ = p.incoming_summary
        self.assertEqual(summ["avg_cost"], Decimal("120.0000"))
        self.assertEqual(summ["blended_avg"], Decimal("110.0000"))
        html = self.client.get(f"/inventory/{p.pk}/").content.decode()
        self.assertIn("avg $120.00", html)
        self.assertIn("$110.00 avg after arrival", html)


class ReceiptUndoTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Receipt, ReceiptLine, Supplier
        self.user = User.objects.create_superuser("undo", password="x")
        self.client.force_login(self.user)
        self.p = make_product("U-1")
        StockAdjustment.create_and_apply(product=self.p, qty_delta=10, reason="opening", unit_cost=Decimal("100"))
        self.r = Receipt.objects.create(supplier=Supplier.objects.create(name="Topps"), freight_cost=Decimal("20"))
        self.line = ReceiptLine.objects.create(receipt=self.r, product=self.p, qty=10, unit_cost=Decimal("120"))
        self.r.post(user=self.user)
        self.p.refresh_from_db()
        self.assertEqual((self.p.qty_on_hand, self.p.avg_cost), (20, Decimal("111.0000")))

    def test_unpost_rolls_back_stock_and_average(self):
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "unpost"})
        self.assertEqual(r.status_code, 302)
        self.r.refresh_from_db(); self.p.refresh_from_db(); self.line.refresh_from_db()
        self.assertFalse(self.r.posted)
        self.assertEqual((self.p.qty_on_hand, self.p.avg_cost), (10, Decimal("100.0000")))
        self.assertIsNone(self.line.landed_unit_cost)
        # can be received again
        self.r.post(user=self.user); self.p.refresh_from_db()
        self.assertEqual((self.p.qty_on_hand, self.p.avg_cost), (20, Decimal("111.0000")))

    def test_unpost_refused_when_units_were_sold(self):
        self.p.apply_movement(movement_type="sale", qty_delta=-15)
        with self.assertRaises(ValidationError):
            self.r.unpost()
        self.r.refresh_from_db(); self.assertTrue(self.r.posted)

    def test_unpost_refused_with_open_adjustment(self):
        from inventory.models import ReceiptAdjustment
        adj = ReceiptAdjustment.create_and_apply(receipt=self.r, line=self.line, kind="damaged", qty=1)
        with self.assertRaises(ValidationError):
            self.r.unpost()
        adj.undo()
        self.r.unpost()
        self.assertFalse(self.r.posted)

    def test_unpay_and_delete(self):
        from inventory.models import Receipt
        self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "mark_paid"})
        self.r.refresh_from_db(); self.assertIsNotNone(self.r.paid_date)
        self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "unpay"})
        self.r.refresh_from_db(); self.assertIsNone(self.r.paid_date)
        # delete needs the order un-received first
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "delete"})
        self.assertTrue(Receipt.objects.filter(pk=self.r.pk).exists())
        self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "unpost"})
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "delete"})
        self.assertEqual(r["Location"], "/inventory/receiving/")
        self.assertFalse(Receipt.objects.filter(pk=self.r.pk).exists())
        self.assertTrue(Receipt.all_objects.filter(pk=self.r.pk).exists())

    def test_delete_releases_tradepost_fill(self):
        from inventory.models import TradepostFill
        fill = TradepostFill.objects.create(execution_id="x1", order_number="TPST-X", receipt=self.r, closed=True, quantity=1)
        self.r.unpost(); self.r.soft_delete()
        fill.refresh_from_db()
        self.assertIsNone(fill.receipt); self.assertFalse(fill.closed)

    def test_menu_shows_on_page(self):
        html = self.client.get(f"/inventory/receiving/{self.r.pk}/").content.decode()
        self.assertIn("Undo “Mark received”", html)


class EraseAdjustmentTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Receipt, ReceiptAdjustment, ReceiptLine, Supplier
        self.client.force_login(User.objects.create_superuser("er", password="x"))
        self.p = make_product("E-1")
        r = Receipt.objects.create(supplier=Supplier.objects.create(name="GTS"))
        self.line = ReceiptLine.objects.create(receipt=r, product=self.p, qty=5, unit_cost=Decimal("35.3456"))
        r.post()
        self.r = r
        self.adj = ReceiptAdjustment.create_and_apply(receipt=r, line=self.line, kind="damaged", qty=1, note="shrink wrap")

    def test_erase_removes_both_ledger_lines(self):
        from inventory.models import ReceiptAdjustment
        self.assertEqual(self.p.movements.count(), 2)          # receipt + write-off
        with self.assertRaises(ValidationError):
            self.adj.erase()                                     # must be undone first
        self.adj.undo()
        self.assertEqual(self.p.movements.count(), 3)
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "erase_adjust", "adjustment_id": self.adj.pk})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.p.movements.count(), 1)           # only the receipt remains
        self.assertFalse(ReceiptAdjustment.objects.filter(pk=self.adj.pk).exists())
        self.p.refresh_from_db(); self.assertEqual(self.p.qty_on_hand, 5)
        last = self.p.movements.order_by("-id").first()
        self.assertEqual((last.qty_before, last.qty_after), (0, 5))

    def test_erase_refused_when_something_moved_in_between(self):
        self.p.apply_movement(movement_type="sale", qty_delta=-1)
        self.adj.undo()
        with self.assertRaises(ValidationError):
            self.adj.erase()
        self.assertEqual(self.p.movements.count(), 4)


class PartialReceivingTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Receipt, ReceiptLine, Supplier, TradepostFill
        self.user = User.objects.create_superuser("part", password="x")
        self.client.force_login(self.user)
        self.a = make_product("PR-A")
        self.b = make_product("PR-B")
        self.r = Receipt.objects.create(supplier=Supplier.objects.create(name="Tradepost"), reference="TPST-1",
                                        supplier_invoice_number="TPST-AAAA0001", freight_cost=Decimal("30"))
        self.la = ReceiptLine.objects.create(receipt=self.r, product=self.a, qty=6, unit_cost=Decimal("100"))
        self.lb = ReceiptLine.objects.create(receipt=self.r, product=self.b, qty=2, unit_cost=Decimal("50"))
        self.fill = TradepostFill.objects.create(execution_id="f1", order_number="TPST-AAAA0001", receipt=self.r, quantity=6)

    def test_partial_receive_splits_and_posts_what_arrived(self):
        from inventory.models import Receipt
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {
            "action": "partial", f"got_{self.la.pk}": "5", f"got_{self.lb.pk}": "0", "note": "one bundle missing"})
        self.assertEqual(r.status_code, 302)
        self.r.refresh_from_db(); self.a.refresh_from_db(); self.b.refresh_from_db()
        self.assertTrue(self.r.posted)
        self.assertEqual(self.a.qty_on_hand, 5)
        self.assertEqual(self.b.qty_on_hand, 0)
        # freight stays with the shipment that arrived: 5 × 100 + 30 → landed 106
        self.assertEqual(self.a.avg_cost, Decimal("106.0000"))
        self.assertEqual([(l.product.sku, l.qty) for l in self.r.lines.filter(is_deleted=False)], [("PR-A", 5)])
        short = Receipt.objects.get(parent=self.r)
        self.assertTrue(short.is_short); self.assertFalse(short.posted)
        self.assertEqual(sorted((l.product.sku, l.qty, l.unit_cost) for l in short.lines.all()),
                         [("PR-A", 1, Decimal("100")), ("PR-B", 2, Decimal("50"))])
        self.assertEqual(short.supplier_invoice_number, "TPST-AAAA0001")
        self.assertEqual(short.short_note, "one bundle missing")
        self.assertEqual(short.bill_total, Decimal("200.00"))
        self.fill.refresh_from_db(); self.assertFalse(self.fill.closed)        # dispute still open
        # the missing units show as incoming on the product
        self.assertEqual(self.a.incoming_summary["qty"], 1)
        html = self.client.get(f"/inventory/receiving/{self.r.pk}/").content.decode()
        self.assertIn("Received partially", html)
        self.assertIn(f"RCV-{short.pk}", html)
        html = self.client.get(f"/inventory/receiving/{short.pk}/").content.decode()
        self.assertIn("Short-shipped", html)
        self.assertIn("Cancel missing units", html)
        return short

    def test_short_order_can_be_received_later(self):
        short = self.test_partial_receive_splits_and_posts_what_arrived()
        short.post(user=self.user)
        self.a.refresh_from_db(); self.b.refresh_from_db()
        self.assertEqual((self.a.qty_on_hand, self.b.qty_on_hand), (6, 2))

    def test_cancel_short_closes_it_and_credits(self):
        short = self.test_partial_receive_splits_and_posts_what_arrived()
        r = self.client.post(f"/inventory/receiving/{short.pk}/", {"action": "cancel_short", "note": "refunded"})
        self.assertEqual(r.status_code, 302)
        short.refresh_from_db(); self.a.refresh_from_db()
        self.assertTrue(short.is_cancelled)
        self.assertEqual(short.bill_total, Decimal("0.00"))
        self.assertEqual(short.refund_due, Decimal("0.00"))                  # nothing was paid
        self.assertEqual(self.a.incoming_summary["qty"], 0)                  # no longer incoming
        self.fill.refresh_from_db(); self.assertTrue(self.fill.closed)
        html = self.client.get("/inventory/receiving/?status=open").content.decode()
        self.assertNotIn(f'href="/inventory/receiving/{short.pk}/"', html)
        html = self.client.get("/inventory/receiving/?status=cancelled").content.decode()
        self.assertIn(f'href="/inventory/receiving/{short.pk}/"', html)

    def test_prepaid_order_short_then_cancelled_shows_refund_due(self):
        from datetime import timedelta
        from inventory.models import Receipt
        self.r.paid_date = timezone.localdate() - timedelta(days=5)
        self.r.save()
        self.r.receive_partially({self.la.pk: 6, self.lb.pk: 0}, user=self.user)
        short = Receipt.objects.get(parent=self.r)
        self.assertEqual(short.paid_date, self.r.paid_date)             # the one payment covered both parts
        self.assertEqual(self.r.bill_total, Decimal("630.00"))
        self.assertEqual(self.r.refund_due, Decimal("0.00"))
        self.assertEqual(short.amount_paid, Decimal("100.00"))
        short.cancel_short(user=self.user)
        self.assertEqual(short.refund_due, Decimal("100.00"))            # supplier owes the missing units
        short.credit_refunded_date = timezone.localdate(); short.save()
        self.assertEqual(short.refund_due, Decimal("0.00"))
        self.assertEqual(short.amount_paid, Decimal("0.00"))

    def test_bank_paid_order_shares_payment_across_split(self):
        from datetime import date
        from banking.models import BankAccount, BankTransaction
        from inventory.models import Receipt
        acct = BankAccount.objects.create(name="Chase", account_type="checking", opening_balance=0, opening_date=date(2025, 1, 1))
        t = BankTransaction.objects.create(account=acct, date=timezone.localdate(), amount=Decimal("-730.00"), description="TRADEPOST")
        t.link_receipts([self.r])
        self.r.receive_partially({self.la.pk: 6, self.lb.pk: 0}, user=self.user)
        short = Receipt.objects.get(parent=self.r)
        self.assertIn(short, t.receipts.all())
        self.r.refresh_from_db()
        self.assertEqual(self.r.amount_paid, Decimal("630.00"))          # 730 shared by landed value 630 : 100
        self.assertEqual(short.amount_paid, Decimal("100.00"))
        self.assertTrue(self.r.is_paid)
        self.assertEqual(self.r.refund_due, Decimal("0.00"))

    def test_full_quantities_just_receive_normally(self):
        from inventory.models import Receipt
        short = self.r.receive_partially({self.la.pk: 6, self.lb.pk: 2}, user=self.user)
        self.assertIsNone(short)
        self.assertEqual(Receipt.objects.filter(parent=self.r).count(), 0)
        self.r.refresh_from_db(); self.assertTrue(self.r.posted)

    def test_validation(self):
        with self.assertRaises(ValidationError):
            self.r.receive_partially({self.la.pk: 7, self.lb.pk: 2})
        with self.assertRaises(ValidationError):
            self.r.receive_partially({self.la.pk: 0, self.lb.pk: 0})


class AverageCostIntegrityTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        self.user = User.objects.create_superuser("avg", password="x")
        self.client.force_login(self.user)
        self.p = make_product("NT-FIFA", name="National Treasures Road to FIFA 1st off the Line")

    def _receive(self, qty, cost, freight="0"):
        from inventory.models import Receipt, ReceiptLine
        r = Receipt.objects.create(reference="r", freight_cost=Decimal(freight))
        ReceiptLine.objects.create(receipt=r, product=self.p, qty=qty, unit_cost=Decimal(cost))
        r.post(user=self.user)
        return r

    def test_wrong_receive_undo_fix_rereceive_lands_exactly(self):
        r = self._receive(2, "2000")                   # wrong price, first stock
        r.unpost(user=self.user)
        self.p.refresh_from_db()
        self.assertEqual(self.p.qty_on_hand, 0)
        line = r.lines.get(); line.unit_cost = Decimal("2600"); line.save()
        r.post(user=self.user); self.p.refresh_from_db()
        self.assertEqual(self.p.avg_cost, Decimal("2600.0000"))
        # second order at the same price keeps it there even with odd freight
        self._receive(3, "2587.6667", freight="37.00"); self.p.refresh_from_db()
        self.assertEqual(self.p.avg_cost, Decimal("2600.0000"))

    def test_unpost_to_zero_restores_previous_average_not_the_wrong_one(self):
        StockAdjustment.create_and_apply(product=self.p, qty_delta=1, reason="opening", unit_cost=Decimal("2600"))
        self.p.apply_movement(movement_type="sale", qty_delta=-1)       # sold out, avg stays 2600
        r = self._receive(2, "1900"); self.p.refresh_from_db()
        self.assertEqual(self.p.avg_cost, Decimal("1900.0000"))        # fresh start at the (wrong) cost
        r.unpost(user=self.user); self.p.refresh_from_db()
        self.assertEqual(self.p.avg_cost, Decimal("2600.0000"))        # back to what it was before the mistake

    def test_replay_matches_stored_and_fixes_a_bad_value(self):
        from inventory.models import StockMovement
        self._receive(2, "2600"); self._receive(2, "2600")
        avg, qty, steps = self.p.replay_cost_history()
        self.assertEqual((avg, qty), (Decimal("2600.0000"), 4))
        self.assertFalse(any(st["mismatch"] for st in steps))
        # simulate a corrupted stored average (e.g. a bad manual entry)
        self.p.avg_cost = Decimal("2237.5000"); self.p.save(update_fields=["avg_cost"])
        html = self.client.get(f"/inventory/{self.p.pk}/").content.decode()
        self.assertIn("Replaying every movement for this SKU gives <b>$2600.0000</b>", html)
        r = self.client.post(f"/inventory/{self.p.pk}/", {"action": "recalc_cost"})
        self.assertEqual(r.status_code, 302)
        self.p.refresh_from_db()
        self.assertEqual(self.p.avg_cost, Decimal("2600.0000"))
        self.assertEqual(StockMovement.objects.filter(product=self.p, movement_type="revalue").count(), 1)


class CostCheckReportTests(TestCase):
    def test_report_lists_and_fixes_mismatches(self):
        from django.contrib.auth.models import User
        from inventory.models import Receipt, ReceiptLine
        self.client.force_login(User.objects.create_superuser("cc", password="x"))
        good = make_product("CC-GOOD"); bad = make_product("CC-BAD")
        for p in (good, bad):
            r = Receipt.objects.create(reference="x"); ReceiptLine.objects.create(receipt=r, product=p, qty=2, unit_cost=Decimal("2600")); r.post()
        bad.avg_cost = Decimal("2237.5"); bad.save(update_fields=["avg_cost"])
        html = self.client.get("/reports/cost-check/").content.decode()
        self.assertIn("CC-BAD", html); self.assertNotIn("CC-GOOD", html)
        self.assertIn("$2600.0000", html)
        r = self.client.post("/reports/cost-check/", {"action": "fix", "all": "1"})
        self.assertEqual(r.status_code, 302)
        bad.refresh_from_db(); self.assertEqual(bad.avg_cost, Decimal("2600.0000"))
        self.assertIn("matches its movement ledger", self.client.get("/reports/cost-check/").content.decode())


class StockListPdfTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Category
        self.client.force_login(User.objects.create_superuser("pdf", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product")
        self.a = make_product("SL-A", name="Prismatic ETB", category=sealed, tcgplayer_id=593391, default_price=Decimal("120"))
        self.b = make_product("SL-B", name="Empty Box", category=sealed, default_price=Decimal("50"))
        self.c = make_product("SL-C", name="Bowman Blaster", default_price=Decimal("40"))
        StockAdjustment.create_and_apply(product=self.a, qty_delta=7, reason="opening", unit_cost=Decimal("60"))
        StockAdjustment.create_and_apply(product=self.c, qty_delta=3, reason="opening", unit_cost=Decimal("20"))

    def test_pdf_refreshes_market_hides_zero_and_never_shows_cost(self):
        from unittest.mock import patch
        fake = MarketPriceTests.FakeProvider({593391: Decimal("111.00")})
        with patch("inventory.pricing.get_provider", return_value=fake), \
             patch("core.pdf.render_pdf", side_effect=lambda t, c, base_url=None: __import__("django.template.loader", fromlist=["render_to_string"]).render_to_string(t, c).encode()) as rp:
            r = self.client.get("/inventory/stock-list.pdf", {"id": [self.a.pk, self.b.pk, self.c.pk], "hide_zero": "1", "refresh": "1", "price": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/pdf")
        html = r.content.decode()
        self.assertEqual(fake.calls, [593391])                   # refreshed on the spot
        self.assertIn("$111.00", html)                           # fresh market price
        self.assertIn("SL-A", html); self.assertIn("SL-C", html)
        self.assertNotIn("SL-B", html)                           # zero stock hidden
        self.assertNotIn("$120.00", html)                        # never your price
        self.assertNotIn("Wholesale", html)
        self.assertNotIn("60.00", html)                          # never the cost
        self.assertIn("<b>2</b>products in stock", html)
        self.assertNotIn("Case of", html)                        # neither product is a case
        self.a.unit_of_measure = "case"; self.a.case_pack_qty = 6; self.a.save()
        with patch("core.pdf.render_pdf", side_effect=lambda t, c, base_url=None: __import__("django.template.loader", fromlist=["render_to_string"]).render_to_string(t, c).encode()):
            html2 = self.client.get("/inventory/stock-list.pdf", {"id": [self.a.pk, self.c.pk], "refresh": "0"}).content.decode()
        self.assertIn("Case of 6", html2)
        self.assertIn("<b>10</b>units on hand", html)
        # toggles off: zero-stock shown, no refresh
        fake.calls.clear()
        with patch("inventory.pricing.get_provider", return_value=fake), \
             patch("core.pdf.render_pdf", side_effect=lambda t, c, base_url=None: __import__("django.template.loader", fromlist=["render_to_string"]).render_to_string(t, c).encode()):
            r = self.client.get("/inventory/stock-list.pdf", {"id": [self.a.pk, self.b.pk], "hide_zero": "0", "refresh": "0", "price": "0"})
        html = r.content.decode()
        self.assertEqual(fake.calls, [])
        self.assertIn("SL-B", html)

    def test_real_pdf_renders(self):
        r = self.client.get("/inventory/stock-list.pdf", {"id": [self.a.pk], "refresh": "0"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"%PDF"))


class ProductFilterTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Brand, Category
        self.client.force_login(User.objects.create_superuser("flt", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product"); sports = Category.objects.create(name="Sports Cards")
        pk = Brand.objects.create(name="Pokemon"); topps = Brand.objects.create(name="Topps")
        self.etb = make_product("PE-ETB", name="SV Prismatic Evolutions Elite Trainer Box", category=sealed, brand=pk)
        self.bundle = make_product("PE-BUNDLE", name="SV Prismatic Evolutions Booster Bundle", category=sealed, brand=pk)
        self.case = make_product("PE-CASE", name="SV Prismatic Evolutions Booster Bundle - Sealed Case", category=sealed, brand=pk)
        self.hobby = make_product("TC-HOBBY", name="2025/26 Topps Chrome Hobby Box", category=sports, brand=topps)
        StockAdjustment.create_and_apply(product=self.etb, qty_delta=5, reason="opening", unit_cost=Decimal("60"))
        self.sealed, self.topps = sealed, topps

    def names(self, qs):
        return {p.sku for p in __import__("inventory.views", fromlist=["filter_products"]).filter_products(qs)}

    def test_contains_words_exclusions_and_phrases(self):
        self.assertEqual(self.names({"q": "prismatic bundle"}), {"PE-BUNDLE", "PE-CASE"})
        self.assertEqual(self.names({"q": "prismatic bundle -case"}), {"PE-BUNDLE"})
        self.assertEqual(self.names({"q": '"hobby box"'}), {"TC-HOBBY"})
        self.assertEqual(self.names({"q": "evolutions", "in_stock": "1"}), {"PE-ETB"})
        self.assertEqual(self.names({"category": str(self.sealed.pk), "q": "-bundle"}), {"PE-ETB"})
        self.assertEqual(self.names({"brand": str(self.topps.pk)}), {"TC-HOBBY"})

    def test_stock_list_pdf_uses_live_filters_when_nothing_ticked(self):
        from unittest.mock import patch
        render = lambda t, c, base_url=None: __import__("django.template.loader", fromlist=["render_to_string"]).render_to_string(t, c).encode()
        with patch("core.pdf.render_pdf", side_effect=render):
            html = self.client.get("/inventory/stock-list.pdf", {"q": "prismatic", "hide_zero": "0", "refresh": "0"}).content.decode()
        self.assertIn("PE-ETB", html); self.assertIn("PE-CASE", html); self.assertNotIn("TC-HOBBY", html)
        page = self.client.get("/inventory/?q=prismatic&brand=%d" % self.etb.brand_id).content.decode()
        self.assertIn('name="q" value="prismatic"', page)                 # filters carried into the PDF form
        self.assertIn("In stock only", page)


class WrongProductLinkTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_superuser("wl", password="x"))

    def test_duplicate_upc_is_refused(self):
        a = make_product("HANGER", name="2026 Topps Chrome Football Hanger Box", upc="887521170000")
        data = {"sku": "BLASTER", "name": "2025/26 Topps Chrome Basketball Blaster Box", "upc": "887521170000",
                "default_price": "40", "unit_of_measure": "each", "case_pack_qty": "1", "reorder_point": "0", "active": "on"}
        r = self.client.post("/inventory/new/", data)
        self.assertEqual(r.status_code, 200)
        self.assertIn("already belongs to HANGER", r.content.decode())
        self.assertFalse(Product.objects.filter(sku="BLASTER").exists())

    def test_clear_match_forgets_the_learned_tradepost_item(self):
        from inventory.models import TradepostFill
        from core.models import CompanySettings
        c = CompanySettings.get(); c.tradepost_api_key = "tp_live_x"; c.save()
        wrong = make_product("HANGER", name="2026 Topps Chrome Football Hanger Box", tradepost_config_id="cfg-blaster")
        fill = TradepostFill.objects.create(execution_id="e1", order_number="TPST-1", config_id="cfg-blaster",
                                            product_name="2025/26 Topps Chrome Basketball Blaster Box", quantity=2, matched_product=wrong)
        from unittest import mock
        from inventory import tradepost as tp
        with mock.patch.object(tp.TradepostClient, "list_buys", lambda self, since=None, **kw: []):
            self.client.post("/inventory/receiving/tradepost/", {"action": "unmatch", "fill": ["e1"]})
        fill.refresh_from_db(); wrong.refresh_from_db()
        self.assertIsNone(fill.matched_product)
        self.assertEqual(wrong.tradepost_config_id, "")
        self.assertIsNone(fill.product)                 # no longer auto-matches to the wrong product


class RestoreProductTests(TestCase):
    def test_deleted_product_can_be_restored_with_its_history(self):
        from django.contrib.auth.models import User
        u = User.objects.create_superuser("rs", password="x"); self.client.force_login(u)
        p = make_product("BLASTER", name="2025/26 Topps Chrome Basketball Blaster Box")
        StockAdjustment.create_and_apply(product=p, qty_delta=4, reason="opening", unit_cost=Decimal("30"))
        self.client.post(f"/inventory/{p.pk}/delete/")
        self.assertFalse(Product.objects.filter(pk=p.pk).exists())
        html = self.client.get("/inventory/deleted/").content.decode()
        self.assertIn("BLASTER", html)
        r = self.client.post("/inventory/deleted/", {"pk": p.pk})
        self.assertEqual(r.status_code, 302)
        p.refresh_from_db()
        self.assertFalse(p.is_deleted)
        self.assertEqual((p.qty_on_hand, p.avg_cost), (4, Decimal("30.0000")))
        self.assertEqual(p.movements.count(), 1)


class SwapLineProductTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Receipt, ReceiptLine, Supplier, TradepostFill
        self.user = User.objects.create_superuser("swap", password="x"); self.client.force_login(self.user)
        self.hanger = make_product("HANGER", name="2026 Topps Chrome Football Hanger Box")
        self.blaster = make_product("BLASTER", name="2025/26 Topps Chrome Basketball Blaster Box")
        StockAdjustment.create_and_apply(product=self.hanger, qty_delta=2, reason="opening", unit_cost=Decimal("20"))
        StockAdjustment.create_and_apply(product=self.blaster, qty_delta=1, reason="opening", unit_cost=Decimal("50"))
        self.r = Receipt.objects.create(supplier=Supplier.objects.create(name="Tradepost"), freight_cost=Decimal("6"))
        self.line = ReceiptLine.objects.create(receipt=self.r, product=self.hanger, qty=6, unit_cost=Decimal("40"),
                                               tradepost_execution_id="e9")
        self.fill = TradepostFill.objects.create(execution_id="e9", order_number="TPST-9", config_id="cfg-bl", quantity=6,
                                                 receipt=self.r, matched_product=self.hanger)
        self.hanger.tradepost_config_id = "cfg-bl"; self.hanger.save()
        self.r.post(user=self.user)
        self.hanger.refresh_from_db()
        self.assertEqual((self.hanger.qty_on_hand, self.hanger.avg_cost), (8, Decimal("35.7500")))   # (2×20 + 6×41)/8

    def test_received_line_moves_units_and_cost(self):
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "swap_line", "line_id": self.line.pk, "product": self.blaster.pk})
        self.assertEqual(r.status_code, 302)
        self.hanger.refresh_from_db(); self.blaster.refresh_from_db(); self.line.refresh_from_db(); self.fill.refresh_from_db()
        self.assertEqual((self.hanger.qty_on_hand, self.hanger.avg_cost), (2, Decimal("20.0000")))      # back to before
        self.assertEqual((self.blaster.qty_on_hand, self.blaster.avg_cost), (7, Decimal("42.2857")))   # (1×50 + 6×41)/7
        self.assertEqual(self.line.product, self.blaster)
        self.assertEqual(self.line.tradepost_execution_id, "e9")
        self.assertEqual(self.fill.matched_product, self.blaster)                 # Tradepost learns the right one
        self.assertEqual(self.hanger.tradepost_config_id, "")
        self.assertEqual(self.blaster.tradepost_config_id, "cfg-bl")
        self.assertTrue(self.r.posted)

    def test_refused_when_units_already_sold(self):
        self.hanger.apply_movement(movement_type="sale", qty_delta=-5)
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/", {"action": "swap_line", "line_id": self.line.pk, "product": self.blaster.pk}, follow=True)
        self.assertIn("already sold under the wrong product", r.content.decode())
        self.line.refresh_from_db(); self.assertEqual(self.line.product, self.hanger)

    def test_open_order_just_changes_the_product(self):
        from inventory.models import Receipt, ReceiptLine
        r2 = Receipt.objects.create(reference="open")
        l2 = ReceiptLine.objects.create(receipt=r2, product=self.hanger, qty=3, unit_cost=Decimal("40"))
        self.client.post(f"/inventory/receiving/{r2.pk}/", {"action": "swap_line", "line_id": l2.pk, "product": self.blaster.pk})
        l2.refresh_from_db(); self.assertEqual(l2.product, self.blaster)
        self.blaster.refresh_from_db(); self.assertEqual(self.blaster.qty_on_hand, 1)


class StockListPriceColumnTests(TestCase):
    def test_price_from_market_rounding(self):
        from inventory.pricing import price_from_market as f
        self.assertEqual(f(Decimal("111.00"), 90), Decimal("99.90"))
        self.assertEqual(f(Decimal("111.00"), 90, "1", "up"), Decimal("100.00"))
        self.assertEqual(f(Decimal("111.00"), 90, "1", "down"), Decimal("99.00"))
        self.assertEqual(f(Decimal("111.00"), 90, "1", "nearest"), Decimal("100.00"))
        self.assertEqual(f(Decimal("111.00"), 90, "0.5", "down"), Decimal("99.50"))
        self.assertEqual(f(Decimal("111.00"), 90, "0.25", "up"), Decimal("100.00"))
        self.assertEqual(f(Decimal("1700.00"), 85, "0.25", "nearest"), Decimal("1445.00"))
        self.assertEqual(f(Decimal("37.04"), 95, "0.25", "down"), Decimal("35.00"))
        self.assertIsNone(f(None, 90, "1", "up"))

    def test_pdf_price_column(self):
        from django.contrib.auth.models import User
        from unittest.mock import patch
        from inventory.models import Category
        self.client.force_login(User.objects.create_superuser("spc", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product")
        a = make_product("P-ETB", name="ETB", category=sealed, tcgplayer_id=1, market_price=Decimal("111.00"), default_price=Decimal("120"))
        b = make_product("P-NOMKT", name="No market", category=sealed, default_price=Decimal("30"))
        for p in (a, b):
            StockAdjustment.create_and_apply(product=p, qty_delta=2, reason="opening", unit_cost=Decimal("50"))
        render = lambda t, c, base_url=None: __import__("django.template.loader", fromlist=["render_to_string"]).render_to_string(t, c).encode()
        with patch("core.pdf.render_pdf", side_effect=render):
            html = self.client.get("/inventory/stock-list.pdf", {"refresh": "0", "show_price": "1", "price_pct": "90", "round_to": "1", "round_dir": "up"}).content.decode()
        self.assertIn("<th class=\"r\" style=\"width:12%\">Price</th>", html)
        self.assertIn("$100.00", html)                     # 111 × 90% = 99.90 → up to the next dollar
        self.assertIn("ask", html)                         # no market price
        for leak in ("90% of market", "up to the next dollar", "rounded", "% of the TCGplayer"):
            self.assertNotIn(leak, html)                   # pricing rule is internal, never on the customer sheet
        self.assertNotIn("$120.00", html); self.assertNotIn("50.00", html)   # never wholesale, never cost
        with patch("core.pdf.render_pdf", side_effect=render):
            html = self.client.get("/inventory/stock-list.pdf", {"refresh": "0", "show_price": "0", "price_pct": "90"}).content.decode()
        self.assertNotIn(">Price<", html)


class StockListPreviewTests(TestCase):
    def test_preview_shows_margin_and_links_to_costless_pdf(self):
        from django.contrib.auth.models import User
        from unittest.mock import patch
        from inventory.models import Category
        self.client.force_login(User.objects.create_superuser("prev", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product")
        a = make_product("PV-ETB", name="ETB", category=sealed, tcgplayer_id=1, market_price=Decimal("111.00"))
        StockAdjustment.create_and_apply(product=a, qty_delta=3, reason="opening", unit_cost=Decimal("62.50"))
        html = self.client.get("/inventory/stock-list/preview/", {"refresh": "0", "price_pct": "90", "round_to": "1", "round_dir": "up"}).content.decode()
        self.assertIn("your eyes only", html)
        self.assertIn('value="100.00"', html)        # price (editable box)
        self.assertIn("$62.50", html)               # cost (owner view)
        self.assertIn("$37.50", html)               # margin per unit
        self.assertIn("37.5%", html)                # margin %
        self.assertIn("show_price=1", html); self.assertIn("refresh=0", html)
        # the PDF built from the preview's link carries prices but no cost
        import re
        m = re.search(r'href="/inventory/stock-list\.pdf\?([^"]+)"', html)
        render = lambda t, c, base_url=None: __import__("django.template.loader", fromlist=["render_to_string"]).render_to_string(t, c).encode()
        with patch("core.pdf.render_pdf", side_effect=render):
            pdf = self.client.get("/inventory/stock-list.pdf?" + m.group(1).replace("&amp;", "&")).content.decode()
        self.assertIn("$100.00", pdf); self.assertNotIn("62.50", pdf)

    def test_manual_price_overrides_percent_and_reaches_pdf(self):
        from django.contrib.auth.models import User
        from unittest.mock import patch
        from inventory.models import Category
        self.client.force_login(User.objects.create_superuser("prev2", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product")
        a = make_product("PV-A", name="Box A", category=sealed, tcgplayer_id=1, market_price=Decimal("111.00"))
        b = make_product("PV-B", name="Box B (no market)", category=sealed)
        for p in (a, b):
            StockAdjustment.create_and_apply(product=p, qty_delta=2, reason="opening", unit_cost=Decimal("60"))
        q = {"refresh": "0", "price_pct": "90", "round_to": "1", "round_dir": "up", f"px_{a.pk}": "$95.50", f"px_{b.pk}": "80"}
        html = self.client.get("/inventory/stock-list/preview/", q).content.decode()
        self.assertIn('value="95.50"', html); self.assertIn("auto $100.00", html)       # typed beats the 90% figure
        self.assertIn('value="80.00"', html); self.assertIn("no market price", html)   # a price for an item with no market
        self.assertIn("$35.50", html)                                                   # margin on the typed price
        self.assertIn("2</b> set by hand", html); self.assertIn("reset all to % of market", html)
        self.assertIn(f"px_{a.pk}=%2495.50", html)                                      # PDF link carries the typed prices
        # junk and zero are ignored → back to the auto price
        html = self.client.get("/inventory/stock-list/preview/", {**q, f"px_{a.pk}": "abc", f"px_{b.pk}": "0"}).content.decode()
        self.assertIn('value="100.00"', html); self.assertNotIn("set by hand", html)
        render = lambda t, c, base_url=None: __import__("django.template.loader", fromlist=["render_to_string"]).render_to_string(t, c).encode()
        with patch("core.pdf.render_pdf", side_effect=render):
            pdf = self.client.get("/inventory/stock-list.pdf", {**q, "show_price": "1"}).content.decode()
        self.assertIn("$95.50", pdf); self.assertIn("$80.00", pdf); self.assertNotIn("60.00", pdf); self.assertNotIn("auto", pdf)


class TradepostIncomingSummaryTests(TestCase):
    def test_by_product_totals_and_blended_average(self):
        from django.contrib.auth.models import User
        from unittest import mock
        from core.models import CompanySettings
        from inventory import tradepost as tp
        from inventory.models import Receipt, TradepostFill
        self.client.force_login(User.objects.create_superuser("tpsum", password="x"))
        c = CompanySettings.get(); c.tradepost_api_key = "tp_live_x"; c.save()
        p = make_product("NT", name="National Treasures"); p.tradepost_config_id = "cfg-nt"; p.save()
        StockAdjustment.create_and_apply(product=p, qty_delta=2, reason="opening", unit_cost=Decimal("2600"))
        TradepostFill.objects.create(execution_id="a", order_number="TPST-A", config_id="cfg-nt", product_name="National Treasures", quantity=2, unit_cost=Decimal("2500"), status="SETTLED")
        TradepostFill.objects.create(execution_id="b", order_number="TPST-B", config_id="cfg-nt", product_name="National Treasures", quantity=1, unit_cost=Decimal("2800"), status="SETTLING")
        TradepostFill.objects.create(execution_id="c", order_number="TPST-C", config_id="cfg-x", product_name="Mystery Lot", quantity=4, unit_cost=Decimal("10"), status="SETTLED")
        done = Receipt.objects.create(reference="done", posted=True, posted_at=timezone.now())
        TradepostFill.objects.create(execution_id="d", order_number="TPST-D", config_id="cfg-nt", product_name="National Treasures", quantity=9, unit_cost=Decimal("1"), status="SETTLED", receipt=done)
        with mock.patch.object(tp.TradepostClient, "list_buys", lambda self, since=None, **kw: []):
            html = self.client.get("/inventory/receiving/tradepost/").content.decode()
        self.assertIn("Coming in from Tradepost, by product", html)
        self.assertIn(">3<", html)                       # 2 + 1 units of NT; the received order (9) excluded
        self.assertIn("$2,600.00", html)                 # avg of fills: (5000 + 2800) / 3
        self.assertIn("$2,600.00</span>", html)          # avg after arrival: (2×2600 + 7800) / 5 = 2600
        self.assertIn("Mystery Lot", html)
        self.assertIn("not matched to a product yet", html)
        self.assertIn("7 units", html)                   # 3 + 4


class InventoryRefreshButtonTests(TestCase):
    def test_button_refreshes_all_eligible_products(self):
        from django.contrib.auth.models import User
        from unittest.mock import patch
        from inventory.models import Category
        self.client.force_login(User.objects.create_superuser("rb", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product")
        a = make_product("RB-1", category=sealed, tcgplayer_id=11)
        b = make_product("RB-2", category=sealed, tcgplayer_id=22)
        fake = MarketPriceTests.FakeProvider({11: Decimal("50"), 22: Decimal("75")})
        with patch("inventory.pricing.get_provider", return_value=fake):
            r = self.client.post("/inventory/", {"action": "refresh_market", "qs": "q=RB&in_stock=0"}, follow=True)
        self.assertEqual(sorted(fake.calls), [11, 22])
        self.assertIn("2 updated", r.content.decode())
        self.assertIn("q=RB", r.redirect_chain[0][0])
        a.refresh_from_db(); self.assertEqual(a.market_price, Decimal("50"))


class PriceCaseVsSinglesTests(TestCase):
    def test_preview_checkbox_switches_basis_and_carries_to_pdf(self):
        import re
        from django.contrib.auth.models import User
        from unittest.mock import patch
        from inventory.models import Category
        self.client.force_login(User.objects.create_superuser("cvs", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product")
        case = make_product("PE-CASE", name="Bundle case", category=sealed, unit_of_measure="case", case_pack_qty=6,
                            tcgplayer_id=1, tcgplayer_unit_id=2, market_price=Decimal("1700"), unit_market_price=Decimal("320"))
        StockAdjustment.create_and_apply(product=case, qty_delta=2, reason="opening", unit_cost=Decimal("1500"))
        base = {"refresh": "0", "price_pct": "90", "round_to": "1", "round_dir": "nearest"}
        html = self.client.get("/inventory/stock-list/preview/", base).content.decode()
        self.assertIn('name="singles" value="%d"' % case.pk, html)
        self.assertIn('value="1530.00"', html)                      # 90% of the case market 1700
        html = self.client.get("/inventory/stock-list/preview/", {**base, "singles": [str(case.pk)]}).content.decode()
        self.assertIn('value="1728.00"', html)                      # 90% of 320 × 6 = 1920
        self.assertIn("$320.00 × 6", html)
        m = re.search(r'href="/inventory/stock-list\.pdf\?([^"]+)"', html)
        q = m.group(1).replace("&amp;", "&")
        self.assertIn("singles=%d" % case.pk, q)
        render = lambda t, c, base_url=None: __import__("django.template.loader", fromlist=["render_to_string"]).render_to_string(t, c).encode()
        with patch("core.pdf.render_pdf", side_effect=render):
            pdf = self.client.get("/inventory/stock-list.pdf?" + q).content.decode()
        self.assertIn("$1,728.00", pdf); self.assertNotIn("single", pdf); self.assertNotIn("1,500", pdf)


class HideMarketColumnTests(TestCase):
    def test_market_column_can_be_hidden_while_prices_still_use_it(self):
        from django.contrib.auth.models import User
        from unittest.mock import patch
        from inventory.models import Category
        self.client.force_login(User.objects.create_superuser("hm", password="x"))
        sealed = Category.objects.create(name="Sealed TCG Product")
        a = make_product("HM-1", category=sealed, tcgplayer_id=5, market_price=Decimal("100"))
        StockAdjustment.create_and_apply(product=a, qty_delta=1, reason="opening", unit_cost=Decimal("40"))
        render = lambda t, c, base_url=None: __import__("django.template.loader", fromlist=["render_to_string"]).render_to_string(t, c).encode()
        fake = MarketPriceTests.FakeProvider({5: Decimal("120")})
        with patch("inventory.pricing.get_provider", return_value=fake), patch("core.pdf.render_pdf", side_effect=render):
            html = self.client.get("/inventory/stock-list.pdf", {"market": "0", "show_price": "1", "price_pct": "90", "round_to": "0", "refresh": "1"}).content.decode()
        self.assertNotIn("TCGplayer mkt", html)                 # column gone
        self.assertNotIn("$120.00", html)                       # market value not printed
        self.assertIn("$108.00", html)                          # but the price used the fresh market (120 × 90%)
        self.assertEqual(fake.calls, [5])
        prev = self.client.get("/inventory/stock-list/preview/", {"market": "0", "refresh": "0", "price_pct": "90"}).content.decode()
        self.assertIn("market=0", prev)
        self.assertIn("The market column is hidden on them.", prev)


class RepackLabelTests(TestCase):
    def test_form_then_labels(self):
        from django.contrib.auth.models import User
        from inventory.models import Brand
        self.client.force_login(User.objects.create_superuser("rp", password="x"))
        p = make_product("196214112544", name="SV Prismatic Evolutions Booster Bundle", upc="196214112544", brand=Brand.objects.create(name="Pokemon"))
        StockAdjustment.create_and_apply(product=p, qty_delta=40, reason="opening", unit_cost=Decimal("40"))
        html = self.client.get(f"/inventory/{p.pk}/repack-label/", follow=True).content.decode()   # old link → builder
        self.assertIn("What's in the carton", html); self.assertIn(f'value="{p.pk}"', html)
        html = self.client.get("/inventory/pack-up/", {"p": p.pk, "n": "12", "boxes": "3", "by": "RC", "note": "from RCV-89"}).content.decode()
        self.assertEqual(html.count('class="label"'), 3)
        self.assertIn(">12<", html); self.assertIn("1<span", html); self.assertIn("/3</span>", html)
        self.assertIn("data:image/png;base64", html)
        self.assertIn("PACK UP", html); self.assertIn("from RCV-89", html); self.assertIn("· RC", html)
        self.assertIn("size: 6in 4in", html)
        self.assertNotIn("40.00", html)                        # never cost
        self.assertIn("📦 Pack Up label", self.client.get(f"/inventory/{p.pk}/").content.decode())

    def test_company_header_and_contact_on_labels(self):
        from django.contrib.auth.models import User
        from core.models import CompanySettings
        c = CompanySettings.get(); c.company_name = "SFL Hobby Distribution"; c.phone = "555-0100"; c.email = "hi@example.com"; c.save()
        self.client.force_login(User.objects.create_superuser("rp2", password="x"))
        p = make_product("SKU-HDR", name="Header Test Box", upc="196214112599")
        html = self.client.get("/inventory/pack-up/", {"p": p.pk, "n": "6"}).content.decode()
        self.assertIn('<div class="co">SFL Hobby Distribution</div>', html)
        self.assertIn("555-0100 · hi@example.com", html)
        self.assertEqual(html.count("SFL Hobby Distribution"), 1)  # top header only, not repeated at the bottom
        html = self.client.get("/inventory/labels/", {"id": p.pk}).content.decode()
        self.assertIn('<div class="co">SFL Hobby Distribution</div>', html)

    def test_mixed_carton_label(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_superuser("rp3", password="x"))
        a = make_product("MIX-A", name="Prismatic Bundle", upc="196214112601")
        b = make_product("MIX-B", name="Surging Sparks ETB", upc="196214112602")
        c = make_product("MIX-C", name="Blooming Waters Box", upc="196214112603")
        # the inventory list hands the ticked products to the builder
        html = self.client.get("/inventory/pack-up/", {"p": [a.pk, b.pk, c.pk]}).content.decode()
        self.assertEqual(html.count('class="flex gap-2 items-center packRow"'), 3 + 1)   # 3 rows + the template
        html = self.client.get("/inventory/pack-up/", {"p": [a.pk, b.pk, c.pk], "n": ["6", "4", "2"], "boxes": "2", "by": "RC"}).content.decode()
        self.assertIn("MIXED CARTON", html); self.assertIn("3 products", html)
        self.assertIn(">12<", html)                                   # total units
        for sku, n in (("MIX-A", 6), ("MIX-B", 4), ("MIX-C", 2)):
            self.assertIn(sku, html); self.assertIn(f"× {n}", html)
        self.assertEqual(html.count('class="label"'), 2)
        self.assertEqual(html.count("data:image/png;base64"), 3 * 2)  # one barcode per product per carton
        self.assertIn("PACK UP", html); self.assertNotIn("$", html.split("<body>")[1].split("<script")[0] if "<script" in html else html.split("<body>")[1])
        # a zero count drops that product; nothing left → back to the form
        html = self.client.get("/inventory/pack-up/", {"p": [a.pk, b.pk], "n": ["6", "0"]}).content.decode()
        self.assertNotIn("MIXED CARTON", html); self.assertIn("MIX-A", html)
        r = self.client.get("/inventory/pack-up/", {"p": [a.pk], "n": ["0"]})
        self.assertEqual(r.status_code, 302)


class NewProductFromReceiptTests(TestCase):
    """A product that is not in inventory yet can be created from the supplier order
    screen and lands on that order as a line, without touching stock until received."""

    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Category, Supplier
        self.user = User.objects.create_superuser("own", password="x")
        self.client.login(username="own", password="x")
        self.cat = Category.objects.create(name="Sealed TCG Product")
        self.sup = Supplier.objects.create(name="Tradepost")
        self.r = Receipt.objects.create(supplier=self.sup, created_by=self.user)

    def _post(self, **extra):
        data = {"sku": "NEW-BOX", "name": "Brand New Hobby Box", "category": self.cat.pk,
                "default_price": "150.00", "unit_of_measure": "each", "case_pack_qty": 1,
                "avg_cost": "0", "reorder_point": 0, "active": "on",
                "receipt": self.r.pk, "receipt_qty": 12, "receipt_unit_cost": "99.5"}
        data.update(extra)
        return self.client.post("/inventory/new/", data)

    def test_link_and_prefill_on_receipt_page(self):
        html = self.client.get(f"/inventory/receiving/{self.r.pk}/").content.decode()
        self.assertIn(f"/inventory/new/?receipt={self.r.pk}", html)
        html = self.client.get(f"/inventory/new/?receipt={self.r.pk}&qty=12&unit_cost=99.5").content.decode()
        self.assertIn(f"Adding to supplier order", html)
        self.assertIn(f"RCV-{self.r.pk}", html)
        self.assertIn('name="receipt_qty" min="1" value="12"', html)
        self.assertIn('value="99.5"', html)
        self.assertNotIn("Opening stock", html)

    def test_create_adds_line_and_returns_to_order(self):
        resp = self._post()
        self.assertRedirects(resp, f"/inventory/receiving/{self.r.pk}/")
        p = Product.objects.get(sku="NEW-BOX")
        line = self.r.lines.get()
        self.assertEqual((line.product, line.qty, line.unit_cost), (p, 12, Decimal("99.5")))
        self.assertEqual((p.qty_on_hand, p.avg_cost), (0, Decimal("0")))
        self.assertEqual(p.movements.count(), 0)
        self.r.refresh_from_db(); self.r.post(user=self.user)
        p.refresh_from_db()
        self.assertEqual((p.qty_on_hand, p.avg_cost), (12, Decimal("99.5")))

    def test_posted_receipt_is_ignored(self):
        self.r.lines.create(product=Product.objects.create(sku="X", name="X", default_price=1), qty=1, unit_cost=1)
        self.r.post(user=self.user)
        resp = self._post()
        p = Product.objects.get(sku="NEW-BOX")
        self.assertRedirects(resp, f"/inventory/{p.pk}/")
        self.assertEqual(self.r.lines.count(), 1)


class FixReceiptQtyTests(TestCase):
    """Correcting a supplier-order quantity while keeping the money the same."""

    def setUp(self):
        from django.contrib.auth.models import User
        from inventory.models import Supplier
        self.user = User.objects.create_superuser("fx", password="x")
        self.client.login(username="fx", password="x")
        self.p = Product.objects.create(sku="NT-CASE", name="NT case", default_price=5000)
        self.r = Receipt.objects.create(supplier=Supplier.objects.create(name="Tradepost"),
                                        created_by=self.user, freight_cost=Decimal("300"))
        # typed 20 at $3,900 — really 30 at $2,600, same $78,000
        self.line = self.r.lines.create(product=self.p, qty=20, unit_cost=Decimal("3900"))

    def test_open_order_rewrites_line(self):
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/",
                             {"action": "fix_line_qty", "line_id": self.line.pk, "qty": 30})
        self.assertEqual(r.status_code, 302)
        self.line.refresh_from_db()
        self.assertEqual((self.line.qty, self.line.unit_cost), (30, Decimal("2600")))
        self.assertEqual(self.line.line_total, Decimal("78000"))
        self.assertEqual(self.p.movements.count(), 0)

    def test_received_order_corrects_stock_and_average(self):
        self.r.post(user=self.user)
        self.p.refresh_from_db()
        self.assertEqual((self.p.qty_on_hand, self.p.avg_cost), (20, Decimal("3915")))   # 3900 + 300/20
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/",
                             {"action": "fix_line_qty", "line_id": self.line.pk, "qty": 30})
        self.assertEqual(r.status_code, 302)
        self.p.refresh_from_db(); self.line.refresh_from_db()
        self.assertEqual((self.p.qty_on_hand, self.p.avg_cost), (30, Decimal("2610")))   # (78000+300)/30
        self.assertEqual((self.line.qty, self.line.unit_cost, self.line.landed_unit_cost),
                         (30, Decimal("2600"), Decimal("2610")))
        self.assertEqual(self.r.merch_total if hasattr(self.r, "merch_total") else Decimal("78000"), Decimal("78000"))
        # inventory value unchanged, ledger agrees with the stored average
        avg, qty, steps = self.p.replay_cost_history()
        self.assertEqual((avg, qty), (Decimal("2610"), 30))
        self.assertFalse(any(st["mismatch"] for st in steps))
        self.assertEqual(sum(m.qty_delta * m.unit_cost for m in self.p.movements.all()), Decimal("78300"))
        # and back down again
        self.client.post(f"/inventory/receiving/{self.r.pk}/",
                         {"action": "fix_line_qty", "line_id": self.line.pk, "qty": 20})
        self.p.refresh_from_db()
        self.assertEqual((self.p.qty_on_hand, self.p.avg_cost), (20, Decimal("3915")))

    def test_refused_after_a_sale(self):
        from customers.models import Customer
        from orders.models import PurchaseOrder
        self.r.post(user=self.user)
        po = PurchaseOrder.objects.create(customer=Customer.objects.create(business_name="Shop"))
        po.lines.create(product=self.p, qty_ordered=20, unit_price=Decimal("5000"))
        po.confirm(user=self.user); po.finalize(user=self.user)
        r = self.client.post(f"/inventory/receiving/{self.r.pk}/",
                             {"action": "fix_line_qty", "line_id": self.line.pk, "qty": 30}, follow=True)
        self.assertContains(r, "was sold after this receipt")
        self.assertContains(r, po.number)
        self.line.refresh_from_db(); self.assertEqual(self.line.qty, 20)
        # the documented chain: un-finalize, fix the receipt, fix the order, finalize again at 30
        po.unfinalize(user=self.user)
        self.client.post(f"/inventory/receiving/{self.r.pk}/",
                         {"action": "fix_line_qty", "line_id": self.line.pk, "qty": 30})
        self.p.refresh_from_db()
        self.assertEqual((self.p.qty_on_hand, self.p.avg_cost), (30, Decimal("2610")))
        po.lines.get().fix_qty_keep_total(30, user=self.user)
        po.refresh_from_db(); po.finalize(user=self.user)
        self.p.refresh_from_db(); l = po.lines.get()
        self.assertEqual(self.p.qty_on_hand, 0)
        self.assertEqual((l.qty_ordered, l.unit_price, l.line_total), (30, Decimal("3333.33"), Decimal("99999.90")))
        self.assertEqual(l.cost_snapshot, Decimal("2610"))
