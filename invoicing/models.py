"""
Invoices (single-PO or consolidated multi-PO), credit memos / returns.
"""
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

from core.models import CompanySettings, NumberSequence, SoftDeleteModel, log_activity

CENTS = Decimal("0.01")


class Invoice(SoftDeleteModel):
    OPEN, PARTIAL, PAID, VOID = "open", "partial", "paid", "void"
    STATUS_CHOICES = [(OPEN, "Open"), (PARTIAL, "Partially paid"),
                      (PAID, "Paid"), (VOID, "Void")]

    number = models.CharField(max_length=30, unique=True, db_index=True)
    customer = models.ForeignKey("customers.Customer", on_delete=models.PROTECT,
                                 related_name="invoices")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=OPEN, db_index=True)

    date = models.DateField(default=timezone.localdate)
    due_date = models.DateField()
    terms = models.CharField(max_length=20, default="net30")

    # Bill-to / ship-to snapshots (immutable even if customer later edited)
    bill_to = models.TextField(blank=True)
    ship_to = models.TextField(blank=True)

    # Money — stored, not recomputed, so history never shifts
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    discount_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    shipping_charge = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # platform fees you paid on the orders behind this invoice (not billed; off the profit)
    selling_fees = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    selling_fee_note = models.CharField(max_length=100, blank=True)
    tax_rate = models.DecimalField(max_digits=6, decimal_places=3, default=0)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax_overridden = models.BooleanField(
        default=False, help_text="Tax amount was manually overridden on this invoice")
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    notes = models.TextField(blank=True)
    # Opening-balance transfers / AR corrections: real receivables, but NOT
    # revenue earned this period — excluded from P&L, profit and tax reports.
    is_ar_adjustment = models.BooleanField(default=False)
    # Preorder invoices are cut before the goods ship. The sale is final when
    # the deal is made: revenue and profit count on the invoice date, with the
    # cost ESTIMATED from the incoming supplier order until the units ship,
    # when the real average cost replaces it. ``revenue_date`` == ``date``.
    is_preorder = models.BooleanField(default=False)
    preorder_fulfilled_at = models.DateTimeField(null=True, blank=True)
    revenue_date = models.DateField(null=True, blank=True, db_index=True)
    emailed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="invoices_created")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        return f"{self.number} — {self.customer.business_name} (${self.total})"

    def save(self, *args, **kwargs):
        self.revenue_date = self.date
        if not self.number:
            self.number = NumberSequence.next_for("invoice")
        if not self.due_date:
            self.due_date = self.date + timedelta(days=self.customer.term_days)
        super().save(*args, **kwargs)

    # --- money ---------------------------------------------------------------
    @property
    def amount_paid(self):
        agg = self.payment_applications.filter(payment__is_deleted=False).aggregate(
            t=models.Sum("amount"))
        return agg["t"] or Decimal("0.00")

    @property
    def amount_credited(self):
        agg = self.credit_memos.filter(is_deleted=False, status="applied").aggregate(
            t=models.Sum("total"))
        return agg["t"] or Decimal("0.00")

    @property
    def amount_refunded(self):
        """Credit on this invoice that was paid back out (refund) or moved to
        another invoice (store credit) — it no longer reduces this balance."""
        from payments.models import Payment, Refund
        memos = self.credit_memos.filter(is_deleted=False, status="applied")
        refunds = Refund.objects.filter(is_deleted=False, credit_memo__in=memos).aggregate(
            t=models.Sum("amount"))["t"] or Decimal("0.00")
        moved = Payment.objects.filter(is_deleted=False, credit_memo__in=memos).aggregate(
            t=models.Sum("amount"))["t"] or Decimal("0.00")
        return refunds + moved

    @property
    def balance_due(self):
        if self.status == self.VOID:
            return Decimal("0.00")
        return self.total - self.amount_paid - self.amount_credited + self.amount_refunded

    @property
    def customer_credit(self):
        """Credit sitting on this invoice (paid, then goods returned) that could
        be refunded or used on another invoice."""
        return max(Decimal("0.00"), -self.balance_due)

    @property
    def is_overdue(self):
        return self.balance_due > 0 and self.due_date < timezone.localdate()

    @property
    def days_past_due(self):
        return max(0, (timezone.localdate() - self.due_date).days)

    @property
    def po_numbers(self):
        return sorted({l.po.number for l in self.lines.filter(is_deleted=False) if l.po_id})

    def refresh_status(self):
        if self.status == self.VOID:
            return
        bal = self.balance_due
        if bal <= 0:
            self.status = self.PAID
        elif self.amount_paid > 0 or self.amount_credited > 0:
            self.status = self.PARTIAL
        else:
            self.status = self.OPEN
        self.save(update_fields=["status"])

    def compute_totals(self, tax_amount_override=None):
        """Recompute stored totals from lines. Call while drafting only."""
        lines = list(self.lines.filter(is_deleted=False))
        subtotal = sum((l.line_total for l in lines), Decimal("0.00"))
        self.subtotal = subtotal
        taxable = subtotal + self.shipping_charge
        if tax_amount_override is not None:
            self.tax_amount = Decimal(tax_amount_override).quantize(CENTS)
            self.tax_overridden = True
        else:
            self.tax_amount = (taxable * self.tax_rate / Decimal("100")).quantize(CENTS, ROUND_HALF_UP)
        self.total = subtotal + self.shipping_charge + self.tax_amount
        self.save(update_fields=["subtotal", "tax_amount", "tax_overridden", "total"])

    # --- profit (admin only in UI) --------------------------------------------
    @property
    def cogs(self):
        total = Decimal("0.00")
        for line in self.lines.filter(is_deleted=False):
            if line.cost_snapshot is not None:
                total += (Decimal(line.qty) * line.cost_snapshot)
        return total.quantize(CENTS, ROUND_HALF_UP)

    @property
    def gross_profit(self):
        return self.subtotal - self.cogs

    @property
    def profit_after_fees(self):
        return (self.gross_profit - self.selling_fees).quantize(CENTS, ROUND_HALF_UP)

    # --- builders --------------------------------------------------------------
    @classmethod
    def build_from_pos(cls, pos, user=None, shipping_charge=None, tax_rate=None,
                       tax_amount_override=None, notes=""):
        """
        Create one invoice from one or more FINALIZED POs of the same customer.
        Line groups keep their PO reference.

        Tax rule: a customer with a VALID resale certificate is invoiced at 0%
        no matter what the PO's tax checkbox says — the certificate wins.
        Without a valid certificate the PO's rate applies. An explicit
        ``tax_rate`` or ``tax_amount_override`` argument beats both.
        """
        pos = list(pos)
        if not pos:
            raise ValidationError("No POs given.")
        customer = pos[0].customer
        if any(po.customer_id != customer.pk for po in pos):
            raise ValidationError("All POs on one invoice must belong to the same customer.")
        preorder_pos = []
        for po in pos:
            if po.preorder_invoice is not None:
                raise ValidationError(f"{po.number} was already invoiced as a preorder "
                                      f"({po.preorder_invoice.number}).")
            # Invoiceable: FINALIZED, or already SHIPPED/delivered but never
            # billed (local deliveries can ship before the invoice is cut),
            # or a confirmed PREORDER billed ahead of shipping.
            if po.status == po.SHIPPED:
                if po.has_live_invoice:
                    raise ValidationError(f"{po.number} is already invoiced.")
            elif po.is_preorder and po.status in (po.CONFIRMED, po.PICKING, po.PICKED):
                preorder_pos.append(po)
            elif po.status != po.FINALIZED:
                raise ValidationError(f"{po.number} is not finalized.")

        settings_row = CompanySettings.get()
        with transaction.atomic():
            ship_to_text = ""
            if pos[0].ship_to:
                ship_to_text = pos[0].ship_to.as_text()
            bill_parts = [customer.business_name, customer.billing_line1,
                          customer.billing_line2,
                          f"{customer.billing_city}, {customer.billing_state} {customer.billing_zip}"]
            invoice = cls.objects.create(
                customer=customer,
                # any unshipped preorder on it makes the whole invoice a preorder:
                # the customer owes it now, revenue counts when the last order ships
                is_preorder=bool(preorder_pos),
                date=timezone.localdate(),
                due_date=timezone.localdate() + timedelta(days=customer.term_days),
                terms=customer.payment_terms,
                bill_to="\n".join(p for p in bill_parts if p and p.strip(", ")),
                ship_to=ship_to_text,
                selling_fees=sum((po.selling_fee for po in pos), Decimal("0.00")),
                selling_fee_note=", ".join(sorted({po.selling_fee_note for po in pos if po.selling_fee_note}))[:100],
                shipping_charge=(shipping_charge if shipping_charge is not None
                                 else sum((po.shipping_charge for po in pos if po.charge_shipping),
                                          Decimal("0.00"))),
                tax_rate=(tax_rate if tax_rate is not None
                          else Decimal("0") if customer.has_valid_certificate
                          else (pos[0].tax_rate if pos[0].charge_tax else Decimal("0"))),
                notes=notes,
                created_by=user if getattr(user, "is_authenticated", False) else None,
            )
            for po in pos:
                ahead = po in preorder_pos
                for line in po.live_lines.select_related("product"):
                    qty = line.qty_ordered if ahead else line.fulfilled_qty   # nothing picked yet on a preorder
                    if qty <= 0:
                        continue
                    est = line.product.expected_unit_cost if ahead else None
                    InvoiceLine.objects.create(
                        invoice=invoice, po=po, product=line.product,
                        description=line.description or line.product.name,
                        qty=qty, unit_price=line.unit_price,
                        discount_pct=line.discount_pct,
                        # a preorder line is costed at the expected landed cost of the
                        # incoming units until it ships, then at the real average
                        cost_snapshot=est if ahead else line.cost_snapshot,
                        cost_estimate=est, cost_is_estimate=ahead)
                if not ahead:
                    po.mark_invoiced()
            invoice.compute_totals(tax_amount_override=tax_amount_override)
            log_activity(user, "invoice_created", invoice,
                         note=f"From POs: {', '.join(p.number for p in pos)}"
                              + (" (preorder — ships when stock arrives)" if preorder_pos else ""))
            return invoice

    @property
    def awaiting_fulfilment(self):
        return self.is_preorder and self.preorder_fulfilled_at is None and self.status != self.VOID

    @classmethod
    def build_preorder(cls, po, user=None, **kw):
        """Bill a confirmed preorder ahead of shipping — the same consolidated
        flow as any order (see ``build_from_pos``); kept as a one-order shortcut."""
        if not po.is_preorder or po.status not in (po.CONFIRMED, po.PICKING, po.PICKED):
            raise ValidationError(f"{po.number} is not a confirmed preorder.")
        return cls.build_from_pos([po], user=user, **kw)

    def fulfill_preorder(self, po, user=None):
        """The preorder shipped: copy the real cost onto each line and start
        recognizing revenue on this date. Quantities that shipped short are
        left for a credit memo (the invoice already went to the customer)."""
        if not self.is_preorder or self.preorder_fulfilled_at:
            return
        by_product = {l.product_id: l for l in po.live_lines}
        for il in self.lines.filter(is_deleted=False, po=po):
            src = by_product.get(il.product_id)
            if src is not None and src.cost_snapshot is not None:
                il.cost_snapshot = src.cost_snapshot
                il.cost_is_estimate = False
                il.save(update_fields=["cost_snapshot", "cost_is_estimate"])
        # other orders on this invoice still waiting? then the revenue stays deferred
        from orders.models import PurchaseOrder
        still_waiting = (PurchaseOrder.objects.filter(
            invoice_lines__invoice=self, invoice_lines__is_deleted=False, is_deleted=False,
            is_preorder=True, status__in=[PurchaseOrder.CONFIRMED, PurchaseOrder.PICKING, PurchaseOrder.PICKED])
            .exclude(pk=po.pk).exists())
        if still_waiting:
            log_activity(user, "preorder_part_shipped", self, note=f"{po.number} shipped; other orders still waiting")
            return
        self.preorder_fulfilled_at = timezone.now()
        self.save(update_fields=["preorder_fulfilled_at"])
        log_activity(user, "preorder_fulfilled", self, note=f"{po.number} shipped; costs now actual")

    def unfulfill_preorder(self, user=None, po=None):
        """Un-finalize repair path: the goods went back into stock, so the
        revenue is deferred again and the costs are cleared."""
        if not self.is_preorder:
            return
        # back to the estimate until it ships again
        qs = self.lines.filter(is_deleted=False, po=po) if po is not None else self.lines.filter(is_deleted=False)
        for il in qs:
            il.cost_snapshot = il.cost_estimate
            il.cost_is_estimate = True
            il.save(update_fields=["cost_snapshot", "cost_is_estimate"])
        self.preorder_fulfilled_at = None
        self.save(update_fields=["preorder_fulfilled_at"])
        log_activity(user, "preorder_unfulfilled", self)

    @classmethod
    def build_manual(cls, customer, user=None, shipping_charge=None,
                     tax_rate=None, notes=""):
        """Create an empty invoice with NO purchase order — a direct AR
        charge (storage fees, adjustments, one-off sales). Line items are
        then added with ``add_manual_line``.

        Tax follows the same rule as PO invoices: a valid resale
        certificate forces 0%; otherwise the company default rate applies
        unless an explicit ``tax_rate`` is passed."""
        settings_row = CompanySettings.get()
        bill_parts = [customer.business_name, customer.billing_line1,
                      customer.billing_line2,
                      f"{customer.billing_city}, {customer.billing_state} {customer.billing_zip}"]
        invoice = cls.objects.create(
            customer=customer,
            date=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=customer.term_days),
            terms=customer.payment_terms,
            bill_to="\n".join(p for p in bill_parts if p and p.strip(", ")),
            shipping_charge=shipping_charge or Decimal("0.00"),
            tax_rate=(tax_rate if tax_rate is not None          # explicit wins
                      else Decimal("0") if customer.has_valid_certificate
                      else settings_row.default_tax_rate),
            notes=notes,
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )
        invoice.compute_totals()
        log_activity(user, "invoice_created", invoice, note="Manual invoice (no PO)")
        return invoice

    def add_manual_line(self, *, description, qty, unit_price, unit_cost=None,
                        category_name="", user=None):
        """Add a one-off item that isn't in inventory (fees, supplies,
        singles/breaks sold ad hoc). Price + cost are entered by hand;
        the category (created on the fly if new) feeds the
        profit-by-category report. Recomputes totals, honoring an
        existing manual tax override."""
        if self.status == self.VOID:
            raise ValidationError("Can't add items to a void invoice.")
        if self.amount_paid > 0:
            raise ValidationError("This invoice already has payments applied — "
                                  "issue a new invoice for extra items instead.")
        category = None
        category_name = (category_name or "").strip()
        if category_name:
            from inventory.models import Category
            category = Category.all_objects.filter(name__iexact=category_name).first()
            if category is None:
                category = Category.objects.create(name=category_name)
            elif category.is_deleted:
                category.is_deleted = False
                category.save(update_fields=["is_deleted"])
        line = InvoiceLine.objects.create(
            invoice=self, description=description, qty=qty,
            unit_price=Decimal(unit_price),
            cost_snapshot=Decimal(unit_cost) if unit_cost not in (None, "") else None,
            category=category, is_manual=True)
        self.compute_totals(
            tax_amount_override=self.tax_amount if self.tax_overridden else None)
        log_activity(user, "invoice_manual_line", self,
                     note=f"{description} x{qty} @ ${unit_price}"
                          + (f" [{category_name}]" if category_name else ""))
        return line

    def remove_manual_line(self, line_id, user=None):
        """Remove a manual line while the invoice is still unpaid."""
        if self.amount_paid > 0:
            raise ValidationError("This invoice has payments applied.")
        line = self.lines.get(pk=line_id, is_manual=True, is_deleted=False)
        line.delete(user=user)
        self.compute_totals(
            tax_amount_override=self.tax_amount if self.tax_overridden else None)
        log_activity(user, "invoice_manual_line_removed", self, note=line.description)

    def void(self, user=None, reason=""):
        if self.amount_paid > 0:
            raise ValidationError("Cannot void an invoice with payments applied. "
                                  "Unapply the payments first.")
        with transaction.atomic():
            self.status = self.VOID
            self.save(update_fields=["status"])
            # Release the POs so they can be re-invoiced (or un-finalized).
            pos = {l.po for l in self.lines.filter(is_deleted=False) if l.po_id}
            for po in pos:
                if po.status == po.INVOICED:
                    po.status = po.FINALIZED
                    po.save(update_fields=["status"])
            log_activity(user, "invoice_voided", self, note=reason)


class InvoiceLine(SoftDeleteModel):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    po = models.ForeignKey("orders.PurchaseOrder", null=True, blank=True,
                           on_delete=models.SET_NULL, related_name="invoice_lines")
    product = models.ForeignKey("inventory.Product", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="invoice_lines")
    description = models.CharField(max_length=250)
    qty = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    discount_pct = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    cost_snapshot = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    # Preorders: the expected cost used when the sale was booked (kept so the
    # books can reverse exactly what they accrued) and whether cost_snapshot
    # is still that estimate rather than the real average at shipping
    cost_estimate = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    cost_is_estimate = models.BooleanField(default=False)
    # For MANUAL (one-off) lines: no product, so the category lives on the
    # line itself — this is what feeds the profit-by-category report.
    category = models.ForeignKey("inventory.Category", null=True, blank=True,
                                 on_delete=models.SET_NULL, related_name="invoice_lines")
    is_manual = models.BooleanField(default=False)

    class Meta:
        ordering = ["po_id", "id"]

    def __str__(self):
        return f"{self.invoice.number}: {self.description} x{self.qty}"

    @property
    def effective_unit_price(self):
        """Per-unit price the customer actually paid (after the line discount)."""
        price = self.unit_price
        if self.discount_pct:
            price = price * (Decimal("100") - self.discount_pct) / Decimal("100")
        return price.quantize(CENTS, ROUND_HALF_UP)

    @property
    def qty_credited(self):
        return sum(cl.qty for cl in self.credit_lines.filter(is_deleted=False, credit_memo__is_deleted=False)
                   .exclude(credit_memo__status="void"))

    @property
    def qty_returnable(self):
        return max(0, self.qty - self.qty_credited)

    @property
    def line_total(self):
        gross = Decimal(self.qty) * self.unit_price
        if self.discount_pct:
            gross = gross * (Decimal("100") - self.discount_pct) / Decimal("100")
        return gross.quantize(CENTS, ROUND_HALF_UP)

    @property
    def cost_estimate_total(self):
        if self.cost_estimate is None:
            return Decimal("0")
        return (Decimal(self.qty) * self.cost_estimate).quantize(CENTS, ROUND_HALF_UP)

    @property
    def line_profit(self):
        if self.cost_snapshot is None:
            return None
        return self.line_total - (Decimal(self.qty) * self.cost_snapshot).quantize(CENTS, ROUND_HALF_UP)


def Product_all(product):
    from inventory.models import Product
    return Product.all_objects.get(pk=product.pk).qty_on_hand


class CreditMemo(SoftDeleteModel):
    DRAFT, APPLIED, VOID = "draft", "applied", "void"
    STATUS_CHOICES = [(DRAFT, "Draft"), (APPLIED, "Applied"), (VOID, "Void")]

    number = models.CharField(max_length=30, unique=True)
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="credit_memos")
    customer = models.ForeignKey("customers.Customer", on_delete=models.PROTECT,
                                 related_name="credit_memos")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT)
    date = models.DateField(default=timezone.localdate)
    reason = models.CharField(max_length=250, blank=True)
    restocking_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text="Restocking fee kept back: credit = sold price × (100 − this)%")
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    received_at = models.DateTimeField(
        null=True, blank=True, help_text="When the returned goods came back and were restocked")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        return f"{self.number} against {self.invoice.number} (${self.total})"

    # --- returned goods -------------------------------------------------------
    @property
    def qty_expected_back(self):
        return sum(l.qty for l in self.lines.filter(is_deleted=False, restock=True))

    @property
    def qty_received_back(self):
        return sum(l.received_qty for l in self.lines.filter(is_deleted=False, restock=True))

    @property
    def qty_awaiting_return(self):
        return self.qty_expected_back - self.qty_received_back

    @property
    def awaiting_return(self):
        return self.status == self.APPLIED and self.received_at is None and self.qty_expected_back > 0

    # --- money --------------------------------------------------------------------
    @property
    def refunded_amount(self):
        from payments.models import Refund
        return Refund.objects.filter(is_deleted=False, credit_memo=self).aggregate(
            t=models.Sum("amount"))["t"] or Decimal("0.00")

    @property
    def transferred_amount(self):
        from payments.models import Payment
        return Payment.objects.filter(is_deleted=False, credit_memo=self).aggregate(
            t=models.Sum("amount"))["t"] or Decimal("0.00")

    @property
    def credit_available(self):
        """What is still owed back to the customer from this memo: the part of
        the credit the invoice could not absorb (because it was already paid),
        less refunds and credit moved to other invoices."""
        if self.status != self.APPLIED:
            return Decimal("0.00")
        return max(Decimal("0.00"), self.invoice.customer_credit)

    def set_restock(self, flags, user=None):
        """Change which lines are physically coming back ({line_id: bool}) on an
        applied memo. Money does not change. A line whose units were already
        restocked can't be switched off (void the memo instead)."""
        if self.status != self.APPLIED:
            raise ValidationError("Only an applied credit memo can be changed.")
        changed = False
        with transaction.atomic():
            for line in self.lines.filter(is_deleted=False):
                want = bool(flags.get(line.pk, flags.get(str(line.pk), line.restock)))
                if want == line.restock:
                    continue
                if not want and line.received_qty:
                    raise ValidationError(f"{line.description}: {line.received_qty} already went back into stock — "
                                          "void the memo and issue a new one instead.")
                line.restock = want
                line.save(update_fields=["restock"])
                changed = True
            if changed:
                # anything now expected back that hasn't arrived → wait for it again
                pending = self.lines.filter(is_deleted=False, restock=True, received_qty=0).exists()
                self.received_at = None if pending else (self.received_at or timezone.now())
                self.save(update_fields=["received_at"])
                log_activity(user, "credit_restock_changed", self)
        return changed

    def void(self, user=None, reason=""):
        """Take the memo back entirely: the credit comes off, units it had
        restocked leave stock again at the cost they came in at. Refunds or
        credit moved to other invoices must be removed first."""
        if self.status != self.APPLIED:
            raise ValidationError("Only an applied credit memo can be voided.")
        if self.refunded_amount or self.transferred_amount:
            raise ValidationError("Remove the refund / moved credit on this memo first (see History), then void it.")
        with transaction.atomic():
            for line in self.lines.filter(is_deleted=False, restock=True, received_qty__gt=0).select_related("product"):
                product = line.product
                if not product:
                    continue
                from inventory.models import Product as _P
                fresh = _P.all_objects.only("qty_on_hand", "avg_cost").get(pk=product.pk)
                on_hand, cur_avg = fresh.qty_on_hand, fresh.avg_cost
                if on_hand < line.received_qty:
                    raise ValidationError(f"Only {on_hand} of {product.sku} on hand — the returned units were sold, "
                                          "so this memo can't be voided.")
                unit = line.cost_snapshot or cur_avg
                remaining = on_hand - line.received_qty
                if remaining > 0:
                    new_avg = ((Decimal(on_hand) * cur_avg - Decimal(line.received_qty) * unit)
                               / Decimal(remaining)).quantize(Decimal("0.0001"), ROUND_HALF_UP)
                    new_avg = max(new_avg, Decimal("0"))
                else:
                    new_avg = cur_avg
                product.apply_movement(movement_type="credit_restock", qty_delta=-line.received_qty, user=user,
                                       unit_cost=unit, new_avg_cost=new_avg, reference=self.number, source=self,
                                       note=f"Credit memo {self.number} voided")
                line.received_qty = 0
                line.save(update_fields=["received_qty"])
            self.status = self.VOID
            if reason:
                self.reason = (self.reason + " · " if self.reason else "") + f"VOID: {reason}"
            self.save(update_fields=["status", "reason"])
            self.invoice.refresh_status()
            log_activity(user, "credit_voided", self, note=reason)

    def receive_returns(self, received=None, user=None):
        """The customer's boxes came back: restock them at the cost they went
        out at. ``received`` = {line_id: qty} (default: everything expected)."""
        if self.status != self.APPLIED:
            raise ValidationError("Apply the credit memo first.")
        if self.received_at is not None:
            raise ValidationError("Returned goods were already received on this memo.")
        received = received or {}
        with transaction.atomic():
            for line in self.lines.filter(is_deleted=False, restock=True).select_related("product"):
                try:
                    q = int(received.get(line.pk, received.get(str(line.pk), line.qty)))
                except (TypeError, ValueError):
                    raise ValidationError(f"Bad quantity for {line.description}.")
                if q < 0 or q > line.qty:
                    raise ValidationError(f"{line.description}: received must be between 0 and {line.qty}.")
                if q and line.product:
                    from inventory.models import Product as _P
                    fresh = _P.all_objects.only("qty_on_hand", "avg_cost").get(pk=line.product_id)
                    unit = line.cost_snapshot or fresh.avg_cost
                    if fresh.qty_on_hand <= 0:
                        new_avg = unit
                    else:
                        new_avg = ((Decimal(fresh.qty_on_hand) * fresh.avg_cost + Decimal(q) * unit)
                                   / Decimal(fresh.qty_on_hand + q)).quantize(Decimal("0.0001"), ROUND_HALF_UP)
                    line.product.apply_movement(
                        movement_type="credit_restock", qty_delta=q, user=user,
                        unit_cost=unit, new_avg_cost=new_avg,
                        reference=self.number, source=self,
                        note=f"Return on {self.invoice.number}")
                line.received_qty = q
                line.save(update_fields=["received_qty"])
            self.received_at = timezone.now()
            self.save(update_fields=["received_at"])
            log_activity(user, "credit_returns_received", self)

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = NumberSequence.next_for("credit")
        if not self.customer_id and self.invoice_id:
            self.customer = self.invoice.customer
        super().save(*args, **kwargs)

    def apply(self, user=None, restock_now=False):
        """Apply the memo: the credit comes off the invoice balance at once.
        Goods are restocked when they actually come back (receive_returns),
        unless ``restock_now`` (nothing is physically returning)."""
        if self.status != self.DRAFT:
            raise ValidationError("Credit memo is not draft.")
        with transaction.atomic():
            total = Decimal("0.00")
            for line in self.lines.filter(is_deleted=False).select_related("product"):
                total += line.line_total
            self.total = total
            self.status = self.APPLIED
            self.save(update_fields=["total", "status"])
            self.invoice.refresh_status()
            log_activity(user, "credit_applied", self)
            if restock_now:
                self.receive_returns(user=user)
            elif self.qty_expected_back == 0:
                self.received_at = timezone.now()       # nothing to wait for
                self.save(update_fields=["received_at"])


class CreditMemoLine(SoftDeleteModel):
    credit_memo = models.ForeignKey(CreditMemo, on_delete=models.CASCADE, related_name="lines")
    invoice_line = models.ForeignKey(InvoiceLine, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="credit_lines")
    product = models.ForeignKey("inventory.Product", null=True, blank=True,
                                on_delete=models.PROTECT)
    description = models.CharField(max_length=250)
    qty = models.PositiveIntegerField(default=1)
    sold_unit_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True,
                                          help_text="What the customer actually paid per unit")
    unit_price = models.DecimalField(max_digits=12, decimal_places=2,
                                     help_text="Credit per unit (after any restocking fee)")
    restock = models.BooleanField(default=True, help_text="Return units to inventory")
    received_qty = models.PositiveIntegerField(default=0, help_text="Units that actually came back")
    cost_snapshot = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)

    def __str__(self):
        return f"{self.credit_memo.number}: {self.description} x{self.qty}"

    @property
    def line_total(self):
        return (Decimal(self.qty) * self.unit_price).quantize(CENTS, ROUND_HALF_UP)
