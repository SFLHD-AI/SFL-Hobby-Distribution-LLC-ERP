"""
Weighted-average cost integrity.

Every path that moves stock is driven through the real models and checked,
after every step, against an independent reference calculation written here
(not shared with the app), plus two invariants:

  * qty_on_hand == the sum of the product's stock movements
  * replay_cost_history() agrees with the stored average (no mismatch flags)

Rules the reference implements (the ones the business relies on):
  inflow at a cost      avg = (on_hand*avg + qty*cost) / (on_hand+qty), 4 dp
  first units in        avg = cost
  outflow (sale, damaged) avg unchanged
  un-receive / return   units leave at the landed cost they came in at and the
                        average rolls back: (on_hand*avg - qty*landed)/(remaining)
                        (nothing left -> back to the average before that receipt)
  landed cost           (qty*unit + share of freight+duties by merch value)/qty, 4 dp
"""
import random
from decimal import Decimal, ROUND_HALF_UP

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from inventory.models import (Product, Receipt, ReceiptAdjustment, ReceiptLine, StockAdjustment,
                              Supplier, TradepostFill, swap_receipt_line_product)

D = Decimal
Q4 = D("0.0001")
Q2 = D("0.01")


def q4(x):
    return D(x).quantize(Q4, ROUND_HALF_UP)


class Ref:
    """Independent perpetual weighted-average model for one product."""

    def __init__(self):
        self.qty = 0
        self.avg = D("0")
        self.history = []            # avg before each inflow, for roll-back to zero

    def inflow(self, qty, cost):
        self.history.append(self.avg)
        if self.qty <= 0:
            self.avg = q4(cost)
        else:
            self.avg = q4((D(self.qty) * self.avg + D(qty) * D(cost)) / D(self.qty + qty))
        self.qty += qty

    def outflow(self, qty):
        self.qty -= qty              # average unchanged

    def rollback(self, qty, cost, before=None):
        remaining = self.qty - qty
        if remaining > 0:
            self.avg = max(D("0"), q4((D(self.qty) * self.avg - D(qty) * D(cost)) / D(remaining)))
        else:
            self.avg = before if before is not None else self.avg
        self.qty = remaining


def landed(lines, freight):
    """{line_id: landed unit cost} the way Receipt.post allocates it."""
    merch = sum(D(q) * D(c) for _, q, c in lines)
    out = {}
    for lid, q, c in lines:
        share = (D(freight) * D(q) * D(c) / merch) if merch > 0 else D("0")
        out[lid] = q4((D(q) * D(c) + share) / D(q))
    return out


class CostIntegrityBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("cost", password="x")
        self.sup = Supplier.objects.create(name="Tradepost")

    def product(self, sku):
        return Product.objects.create(sku=sku, name=f"Product {sku}", default_price=D("1"))

    def check(self, product, ref, where=""):
        product.refresh_from_db()
        moves = sum(m.qty_delta for m in product.movements.all())
        self.assertEqual(product.qty_on_hand, ref.qty, f"{where}: qty")
        self.assertEqual(product.qty_on_hand, moves, f"{where}: qty vs movements")
        if ref.qty > 0:
            self.assertEqual(product.avg_cost, ref.avg, f"{where}: avg")
        avg, qty, steps = product.replay_cost_history()
        self.assertEqual(qty, product.qty_on_hand, f"{where}: replay qty")
        if ref.qty > 0:
            self.assertEqual(avg, product.avg_cost, f"{where}: replay avg")
        bad = [s for s in steps if s["mismatch"]]
        self.assertFalse(bad, f"{where}: replay disagrees at {bad[0]['movement'] if bad else ''}: {bad[0]['why'] if bad else ''}")

    def receive(self, lines, freight="0", duties="0"):
        """lines = [(product, qty, unit_cost)] -> posted receipt, {product: landed}"""
        r = Receipt.objects.create(supplier=self.sup, freight_cost=D(freight), duties_cost=D(duties))
        made = []
        for p, qty, cost in lines:
            made.append((ReceiptLine.objects.create(receipt=r, product=p, qty=qty, unit_cost=D(cost)), qty, D(cost)))
        r.post(user=self.user)
        land = landed([(l.pk, q, c) for l, q, c in made], D(freight) + D(duties))
        return r, {l.product_id: land[l.pk] for l, _, _ in made}


# ---------------------------------------------------------------------------
class TradepostToInventoryTests(CostIntegrityBase):
    """Fills -> supplier order -> received: quantities and averages."""

    def _fill(self, eid, product_name, qty, unit_cost, order="TPST-1", config="cfg-1", disputed=False):
        return TradepostFill.objects.create(execution_id=eid, order_number=order, config_id=config, quantity=qty,
                                            unit_cost=D(unit_cost), product_name=product_name, disputed=disputed,
                                            executed_at=timezone.now())

    def test_two_fills_same_product_average_into_stock(self):
        from inventory.tradepost import build_receipt
        p = self.product("NT-FIFA"); p.tradepost_config_id = "cfg-1"; p.save()
        ref = Ref()
        f1 = self._fill("e1", "National Treasures", 2, "2600.00")
        f2 = self._fill("e2", "National Treasures", 1, "2650.00", order="TPST-2")
        rcv, new_products = build_receipt([f1, f2], self.user, Receipt, ReceiptLine, Product, Supplier)
        self.assertEqual(new_products, 0)
        self.assertEqual(rcv.total_qty, 3)
        self.assertEqual(rcv.merchandise_total, D("7850.00"))
        rcv.post(user=self.user)
        ref.inflow(2, "2600"); ref.inflow(1, "2650")
        self.check(p, ref, "two fills received")
        self.assertEqual(p.avg_cost, q4(D("7850") / 3))
        # another order later at a different price
        f3 = self._fill("e3", "National Treasures", 3, "2500.00", order="TPST-3")
        rcv2, _ = build_receipt([f3], self.user, Receipt, ReceiptLine, Product, Supplier)
        rcv2.post(user=self.user)
        ref.inflow(3, "2500")
        self.check(p, ref, "third fill")
        # perpetual average: rounded to 4 dp at each step, so compare step-wise, not against one big division
        self.assertEqual(p.avg_cost, q4((3 * q4(D("7850") / 3) + 3 * D("2500")) / 6))

    def test_disputed_fill_uses_original_price_then_adjustment_fixes_it(self):
        from inventory.tradepost import build_receipt
        p = self.product("DISP"); p.tradepost_config_id = "cfg-1"; p.save()
        ref = Ref()
        f = self._fill("e1", "Disputed case", 2, "1737.37", disputed=True)
        rcv, _ = build_receipt([f], self.user, Receipt, ReceiptLine, Product, Supplier)
        rcv.post(user=self.user)
        ref.inflow(2, "1737.37")
        self.check(p, ref, "disputed received at original price")
        # dispute settles: one box refunded and returned
        line = rcv.lines.get()
        ReceiptAdjustment.create_and_apply(receipt=rcv, line=line, kind="return", qty=1, credit_amount=D("1737.37"), user=self.user)
        ref.rollback(1, "1737.37")
        self.check(p, ref, "after return")
        self.assertEqual(p.avg_cost, D("1737.3700"))

    def test_fill_with_freight_added_on_the_order(self):
        from inventory.tradepost import build_receipt
        p = self.product("FRT"); p.tradepost_config_id = "cfg-1"; p.save()
        f = self._fill("e1", "Bundle case", 4, "1500.00")
        rcv, _ = build_receipt([f], self.user, Receipt, ReceiptLine, Product, Supplier)
        rcv.freight_cost = D("60.00"); rcv.save()
        rcv.post(user=self.user)
        ref = Ref(); ref.inflow(4, "1515")          # (4×1500 + 60)/4
        self.check(p, ref, "freight on tradepost order")
        self.assertEqual(rcv.lines.get().landed_unit_cost, D("1515.0000"))


class ReceiptPathTests(CostIntegrityBase):
    def test_freight_allocated_by_merch_value_across_products(self):
        a, b = self.product("A"), self.product("B")
        ra, rb = Ref(), Ref()
        _, land = self.receive([(a, 10, "100"), (b, 5, "40")], freight="24", duties="0")
        # merch 1000 + 200 = 1200 → freight share 20 / 4 → landed 102 / 40.8
        self.assertEqual(land[a.pk], D("102.0000")); self.assertEqual(land[b.pk], D("40.8000"))
        ra.inflow(10, land[a.pk]); rb.inflow(5, land[b.pk])
        self.check(a, ra, "A"); self.check(b, rb, "B")

    def test_sales_between_receipts_do_not_move_the_average(self):
        p = self.product("S"); ref = Ref()
        _, l1 = self.receive([(p, 10, "100")]); ref.inflow(10, l1[p.pk]); self.check(p, ref, "r1")
        p.apply_movement(movement_type="sale", qty_delta=-4); ref.outflow(4); self.check(p, ref, "sale")
        _, l2 = self.receive([(p, 6, "130")], freight="12"); ref.inflow(6, l2[p.pk]); self.check(p, ref, "r2")
        self.assertEqual(p.avg_cost, q4((6 * D("100") + 6 * D("132")) / 12))

    def test_unreceive_fix_rereceive_including_to_zero_and_after_sales(self):
        p = self.product("U"); ref = Ref()
        r, l = self.receive([(p, 2, "2000")]); ref.inflow(2, l[p.pk]); self.check(p, ref, "wrong")
        before = ref.history[-1]
        r.unpost(user=self.user); ref.rollback(2, l[p.pk], before=before); self.check(p, ref, "undo to zero")
        line = r.lines.get(); line.unit_cost = D("2600"); line.save()
        r.post(user=self.user); ref.inflow(2, "2600"); self.check(p, ref, "fixed")
        self.assertEqual(p.avg_cost, D("2600.0000"))
        # second order, sell one, undo the second order, re-receive it
        r2, l2 = self.receive([(p, 3, "2587.6667")], freight="37"); ref.inflow(3, l2[p.pk]); self.check(p, ref, "r2")
        self.assertEqual(p.avg_cost, D("2600.0000"))
        p.apply_movement(movement_type="sale", qty_delta=-1); ref.outflow(1); self.check(p, ref, "sold 1")
        r2.unpost(user=self.user); ref.rollback(3, l2[p.pk]); self.check(p, ref, "undo r2 after a sale")
        self.assertEqual(p.avg_cost, D("2600.0000"))
        r2.post(user=self.user); ref.inflow(3, l2[p.pk]); self.check(p, ref, "re-receive r2")
        # can't undo once more than on hand were sold
        p.apply_movement(movement_type="sale", qty_delta=-3); ref.outflow(3)
        with self.assertRaises(ValidationError):
            r2.unpost(user=self.user)
        self.check(p, ref, "refused undo leaves things intact")

    def test_partial_receive_then_short_order_received_later(self):
        p = self.product("PR"); ref = Ref()
        r = Receipt.objects.create(supplier=self.sup, freight_cost=D("30"))
        line = ReceiptLine.objects.create(receipt=r, product=p, qty=6, unit_cost=D("100"))
        short = r.receive_partially({line.pk: 5}, user=self.user)
        ref.inflow(5, q4((5 * D("100") + 30) / 5))          # freight stays with the shipment that arrived
        self.check(p, ref, "partial")
        self.assertEqual(p.avg_cost, D("106.0000"))
        short.post(user=self.user); ref.inflow(1, "100")
        self.check(p, ref, "short received")
        self.assertEqual(p.avg_cost, D("105.0000"))

    def test_damaged_write_off_and_return_with_undo_and_erase(self):
        p = self.product("DR"); ref = Ref()
        StockAdjustment.create_and_apply(product=p, qty_delta=10, reason="opening", unit_cost=D("100")); ref.inflow(10, "100")
        r, l = self.receive([(p, 10, "120")], freight="20"); ref.inflow(10, l[p.pk]); self.check(p, ref, "received")
        line = r.lines.get()
        dmg = ReceiptAdjustment.create_and_apply(receipt=r, line=line, kind="damaged", qty=2, credit_amount=D("50"), user=self.user)
        ref.outflow(2); self.check(p, ref, "damaged (avg unchanged)")
        ret = ReceiptAdjustment.create_and_apply(receipt=r, line=line, kind="return", qty=5, credit_amount=D("600"), user=self.user)
        ref.rollback(5, l[p.pk]); self.check(p, ref, "return rolls back")
        ret.undo(user=self.user); ref.inflow(5, l[p.pk]); self.check(p, ref, "undo return")
        ret.erase(user=self.user)                              # adjacent pair removed from the ledger; nothing changes
        self.check(p, ref, "erased pair")
        dmg.undo(user=self.user); ref.inflow(2, p.avg_cost); self.check(p, ref, "undo damaged (back at avg)")
        # the return pair between them is gone now, so this pair is adjacent too and can be erased
        dmg.erase(user=self.user)
        self.check(p, ref, "both pairs erased")
        self.assertEqual(p.movements.count(), 2)               # opening + receipt only

    def test_moving_a_line_to_the_right_product(self):
        wrong, right = self.product("HANGER"), self.product("BLASTER")
        rw, rr = Ref(), Ref()
        StockAdjustment.create_and_apply(product=wrong, qty_delta=2, reason="opening", unit_cost=D("20")); rw.inflow(2, "20")
        StockAdjustment.create_and_apply(product=right, qty_delta=1, reason="opening", unit_cost=D("50")); rr.inflow(1, "50")
        r, l = self.receive([(wrong, 6, "40")], freight="6"); rw.inflow(6, l[wrong.pk]); self.check(wrong, rw, "wrong product")
        swap_receipt_line_product(r.lines.get(), right, user=self.user)
        rw.rollback(6, l[wrong.pk]); rr.inflow(6, l[wrong.pk])
        self.check(wrong, rw, "wrong after move"); self.check(right, rr, "right after move")
        self.assertEqual(wrong.avg_cost, D("20.0000"))

    def test_credit_memo_restock_and_void(self):
        from customers.models import Customer, ResaleCertificate
        from invoicing.models import CreditMemo, CreditMemoLine, Invoice
        from orders.models import POLine, PurchaseOrder
        from datetime import timedelta
        p = self.product("CM"); ref = Ref()
        _, l = self.receive([(p, 10, "40")]); ref.inflow(10, l[p.pk])
        c = Customer.objects.create(business_name="Shop")
        ResaleCertificate.objects.create(customer=c, certificate_number="X", issuing_state="FL",
                                         expiration_date=timezone.localdate() + timedelta(days=30))
        po = PurchaseOrder.objects.create(customer=c)
        POLine.objects.create(po=po, product=p, qty_ordered=4, unit_price=D("100"))
        po.confirm(); po.finalize(user=self.user); ref.outflow(4); self.check(p, ref, "sold 4")
        inv = Invoice.build_from_pos([po])
        memo = CreditMemo.objects.create(invoice=inv, customer=c)
        CreditMemoLine.objects.create(credit_memo=memo, invoice_line=inv.lines.get(), product=p, description="back", qty=3,
                                      sold_unit_price=D("100"), unit_price=D("100"), restock=True, cost_snapshot=l[p.pk])
        memo.apply(user=self.user); self.check(p, ref, "credit applied, nothing back yet")
        # the average moved on since the sale: a new receipt at a higher price
        _, l2 = self.receive([(p, 6, "70")]); ref.inflow(6, l2[p.pk]); self.check(p, ref, "newer stock dearer")
        memo.receive_returns(user=self.user); ref.inflow(3, l[p.pk]); self.check(p, ref, "restocked at the OLD cost snapshot rolls the average")
        self.assertNotEqual(l[p.pk], p.avg_cost)
        memo.void(user=self.user); ref.rollback(3, l[p.pk]); self.check(p, ref, "void takes them back out")


class RandomisedCostTests(CostIntegrityBase):
    """A few hundred mixed operations in a fixed random order; the app must
    agree with the reference after every one."""

    def test_random_sequences(self):
        for seed in (20261207, 7, 99):
            self._run(seed)

    def _run(self, seed):
        rnd = random.Random(seed)
        products = [self.product(f"R{seed}-{i}") for i in range(3)]
        refs = {p.pk: Ref() for p in products}
        posted = []           # (receipt, {product_id: landed}, {line_id: (product, qty, landed)})
        for step in range(300):
            op = rnd.choice(["receive", "receive", "receive", "sale", "sale", "unpost", "damage", "return", "adjust_in", "swap"])
            where = f"seed {seed} step {step} {op}"
            if op == "receive":
                picks = rnd.sample(products, rnd.randint(1, 2))
                lines = [(p, rnd.randint(1, 8), str(rnd.choice([D("37.04"), D("120"), D("1288.76"), D("2600"), D("9.99"), D("1737.37")]))) for p in picks]
                freight = str(rnd.choice([D("0"), D("0"), D("12.50"), D("37"), D("100")]))
                r, land = self.receive(lines, freight=freight)
                details = {l.pk: (l.product, l.qty, land[l.product_id]) for l in r.lines.all()}
                for p, qty, _ in lines:
                    refs[p.pk].inflow(qty, land[p.pk])
                posted.append((r, land, details))
            elif op == "sale":
                p = rnd.choice(products); p.refresh_from_db()
                if p.qty_on_hand <= 0:
                    continue
                qty = rnd.randint(1, p.qty_on_hand)
                p.apply_movement(movement_type="sale", qty_delta=-qty); refs[p.pk].outflow(qty)
            elif op == "unpost" and posted:
                r, land, details = rnd.choice(posted)
                r.refresh_from_db()
                if not r.posted or any(not a.reversed for a in r.adjustments.all()):
                    continue
                ok = all(Product.objects.get(pk=p.pk).qty_on_hand >= qty for p, qty, _ in details.values())
                if not ok:
                    with self.assertRaises(ValidationError):
                        r.unpost(user=self.user)
                    continue
                # reference: roll each line back; "before" = avg before that receipt's inflow (zero case)
                befores = {}
                for p, qty, lcost in details.values():
                    ref = refs[p.pk]
                    befores[p.pk] = ref.history[-1] if ref.history else ref.avg
                r.unpost(user=self.user)
                for p, qty, lcost in details.values():
                    refs[p.pk].rollback(qty, lcost, before=befores[p.pk])
                r.post(user=self.user)                          # straight back in (cost unchanged)
                for p, qty, lcost in details.values():
                    refs[p.pk].inflow(qty, lcost)
            elif op in ("damage", "return") and posted:
                r, land, details = rnd.choice(posted)
                r.refresh_from_db()
                if not r.posted:
                    continue
                line = rnd.choice(list(r.lines.filter(is_deleted=False)))
                p = line.product; p.refresh_from_db()
                already = sum(a.qty for a in line.adjustments.all() if not a.reversed)
                room = min(line.qty - already, p.qty_on_hand)
                if room <= 0:
                    continue
                qty = rnd.randint(1, room)
                ReceiptAdjustment.create_and_apply(receipt=r, line=line, kind="damaged" if op == "damage" else "return",
                                                   qty=qty, credit_amount=D("0"), user=self.user)
                if op == "damage":
                    refs[p.pk].outflow(qty)
                else:
                    refs[p.pk].rollback(qty, line.landed_unit_cost)
            elif op == "adjust_in":
                p = rnd.choice(products)
                qty, cost = rnd.randint(1, 5), str(rnd.choice([D("50"), D("77.77"), D("2600")]))
                StockAdjustment.create_and_apply(product=p, qty_delta=qty, reason="opening", unit_cost=D(cost))
                refs[p.pk].inflow(qty, cost)
            elif op == "swap" and posted:
                r, land, details = rnd.choice(posted)
                r.refresh_from_db()
                if not r.posted:
                    continue
                line = rnd.choice(list(r.lines.filter(is_deleted=False)))
                if any(not a.reversed for a in line.adjustments.all()):
                    continue
                old = line.product; old.refresh_from_db()
                if old.qty_on_hand < line.qty:
                    continue
                new = rnd.choice([x for x in products if x.pk != old.pk])
                lcost = line.landed_unit_cost
                before_old = refs[old.pk].history[-1] if refs[old.pk].history else refs[old.pk].avg
                swap_receipt_line_product(line, new, user=self.user)
                refs[old.pk].rollback(line.qty, lcost, before=before_old)
                refs[new.pk].inflow(line.qty, lcost)
                details[line.pk] = (new, line.qty, lcost)
            else:
                continue
            for p in products:
                self.check(p, refs[p.pk], where)
