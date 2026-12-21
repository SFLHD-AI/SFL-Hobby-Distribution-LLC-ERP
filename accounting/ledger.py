"""
The virtual general ledger.

Every financial statement in SFL ERP System is produced by rebuilding a
balanced, double-entry journal from the operational documents on demand.
Nothing is posted and nothing is stored, so the books can never drift from
the orders, invoices, payments, receipts, bank feeds and expenses that
*are* the business. Edit or void a document and every report follows.

Two bases are produced from the same documents:

**Cash basis** — what your tax return uses. Income counts when a customer
payment is recorded; costs count when money leaves a bank/card account
(or when an expense/receipt is marked paid). There is no AR, AP or
inventory on a cash-basis balance sheet.

**Accrual basis** — the true economic picture. Revenue counts when
invoiced (AR until collected), inventory is an asset at weighted-average
landed cost and becomes COGS when sold, supplier bills are AP until paid.
This is the basis that tells you whether you are *building equity*.

Entry rules (where each dollar lands) are documented per source below and
summarised in docs/ACCOUNTING.md. The public API:

    Journal(basis, checkpoints=[dates...])   # builds everything once
      .balances_through(date)                # {account_id: debits - credits}
      .income_statement(start, end)
      .balance_sheet(as_of)
      .trial_balance(as_of)
      .general_ledger(account, start, end)
    income_statement(basis, start, end), balance_sheet(basis, as_of), ...
    compare_bases(start, end), equity_trend(basis, months)
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import models
from django.utils import timezone

from accounting.models import (ACCRUAL, CASH, Account, AccountSubtype, AccountType,
                               DEBIT_TYPES, PNL_TYPES)

CENTS = Decimal("0.01")
ZERO = Decimal("0.00")


def q(x):
    return Decimal(x).quantize(CENTS, ROUND_HALF_UP)


def _local_date(dt):
    if dt is None:
        return None
    if isinstance(dt, date) and not hasattr(dt, "hour"):
        return dt
    return timezone.localtime(dt).date()


def month_end(d):
    nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return nxt - timedelta(days=1)


def fiscal_year_start(as_of, start_month=None):
    """First day of the fiscal year containing ``as_of``."""
    if start_month is None:
        from core.models import CompanySettings
        start_month = CompanySettings.get().fiscal_year_start_month or 1
    year = as_of.year if as_of.month >= start_month else as_of.year - 1
    return date(year, start_month, 1)


# ---------------------------------------------------------------------------
# Journal data structures
# ---------------------------------------------------------------------------
@dataclass
class Line:
    account_id: int
    debit: Decimal = ZERO
    credit: Decimal = ZERO
    tag: str = ""        # optional dimension, e.g. "s12" = supplier 12 (used for per-supplier AP)


@dataclass
class Entry:
    date: date
    memo: str
    source_type: str = ""
    source_id: str = ""
    source_url: str = ""
    lines: list = field(default_factory=list)

    def add(self, account, debit=ZERO, credit=ZERO, tag=""):
        debit, credit = q(debit), q(credit)
        if debit < 0:                 # normalise negatives to the other side
            credit, debit = credit - debit, ZERO
        if credit < 0:
            debit, credit = debit - credit, ZERO
        if debit == 0 and credit == 0:
            return
        acct_id = account.pk if isinstance(account, Account) else account
        self.lines.append(Line(acct_id, debit, credit, tag))

    def pair(self, debit_account, credit_account, amount, tag=""):
        """Dr one account / Cr another for ``amount`` (negative flips sides)."""
        amount = q(amount)
        if amount == 0:
            return
        if amount < 0:
            debit_account, credit_account, amount = credit_account, debit_account, -amount
        self.add(debit_account, debit=amount, tag=tag)
        self.add(credit_account, credit=amount, tag=tag)

    @property
    def total_debits(self):
        return sum((l.debit for l in self.lines), ZERO)

    @property
    def total_credits(self):
        return sum((l.credit for l in self.lines), ZERO)

    @property
    def is_balanced(self):
        return self.total_debits == self.total_credits


# ---------------------------------------------------------------------------
# The journal builder
# ---------------------------------------------------------------------------
class Journal:
    """Build the full journal for one basis, with valuation true-ups at each
    checkpoint date (period ends you intend to report on)."""

    def __init__(self, basis, checkpoints=None):
        assert basis in (CASH, ACCRUAL)
        self.basis = basis
        self.checkpoints = sorted(set(checkpoints or []))
        self.entries = []
        self._acct_cache = {}
        self._bank_acct_cache = {}
        self._category_acct_cache = {}
        self._accounts_by_id = None
        self._build()

    # --- account helpers -----------------------------------------------------
    def sys(self, key):
        """System account by key; served from the one-shot account load when
        it already exists, created on first use otherwise."""
        acct = self._acct_cache.get(key)
        if acct is None:
            for a in self.accounts().values():
                if a.system_key == key:
                    acct = a
                    break
            if acct is None:
                acct = Account.system(key)
                self.accounts()[acct.pk] = acct
            self._acct_cache[key] = acct
        return acct

    def accounts(self):
        if self._accounts_by_id is None:
            self._accounts_by_id = {a.pk: a for a in Account.objects.all()}
        return self._accounts_by_id

    def account(self, pk):
        accts = self.accounts()
        if pk not in accts:
            accts[pk] = Account.objects.get(pk=pk)
        return accts[pk]

    def _bank_acct(self, bank_account):
        """Ledger account for a bank account, resolved once per journal build."""
        acct = self._bank_acct_cache.get(bank_account.pk)
        if acct is None:
            if bank_account.ledger_account_id and bank_account.ledger_account_id in self.accounts():
                acct = self.accounts()[bank_account.ledger_account_id]
            else:
                acct = bank_account.ensure_ledger_account()
                self.accounts()[acct.pk] = acct
            self._bank_acct_cache[bank_account.pk] = acct
        return acct

    def _source_account(self, paid_from):
        """Where cash came from for a hand-recorded payment: the chosen bank
        account, else the owner paid personally (owner contribution)."""
        if paid_from is not None:
            return self._bank_acct(paid_from)
        return self.sys("owner_contribution")

    def _expense_account(self, expense):
        if not expense.category_id:
            return self.sys("uncat_expense")
        if not self._category_acct_cache:
            self._load_category_accounts()
        acct = self._category_acct_cache.get(expense.category_id)
        if acct is None:          # category created after the preload (rare)
            from expenses.models import ExpenseCategory
            category = ExpenseCategory.all_objects.filter(pk=expense.category_id).first()
            acct = category.ensure_account() if category else self.sys("uncat_expense")
            self.accounts().setdefault(acct.pk, acct)
            self._category_acct_cache[expense.category_id] = acct
        return acct

    def _load_category_accounts(self):
        """One query: every expense category -> its ledger account."""
        from expenses.models import ExpenseCategory
        accounts = self.accounts()
        for cat in ExpenseCategory.all_objects.all():
            acct = accounts.get(cat.account_id) if cat.account_id else None
            if acct is None:
                acct = cat.ensure_account()
                accounts[acct.pk] = acct
            self._category_acct_cache[cat.pk] = acct

    def _add(self, entry):
        if entry.lines:
            if not entry.is_balanced:          # defensive: never emit an unbalanced entry
                diff = entry.total_debits - entry.total_credits
                entry.add(self.sys("uncat_expense"), credit=diff) if diff > 0 \
                    else entry.add(self.sys("uncat_expense"), debit=-diff)
            self.entries.append(entry)

    # --- build ---------------------------------------------------------------
    def _build(self):
        self._bank_openings()
        self._bank_transactions()
        self._customer_payments()
        self._refunds()
        if self.basis == ACCRUAL:
            self._invoices()
            self._credit_memos()
            self._stock_movements()
            self._shipments()
        self._receipts()
        self._expenses()
        self.entries.sort(key=lambda e: (e.date, e.source_type, e.source_id))
        self._true_ups()
        self.entries.sort(key=lambda e: (e.date, e.source_type, e.source_id))

    # 1. opening balances -------------------------------------------------------
    def _bank_openings(self):
        from banking.models import BankAccount
        for acct in BankAccount.objects.filter(is_deleted=False):
            if not acct.opening_balance:
                continue
            e = Entry(acct.opening_date, f"Opening balance — {acct}", "BankAccount", str(acct.pk),
                      source_url=f"/banking/accounts/{acct.pk}/")
            ledger = self._bank_acct(acct)
            if acct.is_liability:
                e.pair(self.sys("opening_balance"), ledger, acct.opening_balance)
            else:
                e.pair(ledger, self.sys("opening_balance"), acct.opening_balance)
            self._add(e)

    # 2. bank & card transactions (both bases) ---------------------------------
    def _bank_transactions(self):
        from banking.models import BankTransaction
        qs = (BankTransaction.objects
              .filter(is_deleted=False, pending=False, account__is_deleted=False)
              .exclude(status=BankTransaction.IGNORED)
              .select_related("account", "category_account", "expense",
                              "transfer_peer", "transfer_peer__account")
              .prefetch_related("payments", "receipts", "splits__account", "splits__expense"))
        for t in qs:
            bank = self._bank_acct(t.account)
            amt = abs(t.amount)
            e = Entry(t.date, f"{t.description[:80]} — {t.account.name}", "BankTransaction", str(t.pk),
                      source_url=f"/banking/transactions/{t.pk}/")
            inflow = t.amount > 0

            # a) transfers: one entry per pair, emitted from the outflow side.
            #    Only trust the pairing when both sides still point at each other
            #    and the twin is live; otherwise fall through and show the row.
            if t.status == BankTransaction.TRANSFER and t.transfer_peer_id:
                peer = t.transfer_peer
                paired = (peer is not None and not peer.is_deleted and not peer.pending
                          and peer.status == BankTransaction.TRANSFER
                          and peer.transfer_peer_id == t.pk)
                if paired:
                    if inflow:
                        continue
                    peer_bank = self._bank_acct(peer.account)
                    e.memo = f"Transfer {t.account.name} → {peer.account.name}"
                    e.pair(peer_bank, bank, amt)
                    self._add(e)
                    continue

            offsets = self._bank_offsets(t)
            # bank side
            if inflow:
                e.add(bank, debit=amt)
            else:
                e.add(bank, credit=amt)
            # offset side(s)
            for row in offsets:
                acct, portion = row[0], row[1]
                tag = row[2] if len(row) > 2 else ""
                if inflow:
                    e.add(acct, credit=portion, tag=tag)
                else:
                    e.add(acct, debit=portion, tag=tag)
            self._add(e)

    def _bank_offsets(self, t):
        """Return [(account, amount), ...] summing to |t.amount| for the
        non-bank side of a bank transaction, basis-aware."""
        from banking.models import BankTransaction
        amt = abs(t.amount)
        basis = self.basis

        # c) deposit of customer payments
        all_payments = list(t.payments.all())
        payments = [p for p in all_payments if not p.is_deleted]
        if payments:
            total_pay = sum((p.amount for p in payments), ZERO)
            rows = [(self.sys("undeposited"), min(total_pay, amt))]
            diff = amt - total_pay
            if diff > 0:        # deposit bigger than the payments it covers
                rows.append((self.sys("uncat_income"), diff))
            elif diff < 0:      # deposit smaller: processor fees etc. shown as expense
                rows = [(self.sys("undeposited"), total_pay), (self.sys("uncat_expense"), diff)]
            return rows
        if all_payments:        # every linked payment was deleted: needs a fresh look
            return [(self.sys("uncat_income") if t.amount > 0 else self.sys("uncat_expense"), amt)]

        # d) supplier bill payment (or supplier refund against a bill)
        receipts = [r for r in t.receipts.all() if not r.is_deleted]
        if receipts:
            suppliers = {r.supplier_id for r in receipts}
            tag = f"s{suppliers.pop()}" if len(suppliers) == 1 else ""
            if basis == CASH:
                return [(self.sys("inventory_purchases"), amt)]
            return [(self.sys("ap"), amt, tag)]

        # s) split across several categories (one Costco run = supplies + inventory + personal)
        splits = [sp for sp in t.splits.all()]
        if splits:
            rows = []
            for sp in splits:
                exp = sp.expense if (sp.expense_id and not sp.expense.is_deleted) else None
                if exp is not None:
                    rows.append((self._expense_account(exp) if basis == CASH else self.sys("ap"), sp.amount))
                else:
                    rows.extend(self._category_offset(sp.account, sp.amount, t.amount > 0))
            total = sum((r[1] for r in rows), ZERO)
            if total != amt:                       # keep the entry balanced whatever was saved
                rows.append((self.sys("uncat_income") if t.amount > 0 else self.sys("uncat_expense"),
                             amt - total))
            return rows

        # b) expense linked (created from, or matched to, this transaction)
        exp = t.expense if (t.expense_id and not t.expense.is_deleted) else None
        if exp is not None:
            if basis == CASH:
                return [(self._expense_account(exp), amt)]
            return [(self.sys("ap"), amt)]

        # e) categorized to an account
        acct = t.category_account if t.category_account_id else None
        if acct is not None:
            return self._category_offset(acct, amt, t.amount > 0)

        # f) not reviewed yet — keep it visible
        return [(self.sys("uncat_income") if t.amount > 0 else self.sys("uncat_expense"), amt)]

    def _category_offset(self, acct, amt, inflow):
        """Offset rows for an amount categorized straight to ``acct``."""
        basis = self.basis
        sub = acct.subtype
        if sub == AccountSubtype.UNDEPOSITED:
            # a deposit whose payments are gone: surface it instead of
            # driving Undeposited funds negative
            return [(self.sys("uncat_income") if inflow else self.sys("uncat_expense"), amt)]
        if sub == AccountSubtype.INVENTORY_PURCHASES:
            if inflow or basis == CASH:          # refund: credit COGS directly
                return [(acct, amt)]
            return [(self.sys("ap"), amt)]
        if sub == AccountSubtype.SHIPPING_EXPENSE:
            if inflow or basis == CASH:
                return [(acct, amt)]
            return [(self.sys("ap_carriers"), amt)]
        return [(acct, amt)]

    # 3. customer payments ------------------------------------------------------
    def _customer_payments(self):
        from payments.models import Payment
        qs = (Payment.objects.filter(is_deleted=False)
              .exclude(method="credit")          # store credit moved between invoices: no cash, AR nets to zero
              .select_related("customer")
              .prefetch_related("applications__invoice"))
        for p in qs:
            e = Entry(p.date, f"Payment from {p.customer.business_name} ({p.get_method_display()}"
                              f"{' ' + p.reference if p.reference else ''})",
                      "Payment", str(p.pk), source_url=f"/payments/{p.pk}/")
            e.add(self.sys("undeposited"), debit=p.amount)
            applied_total = ZERO
            later = []        # applications recorded after the payment date
            entered_on = _local_date(p.created_at) or p.date
            for app in p.applications.all():
                inv = app.invoice
                if inv.is_deleted:
                    continue
                applied_total += app.amount
                app_date = _local_date(app.applied_at) or p.date
                # A back-dated check entered and applied today counts on the
                # check's date. Only an application made on a LATER day than the
                # payment was entered is deferred (sat as a customer deposit).
                if app_date <= entered_on:
                    app_date = p.date
                if app_date > p.date:
                    later.append((app, inv, app_date))
                    e.add(self.sys("customer_deposits"), credit=app.amount)
                else:
                    self._payment_application_lines(e, inv, app.amount)
            unapplied = p.amount - applied_total
            if unapplied > 0:
                e.add(self.sys("customer_deposits"), credit=unapplied)
            elif unapplied < 0:   # over-applied data — keep the entry balanced
                e.add(self.sys("customer_deposits"), debit=-unapplied)
            self._add(e)
            for app, inv, app_date in later:
                e2 = Entry(app_date, f"Payment applied to {inv.number}", "PaymentApplication",
                           str(app.pk), source_url=f"/payments/{p.pk}/")
                e2.add(self.sys("customer_deposits"), debit=app.amount)
                self._payment_application_lines(e2, inv, app.amount)
                self._add(e2)

    def _payment_application_lines(self, e, inv, amount):
        """Credit side for ``amount`` applied to ``inv``.

        Accrual: the invoice already booked revenue, so this clears AR.
        Cash: this *is* the revenue — split the payment across merchandise,
        shipping and sales tax in the invoice's proportions."""
        if self.basis == ACCRUAL:
            e.add(self.sys("ar"), credit=amount)
            return
        total = inv.total or ZERO
        if total <= 0 or inv.is_ar_adjustment:
            e.add(self.sys("sales"), credit=amount)
            return
        ship = q(amount * inv.shipping_charge / total)
        tax = q(amount * inv.tax_amount / total)
        merch = q(amount) - ship - tax
        e.add(self.sys("sales"), credit=merch)
        e.add(self.sys("shipping_income"), credit=ship)
        e.add(self.sys("sales_tax"), credit=tax)

    # 3b. refunds to customers (both bases) ---------------------------------------
    def _refunds(self):
        from payments.models import Refund
        qs = Refund.objects.filter(is_deleted=False).select_related("customer", "credit_memo", "paid_from")
        for r in qs:
            e = Entry(r.date, f"Refund to {r.customer.business_name} ({r.credit_memo.number})",
                      "Refund", str(r.pk), source_url=f"/invoices/credits/{r.credit_memo_id}/")
            # accrual: the credit memo already booked the return against AR; paying it
            # out clears the customer's credit balance. cash: the refund IS the return.
            debit = self.sys("ar") if self.basis == ACCRUAL else self.sys("sales_returns")
            e.pair(debit, self._source_account(r.paid_from) if r.paid_from_id else self.sys("cash_on_hand"), r.amount)
            self._add(e)

    # 4. invoices (accrual) -----------------------------------------------------
    def _invoices(self):
        from invoicing.models import Invoice
        qs = (Invoice.objects.filter(is_deleted=False).exclude(status=Invoice.VOID)
              .select_related("customer"))
        for inv in qs:
            e = Entry(inv.date, f"Invoice {inv.number} — {inv.customer.business_name}",
                      "Invoice", str(inv.pk), source_url=f"/invoices/{inv.pk}/")
            e.add(self.sys("ar"), debit=inv.total)
            if inv.is_ar_adjustment:
                e.memo += " (opening balance transfer)"
                e.add(self.sys("opening_balance"), credit=inv.total)
            else:
                if inv.is_preorder:
                    e.memo += " (preorder)" if inv.preorder_fulfilled_at else " (preorder — product not yet shipped)"
                e.add(self.sys("shipping_income"), credit=inv.shipping_charge)
                e.add(self.sys("sales_tax"), credit=inv.tax_amount)
                # whatever is left is merchandise (absorbs rounding / discounts)
                e.add(self.sys("sales"), credit=inv.total - inv.shipping_charge - inv.tax_amount)
            self._add(e)
            # A preorder is a done deal the day it is sold: revenue counts now, so
            # its estimated cost counts now too, against a liability for the
            # product still owed. When the boxes ship, the estimate is reversed
            # and the stock movement books the real cost.
            if inv.is_preorder and not inv.is_ar_adjustment:
                est = q(sum((l.cost_estimate_total for l in inv.lines.filter(is_deleted=False)), ZERO))
                if est > 0:
                    e3 = Entry(inv.date, f"Preorder {inv.number} — estimated cost of product owed",
                               "InvoiceCostEstimate", str(inv.pk), source_url=f"/invoices/{inv.pk}/")
                    e3.pair(self.sys("cogs"), self.sys("goods_owed"), est)
                    self._add(e3)
                    if inv.preorder_fulfilled_at:
                        day = _local_date(inv.preorder_fulfilled_at)
                        e4 = Entry(day, f"Preorder {inv.number} shipped — estimate replaced by actual cost",
                                   "InvoiceCostActual", str(inv.pk), source_url=f"/invoices/{inv.pk}/")
                        e4.pair(self.sys("goods_owed"), self.sys("cogs"), est)
                        self._add(e4)

    # 5. credit memos (accrual) -------------------------------------------------
    def _credit_memos(self):
        from invoicing.models import CreditMemo
        qs = (CreditMemo.objects.filter(is_deleted=False, status=CreditMemo.APPLIED)
              .select_related("customer", "invoice"))
        for cm in qs:
            e = Entry(cm.date, f"Credit memo {cm.number} against {cm.invoice.number}",
                      "CreditMemo", str(cm.pk), source_url=f"/invoices/{cm.invoice_id}/")
            e.pair(self.sys("sales_returns"), self.sys("ar"), cm.total)
            self._add(e)

    # 6. stock ledger (accrual): inventory asset & COGS -------------------------
    def _stock_movements(self):
        from inventory.models import ReceiptAdjustment, StockAdjustment, StockMovement
        adj_reasons = {str(a.pk): a.reason for a in StockAdjustment.objects.all()}
        # damaged / returned boxes: the supplier's credit comes off AP, the rest is a loss
        rcv_adj = {str(a.pk): a for a in ReceiptAdjustment.objects.select_related("receipt")}
        qs = (StockMovement.objects.select_related("product")
              .order_by("product_id", "timestamp", "id"))
        prev_avg = defaultdict(lambda: ZERO)
        for m in qs:
            pid = m.product_id
            value_delta = (Decimal(m.qty_after) * m.avg_cost_after
                           - Decimal(m.qty_before) * prev_avg[pid])
            prev_avg[pid] = m.avg_cost_after
            if m.movement_type == "receipt":
                continue    # booked at the receipt document level (Dr inventory / Cr AP)
            value_delta = q(value_delta)
            if value_delta == 0:
                continue
            day = _local_date(m.timestamp)
            e = Entry(day, f"{m.get_movement_type_display()} {m.product.sku} "
                           f"{m.qty_delta:+d} {m.reference}".strip(),
                      "StockMovement", str(m.pk), source_url=f"/inventory/{pid}/")
            inv = self.sys("inventory")
            if m.movement_type == "sale":
                offset = self.sys("cogs")
            elif m.movement_type == "credit_restock":
                offset = self.sys("cogs")
            elif m.movement_type == "adjustment":
                if m.source_type == "PurchaseOrder":          # un-finalize reversal
                    offset = self.sys("cogs")
                else:
                    reason = adj_reasons.get(m.source_id, "")
                    if reason == "opening":
                        offset = self.sys("opening_balance")
                    elif reason == "personal":
                        offset = self.sys("owner_draw")
                    elif reason == "received":
                        offset = self.sys("ap")
                    else:
                        offset = self.sys("inventory_adj")
            elif m.movement_type in ("supplier_return", "write_off") and m.source_type == "ReceiptAdjustment":
                a = rcv_adj.get(m.source_id)
                credit = q(a.credit_amount) if (a and not a.reversed and m.qty_delta < 0) else ZERO
                tag = f"s{a.receipt.supplier_id}" if (a and a.receipt.supplier_id) else ""
                # value_delta is negative (stock went out). Dr AP for the credit,
                # Dr inventory adjustments for the loss, Cr inventory for the value.
                e.add(inv, credit=-value_delta)
                if credit:
                    e.add(self.sys("ap"), debit=credit, tag=tag)
                e.add(self.sys("inventory_adj"), debit=-value_delta - credit)
                self._add(e)
                continue
            else:   # revalue, cycle_count, backorder_release
                offset = self.sys("inventory_adj")
            # positive value_delta = inventory went up
            e.pair(inv, offset, value_delta)
            self._add(e)

    # 7. shipping label / freight costs (accrual) -------------------------------
    def _shipments(self):
        from shipping.models import Shipment
        qs = Shipment.objects.filter(is_deleted=False, cost__isnull=False).select_related("po")
        for s in qs:
            if not s.cost:
                continue
            day = s.ship_date or _local_date(s.created_at)
            e = Entry(day, f"Shipping cost {s.get_provider_display()} — {s.po.number}",
                      "Shipment", str(s.pk), source_url=f"/shipping/{s.pk}/")
            e.pair(self.sys("shipping_expense"), self.sys("ap_carriers"), s.cost)
            self._add(e)

    # 8. supplier receipts (bills) ----------------------------------------------
    def _receipts(self):
        from inventory.models import Receipt
        qs = (Receipt.objects.filter(is_deleted=False)
              .filter(models.Q(posted=True) | models.Q(paid_date__isnull=False))
              .select_related("supplier", "paid_from")
              .prefetch_related("lines", "supplier_payments"))
        for r in qs:
            landed = q(r.landed_total)
            if landed == 0:
                continue
            posted_day = _local_date(r.posted_at) or r.date
            label = f"RCV-{r.pk} {r.supplier or 'supplier'}"
            tag = f"s{r.supplier_id}" if r.supplier_id else ""
            if self.basis == ACCRUAL and r.posted:
                e = Entry(posted_day, f"Received {label}" + (f" inv {r.supplier_invoice_number}"
                                                               if r.supplier_invoice_number else ""),
                          "Receipt", str(r.pk), source_url=f"/inventory/receiving/{r.pk}/")
                e.pair(self.sys("inventory"), self.sys("ap"), landed, tag=tag)
                self._add(e)
            # payment by hand (no bank transaction linked)
            linked = [t for t in r.supplier_payments.all()
                      if not t.is_deleted and t.status != "ignored"]
            if not linked and r.paid_date:
                credits_after = q(r.credits_after_payment)
                paid = landed - (q(r.credits_total) - credits_after)   # what the bill was that day
                if paid > 0:
                    e = Entry(r.paid_date, f"Paid {label}", "Receipt", f"{r.pk}:paid",
                              source_url=f"/inventory/receiving/{r.pk}/")
                    debit = self.sys("ap") if self.basis == ACCRUAL else self.sys("inventory_purchases")
                    e.pair(debit, self._source_account(r.paid_from), paid, tag=tag)
                    self._add(e)
                # credits granted after paying, refunded by the supplier
                if credits_after > 0 and r.credit_refunded_date:
                    e = Entry(r.credit_refunded_date, f"Supplier refund {label}", "Receipt", f"{r.pk}:refund",
                              source_url=f"/inventory/receiving/{r.pk}/")
                    credit_acct = self.sys("ap") if self.basis == ACCRUAL else self.sys("inventory_purchases")
                    e.pair(self._source_account(r.paid_from), credit_acct, credits_after, tag=tag)
                    self._add(e)

    # 9. expenses -------------------------------------------------------------
    def _expenses(self):
        from expenses.models import Expense
        qs = (Expense.objects.filter(is_deleted=False)
              .select_related("paid_from", "bank_txn"))
        split_txn = {}
        from banking.models import BankTransactionSplit
        for sp in BankTransactionSplit.objects.filter(expense__isnull=False).select_related("transaction"):
            split_txn[sp.expense_id] = sp.transaction
        for x in qs:
            acct = self._expense_account(x)
            txn = getattr(x, "bank_txn", None) or split_txn.get(x.pk)
            if txn is not None and (txn.is_deleted or txn.status == "ignored"):
                txn = None
            label = f"{x.vendor or x.category or 'Expense'}: {x.note[:60]}".rstrip(": ")
            url = f"/expenses/{x.pk}/"
            if self.basis == ACCRUAL:
                e = Entry(x.date, label, "Expense", str(x.pk), source_url=url)
                e.pair(acct, self.sys("ap"), x.amount)
                self._add(e)
                if txn is None and x.paid_date:
                    e2 = Entry(x.paid_date, f"Paid {label}", "Expense", f"{x.pk}:paid", source_url=url)
                    e2.pair(self.sys("ap"), self._source_account(x.paid_from), x.amount)
                    self._add(e2)
            else:
                if txn is not None:
                    continue              # the bank transaction carries it
                if not x.paid_date:
                    continue              # unpaid bills are invisible on cash basis
                e = Entry(x.paid_date, label, "Expense", str(x.pk), source_url=url)
                e.pair(acct, self._source_account(x.paid_from), x.amount)
                self._add(e)

    # 10. checkpoint true-ups -----------------------------------------------------
    def _true_ups(self):
        if self.basis != ACCRUAL or not self.checkpoints:
            return
        inv_acct = self.sys("inventory")
        adj_acct = self.sys("inventory_adj")
        ap_acct, dep_acct = self.sys("ap"), self.sys("supplier_deposits")
        apc_acct, ship_acct = self.sys("ap_carriers"), self.sys("shipping_expense")
        for cp in self.checkpoints:
            bal = self._raw_balances_through(cp)
            # (a) inventory book value -> exact stock-ledger valuation
            target = inventory_valuation_as_of(cp)
            current = bal.get(inv_acct.pk, ZERO)
            diff = q(target - current)
            if diff != 0:
                e = Entry(cp, "Inventory valuation true-up to stock ledger", "trueup:inventory", str(cp))
                e.pair(inv_acct, adj_acct, diff)
                self._add(e)
            # (b) supplier AP with a debit balance, judged per supplier:
            #     * tagged with a supplier (a payment matched to their bills that
            #       ran ahead of delivery) = a prepayment, an asset. A deposit paid
            #       to Panini must not hide behind a bill still owed to Topps.
            #     * untagged (a bank row simply categorized "Inventory purchases",
            #       no supplier order behind it — 2025 history, a Walmart run) is
            #       product you bought and paid for: cost of goods, not an asset.
            #       The inventory true-up above keeps the asset side honest.
            by_supplier = self._ap_by_tag(ap_acct.pk, cp)
            want_dep = sum((raw for tag, raw in by_supplier.items() if raw > 0 and tag), ZERO)
            dep_cur = self._reclass_balance("trueup:ap", dep_acct.pk, cp)
            delta = q(want_dep - dep_cur)
            if delta != 0:
                e = Entry(cp, "Supplier prepayments reclassified from accounts payable",
                          "trueup:ap", str(cp))
                e.pair(dep_acct, ap_acct, delta)
                self._add(e)
            cogs_acct = self.sys("inventory_purchases")
            want_cogs = max(ZERO, by_supplier.get("", ZERO))
            cogs_cur = self._reclass_balance("trueup:ap0", cogs_acct.pk, cp)
            delta = q(want_cogs - cogs_cur)
            if delta != 0:
                e = Entry(cp, "Supplier payments without a logged supplier order → inventory purchases",
                          "trueup:ap0", str(cp))
                e.pair(cogs_acct, ap_acct, delta)
                self._add(e)
            # (c) carrier AP with a debit balance = label costs never recorded on shipments
            apc_nat = -bal.get(apc_acct.pk, ZERO)
            cur = self._reclass_balance("trueup:apc", ship_acct.pk, cp)
            want = max(ZERO, -apc_nat)
            delta = q(want - cur)
            if delta != 0:
                e = Entry(cp, "Carrier payments without a recorded shipment cost → shipping expense",
                          "trueup:apc", str(cp))
                e.pair(ship_acct, apc_acct, delta)
                self._add(e)

    def _ap_by_tag(self, account_id, day):
        """debits − credits of one account grouped by line tag (supplier)."""
        out = defaultdict(lambda: ZERO)
        for e in self.entries:
            if e.date > day or e.source_type in ("trueup:ap", "trueup:ap0", "trueup:apc"):
                continue
            for l in e.lines:
                if l.account_id == account_id:
                    out[l.tag] += l.debit - l.credit
        return out

    def _raw_balances_through(self, day):
        """Balances excluding reclass true-ups (so they can be recomputed)."""
        bal = defaultdict(lambda: ZERO)
        for e in self.entries:
            if e.date > day or e.source_type in ("trueup:ap", "trueup:ap0", "trueup:apc"):
                continue
            for l in e.lines:
                bal[l.account_id] += l.debit - l.credit
        return bal

    def _reclass_balance(self, source_type, account_id, day):
        total = ZERO
        for e in self.entries:
            if e.source_type == source_type and e.date <= day:
                for l in e.lines:
                    if l.account_id == account_id:
                        total += l.debit - l.credit
        return total

    # --- queries ---------------------------------------------------------------
    def balances_through(self, day, start=None):
        """{account_id: debits − credits} for entries in [start, day]."""
        bal = defaultdict(lambda: ZERO)
        for e in self.entries:
            if e.date > day or (start and e.date < start):
                continue
            for l in e.lines:
                bal[l.account_id] += l.debit - l.credit
        return bal

    def entries_between(self, start, end, account_id=None):
        out = []
        for e in self.entries:
            if start <= e.date <= end and (account_id is None
                                           or any(l.account_id == account_id for l in e.lines)):
                out.append(e)
        return out

    def income_statement(self, start, end):
        """Sections: income, cogs, expenses; totals; net income."""
        bal = self.balances_through(end, start=start)
        accts = self.accounts()
        sections = {"income": [], "cogs": [], "expense": []}
        totals = {"income": ZERO, "cogs": ZERO, "expense": ZERO}
        for acct_id, raw in bal.items():
            acct = accts.get(acct_id) or self.account(acct_id)
            if acct.type not in PNL_TYPES:
                continue
            amount = acct.signed_balance(raw)
            if amount == 0:
                continue
            sections[acct.type].append({"account": acct, "amount": amount})
            totals[acct.type] += amount
        for rows in sections.values():
            rows.sort(key=lambda r: (r["account"].code, r["account"].name))
        gross = totals["income"] - totals["cogs"]
        net = gross - totals["expense"]
        return {"basis": self.basis, "start": start, "end": end,
                "income": sections["income"], "cogs": sections["cogs"],
                "expenses": sections["expense"],
                "total_income": totals["income"], "total_cogs": totals["cogs"],
                "gross_profit": gross, "total_expenses": totals["expense"],
                "net_income": net,
                "gross_margin_pct": (gross / totals["income"] * 100) if totals["income"] else None}

    def net_income_between(self, start, end):
        return self.income_statement(start, end)["net_income"]

    def balance_sheet(self, as_of, fy_start_month=None):
        bal = self.balances_through(as_of)
        accts = self.accounts()
        assets, liabilities, equity = [], [], []
        t_assets = t_liab = t_equity = ZERO
        for acct_id, raw in bal.items():
            acct = accts.get(acct_id) or self.account(acct_id)
            if acct.type in PNL_TYPES:
                continue
            amount = acct.signed_balance(raw)
            if amount == 0:
                continue
            row = {"account": acct, "amount": amount}
            if acct.type == AccountType.ASSET:
                assets.append(row); t_assets += amount
            elif acct.type == AccountType.LIABILITY:
                liabilities.append(row); t_liab += amount
            else:
                equity.append(row); t_equity += amount
        fy_start = fiscal_year_start(as_of, fy_start_month)
        earliest = min((e.date for e in self.entries), default=fy_start)
        retained = ZERO
        if earliest < fy_start:
            retained = self.net_income_between(earliest, fy_start - timedelta(days=1))
        current = self.net_income_between(fy_start, as_of)
        if retained:
            equity.append({"account": self.sys("retained"), "amount": retained, "computed": True})
            t_equity += retained
        equity.append({"account": None, "label": f"Net income, fiscal year to date",
                       "amount": current, "computed": True})
        t_equity += current
        for rows in (assets, liabilities, equity):
            rows.sort(key=lambda r: ((r["account"].code if r["account"] else "9999"),
                                     r.get("label", "")))
        return {"basis": self.basis, "as_of": as_of,
                "assets": assets, "liabilities": liabilities, "equity": equity,
                "total_assets": t_assets, "total_liabilities": t_liab, "total_equity": t_equity,
                "retained_earnings": retained, "net_income_ytd": current,
                "fiscal_year_start": fy_start,
                "balanced": q(t_assets) == q(t_liab + t_equity),
                "difference": q(t_assets - t_liab - t_equity)}

    def trial_balance(self, as_of):
        bal = self.balances_through(as_of)
        accts = self.accounts()
        rows, td, tc = [], ZERO, ZERO
        for acct_id, raw in bal.items():
            if raw == 0:
                continue
            acct = accts.get(acct_id) or self.account(acct_id)
            d = raw if raw > 0 else ZERO
            c = -raw if raw < 0 else ZERO
            rows.append({"account": acct, "debit": d, "credit": c})
            td += d; tc += c
        rows.sort(key=lambda r: (r["account"].code, r["account"].name))
        return {"basis": self.basis, "as_of": as_of, "rows": rows,
                "total_debit": td, "total_credit": tc, "balanced": q(td) == q(tc)}

    def general_ledger(self, account, start, end):
        acct_id = account.pk if isinstance(account, Account) else account
        acct = self.account(acct_id)
        opening_raw = self.balances_through(start - timedelta(days=1)).get(acct_id, ZERO)
        running = opening_raw
        rows = []
        for e in self.entries_between(start, end, acct_id):
            for l in e.lines:
                if l.account_id != acct_id:
                    continue
                running += l.debit - l.credit
                rows.append({"date": e.date, "memo": e.memo, "source_type": e.source_type,
                             "source_id": e.source_id, "source_url": e.source_url,
                             "debit": l.debit, "credit": l.credit,
                             "balance": acct.signed_balance(running)})
        return {"basis": self.basis, "account": acct, "start": start, "end": end,
                "opening_balance": acct.signed_balance(opening_raw),
                "closing_balance": acct.signed_balance(running), "rows": rows}

    def journal_rows(self, start, end):
        """Flat list of every line in the period (for export / audit)."""
        accts = self.accounts()
        out = []
        for e in self.entries_between(start, end):
            for l in e.lines:
                a = accts.get(l.account_id) or self.account(l.account_id)
                out.append({"date": e.date, "memo": e.memo, "source_type": e.source_type,
                            "source_id": e.source_id, "account": a,
                            "debit": l.debit, "credit": l.credit})
        return out

    def validate(self):
        """Return a list of unbalanced entries (should always be empty)."""
        return [e for e in self.entries if not e.is_balanced]


# ---------------------------------------------------------------------------
# Inventory valuation (shared with the month-end valuation report)
# ---------------------------------------------------------------------------
def inventory_valuation_as_of(day):
    """Exact stock-ledger valuation: Σ (qty_after × avg_cost_after) of each
    product's last movement on/before ``day``."""
    from inventory.models import StockMovement
    cutoff = timezone.make_aware(timezone.datetime.combine(day, timezone.datetime.max.time()))
    total = ZERO
    seen = set()
    for m in (StockMovement.objects.filter(timestamp__lte=cutoff)
              .order_by("product_id", "-timestamp", "-id")
              .values_list("product_id", "qty_after", "avg_cost_after")):
        pid, qty, cost = m
        if pid in seen:
            continue
        seen.add(pid)
        total += q(Decimal(qty) * cost)      # per-product cents, like the valuation report
    return q(total)


# ---------------------------------------------------------------------------
# Convenience wrappers
# ---------------------------------------------------------------------------
def income_statement(basis, start, end):
    return Journal(basis, [start - timedelta(days=1), end]).income_statement(start, end)


def balance_sheet(basis, as_of):
    return Journal(basis, [as_of]).balance_sheet(as_of)


def trial_balance(basis, as_of):
    return Journal(basis, [as_of]).trial_balance(as_of)


def general_ledger(basis, account, start, end):
    return Journal(basis, [start - timedelta(days=1), end]).general_ledger(account, start, end)


def compare_bases(start, end):
    """Side-by-side cash vs accrual income statement with the bridge that
    explains the difference (changes in AR, inventory, AP, …)."""
    cash_j = Journal(CASH, [start - timedelta(days=1), end])
    acc_j = Journal(ACCRUAL, [start - timedelta(days=1), end])
    cash = cash_j.income_statement(start, end)
    acc = acc_j.income_statement(start, end)

    def by_account(stmt):
        out = {}
        for key in ("income", "cogs", "expenses"):
            for r in stmt[key]:
                out[r["account"].pk] = (r["account"], r["amount"])
        return out

    c_rows, a_rows = by_account(cash), by_account(acc)
    rows = []
    for pk in sorted(set(c_rows) | set(a_rows),
                     key=lambda k: (c_rows.get(k) or a_rows.get(k))[0].code):
        acct = (c_rows.get(pk) or a_rows.get(pk))[0]
        c = c_rows.get(pk, (None, ZERO))[1]
        a = a_rows.get(pk, (None, ZERO))[1]
        rows.append({"account": acct, "cash": c, "accrual": a, "difference": a - c})

    # Bridge: balance-sheet movements over the period on the accrual books
    before = acc_j.balances_through(start - timedelta(days=1))
    after = acc_j.balances_through(end)

    def nat_delta(key):
        a = Account.system(key)
        return a.signed_balance(after.get(a.pk, ZERO)) - a.signed_balance(before.get(a.pk, ZERO))

    bridge = [
        ("Invoiced but not yet collected", nat_delta("ar")),
        ("Customer payments not yet applied to an invoice", -nat_delta("customer_deposits")),
        ("Product owed to customers on preorders (at cost)", -nat_delta("goods_owed")),
        ("Inventory bought but not yet sold", nat_delta("inventory")),
        ("Paid to suppliers ahead of delivery", nat_delta("supplier_deposits")),
        ("Supplier bills received but not yet paid", -nat_delta("ap")),
        ("Shipping charges not yet paid", -nat_delta("ap_carriers")),
        ("Sales tax collected but not yet sent to the state", -nat_delta("sales_tax")),
    ]
    return {"start": start, "end": end, "cash": cash, "accrual": acc, "rows": rows,
            "net_difference": acc["net_income"] - cash["net_income"], "bridge": bridge}


def equity_trend(basis, months=12, as_of=None):
    """Month-end total equity, assets, liabilities and that month's net
    income for the last ``months`` months — the 'am I building equity?' view."""
    as_of = as_of or timezone.localdate()
    ends = []
    cur = month_end(as_of)
    for _ in range(months):
        ends.append(cur)
        cur = month_end((cur.replace(day=1) - timedelta(days=1)))
    ends.reverse()
    j = Journal(basis, ends)
    out = []
    for me in ends:
        bs = j.balance_sheet(me)
        ms = me.replace(day=1)
        out.append({"month_end": me, "label": me.strftime("%b %Y"),
                    "assets": bs["total_assets"], "liabilities": bs["total_liabilities"],
                    "equity": bs["total_equity"],
                    "net_income": j.net_income_between(ms, me)})
    for i, row in enumerate(out):
        row["equity_change"] = row["equity"] - out[i - 1]["equity"] if i else None
    return out


def dashboard_snapshot(basis=None, as_of=None):
    """Small set of numbers for the dashboard: MTD and YTD net income, cash
    position, equity — in one journal build."""
    from core.models import CompanySettings
    settings_row = CompanySettings.get()
    basis = basis or settings_row.accounting_basis_default or CASH
    as_of = as_of or timezone.localdate()
    mtd_start = as_of.replace(day=1)
    fy_start = fiscal_year_start(as_of, settings_row.fiscal_year_start_month)
    prev_end = mtd_start - timedelta(days=1)
    prev_start = prev_end.replace(day=1)
    j = Journal(basis, [prev_start - timedelta(days=1), prev_end, as_of])
    bs = j.balance_sheet(as_of, settings_row.fiscal_year_start_month)
    return {"basis": basis, "as_of": as_of,
            "net_income_mtd": j.net_income_between(mtd_start, as_of),
            "net_income_prev_month": j.net_income_between(prev_start, prev_end),
            "net_income_ytd": j.net_income_between(fy_start, as_of),
            "total_equity": bs["total_equity"], "total_assets": bs["total_assets"],
            "total_liabilities": bs["total_liabilities"]}
