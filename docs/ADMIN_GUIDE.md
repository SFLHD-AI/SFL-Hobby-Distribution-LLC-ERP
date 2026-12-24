# SFL ERP System — Owner's Guide

A quick tour of daily operations and, since 4.0, of keeping the books as
you go. Log in at your SFL ERP System URL.
Demo logins after `seed_demo`: **admin / office / picker / driver / books**,
password `sflerp123`.

## Users & roles (sidebar → Users & roles, admin only)

Create accounts and assign each one a **role**. A role is a checklist of
modules its users may open (Orders, Inventory, Shipping, Deliveries,
Reports, Expenses, Banking, Accounting…) plus two switches: *can see
costs/profits* and *full admin*. Five roles are built in — Admin
(everything), Office (day-to-day ops, no costs), Warehouse (picking only),
**Fulfillment Manager** (deliveries + shipping) and **Bookkeeper** (banking,
expenses, accounting, invoices, payments, customers, reports; sees costs) —
and you can create as many custom roles as you like. Users only see sidebar
links for modules their role allows; anything else bounces them back to
their own pages. Only roles that can see costs see cash, profit and equity
numbers (the dashboard shows them counts instead). Password resets are on
the user's edit page.

## The dashboard

The top of the dashboard is the **Money** section:

- **Cash position** — every bank account's balance (opening balance plus
  all imported/synced transactions), what you owe on cards, and the net.
  With a Plaid connection the **Sync now** button pulls new transactions on
  the spot.
- **Net profit this month / year to date** on the basis you chose in
  Settings, with the other basis in small text underneath.
- **Equity (accrual)** — what the business is worth on paper, and how much
  it moved since the last month-end. Up month after month = you are
  building equity.
- **Needs attention** — bank transactions waiting for review, bills due in
  the next 7 days (overdue in red; a bill with no due date is aged from its
  bill date), expenses this month without a receipt (a receipt attached to
  the bank transaction counts), auto-created expenses to confirm, bank
  connections that need a re-login, and last month's **Month close**
  progress ("September 2026: 4 of 6 done"). Each line links to the page that
  clears it. The goal is to keep this card green.

Below it are the operational widgets (today's and month-to-date revenue,
**Customers owe you**, pick queue, orders by status, low stock, certificates
expiring, recent orders, balances owed, inbound supplier orders).

## Daily flow

**1. Take an order** — Orders → New order. Pick customer (their ship-to and
per-SKU prices load automatically), add lines by scanning a barcode into the
scan box or picking from the product list. Check ☑ shipping / ☑ tax and set
amounts if applicable. **Confirm** to commit inventory.

**2. Pick it** — Confirm → *Send to pick queue*. Your warehouse person opens
`/pick/` on the iPad, taps the order, scans items (wrong item = red flash +
buzz; over-pick is blocked). Shorts get a reason and flow to backorders.
*Complete Pick* notifies the office; progress is visible live on the PO page.

**3. Finalize** — On the PO, *Finalize*. This is the moment stock is deducted
and the cost of each line is frozen (so later cost changes never rewrite
profit history). If quantities were short, one click creates the backorder PO.

**4. Invoice** — *Create invoice* from the PO, or Invoices → New to merge
several finalized POs from the same customer into one consolidated invoice.
Tax is 0% automatically with a valid resale certificate; otherwise your
default rate applies and the amount can be overridden on the invoice.
*PDF* to print, *Email* to send with the PDF attached.

**5. Ship** — PO → *Ship it*. ShipStation: push the order, tracking and label
cost sync back hourly (and email the customer). Pirate Ship: select orders on
the Shipping screen → export the batch CSV → import at pirateship.com → paste
tracking/cost back. uShip (pallets): push via API if configured, otherwise
enter the booked reference and cost manually. The label cost you record here
is what the accrual books expect to see later as a Pirate Ship / USPS charge
on your card.

**6. Get paid** — Invoices → Record payment. One check can cover several
invoices (*Auto-apply oldest first*). Partial payments are fine. Statements:
customer page → *Statement* (PDF) or *Email statement*. When the deposit
shows up in the bank feed, match it to the payment(s) in the inbox.

**7. Review the money (5 minutes, daily)** — see *Review transactions daily*
below.

## Connect your bank / import statements

Everything that happens in your checking account and on your credit cards
should flow into **Banking**. Two ways, mix as you like:

- **Plaid (automatic).** Paste your Plaid keys under Settings → Bank feed,
  then Banking → **Connect a bank** and log in to the bank through Plaid's
  widget. New transactions arrive every hour, or press **Sync now** on the
  inbox or the dashboard. When a bank asks for a fresh login the connection
  shows **Re-login needed**; press **Re-login** on *Connect a bank*. The
  **Disconnect** button lives on the same page.
- **CSV (manual).** Download a CSV from the bank's website and use Banking →
  **Import CSV**. Chase, Amex, Capital One, Bank of America, Wells Fargo, Citi,
  Discover, PayPal and Square files are recognised automatically; anything
  else works with the generic column picker. A bare three-column Amex export
  (Date, Description, Amount) is not specific enough to recognise: map the
  columns yourself and tick *Amounts are positive for charges (money out)*.
  Re-importing an overlapping range is safe — duplicates are skipped.
- **By hand.** Banking → **+ Add by hand** for a cash purchase, a check or
  anything the feed missed. Hand-entered rows are the only ones you can
  **edit** or **delete** later (from the transaction page); imported or
  synced rows can only be ignored.

First set up each account under Banking → **Accounts**: name, type
(checking / credit card / …), last 4 digits, and the **opening balance as of
your books start date** (for a card: the amount owed, as a positive number).
Transactions before the opening date are ignored. One account can be the
**default** — it is pre-selected as "paid from" on expenses.

Step-by-step Plaid setup, where the CSV download hides on each bank's site,
and what to do when something looks doubled or upside down:
`docs/BANK_CONNECTIONS.md`.

## Review transactions daily

**Banking** (the sidebar badge shows how many are waiting) lists every
transaction that still needs a decision. For each one, pick the action that
describes what the money was:

| The money was… | Action | What happens |
|---|---|---|
| a purchase, a bill, a fee | pick the category (an expense category, or Shipping labels & freight, Inventory purchases…) and **Save** | An expense row is created in the register, already marked paid from this account |
| something you already typed in (quick capture, a bill) | **Match** → under *Expenses entered by hand* press **Link** | The expense is marked paid; nothing is counted twice |
| a customer deposit | **Match** → tick the payment(s) and press **Link selected payments** — one deposit can cover two or three checks | The payments move from *Payments received, not yet deposited* to the bank |
| a customer deposit you never recorded (Zelle straight into checking) | **Match** → **Record a customer payment for this deposit** | Opens the payment form pre-filled with the amount and date; come back and Link it |
| paying a supplier for product | **Match** → tick the receipt(s) and press **Link selected receipts** | The receipt's bill is marked paid from this account; it drops off *Unpaid bills* |
| paying your credit card, moving money between your accounts | **Transfer** — or **Match** → **Pair** next to the twin in the other account | No expense, no income; money just moved |
| one receipt, several things (a Costco run: supplies + inventory + personal) | open the transaction → **Split** → one line per category, amounts must add up | Each expense-category part becomes its own expense row; the personal part is an owner draw |
| personal | **Personal** | An owner draw (money in: an owner contribution). Shows in equity, not on the P&L |
| a duplicate, or not this business | **Ignore** | Disappears from everything, including the balance |
| reviewed wrong | **Undo** (inbox) / **Undo review** (transaction page) | Back to *Needs review*. Everything the decision had linked is released: the bill's paid date is cleared, payments are unlinked, the transfer twin goes back to review, split parts and auto-created expense rows are removed |

Choosing a different action on an already-reviewed row does the same
release first, so you can change your mind without anything being counted
twice.

Tick **Always categorize like this** when you categorize something that
repeats (Pirate Ship, ULINE, Google Workspace, the Chase monthly fee…) and a
**rule** is created. From then on those transactions are categorized the
moment they arrive and never reach the inbox. Rules live under Banking →
Rules, where you can also run them against the whole inbox. A rule can match
with *Contains*, *Starts with*, *Is exactly* or a regular expression; a regex
that repeats a group that already repeats — `(a+)+`, `(\w+\s?)*` — is
refused when you save it (patterns over 200 characters too), because such a
pattern can stall every import. **Vendors** (Expenses → Vendors) do the
lighter version: when a description contains a vendor's name or one of its
aliases, the vendor's default category is suggested and you confirm with one
click.

Until a transaction is reviewed it sits on your statements as
**Uncategorized expense / income** — visible on purpose, so an unworked inbox
cannot quietly make profit look better than it is.

Every Monday morning the **weekly money review email** (Settings → Bank
feed, sent to the alert email) lists what is waiting: transactions to
review and the oldest one, bills due this week, expenses missing receipts,
auto-created expenses to confirm, and connections that need a re-login.

## Expenses & receipts

The **Expenses** module is the register of everything you spend outside of
inventory. It fills itself from four directions so nothing has to be
reconstructed at year end:

- **From the bank feed** — a categorized card charge *is* an expense. Rows
  created by a rule arrive as *to confirm* (a quick glance, then Confirm).
- **Quick capture** (Expenses → *Quick add*, works on a phone): amount,
  vendor, category, snap the receipt, done. When the card charge arrives the
  inbox matches it to this expense.
- **Recurring templates** (Expenses → Recurring): rent, software, insurance.
  Posted automatically every morning as either an open bill or an auto-paid
  expense; a matching bank transaction later links to it. A monthly template
  keeps its day of the month as the anchor: a template due Jan 31 posts
  Feb 28, then Mar 31 again — it never drifts to the 28th for good.
- **Typed in** with due date, vendor invoice number and "paid from" / "paid
  personally". Paid-personally expenses count fully and show up as an owner
  contribution.

Attach a receipt to every expense — photo, PDF or the vendor's email. The
**Missing receipts** report and the dashboard count whatever has none this
month. Clear that list monthly and the year-end receipts bundle is just a
download.

Also under Expenses:

- **Vendors** — who you pay, their aliases on statements, default category,
  and the **1099** flag. The *1099 contractors* report totals every flagged
  vendor paid at or above the IRS threshold for the year you pick: **$600
  through tax year 2025, $2,000 from 2026** (the threshold box on the report
  defaults to the right one).
- **Categories** — one per ledger account, each mapped to a Schedule C line
  and a deductible percentage (meals 50%).
- **Budgets** — planned spend per category per month or year; the
  *Expenses by month* report shows actual against budget.
- **Mileage** — business miles with purpose, from/to and round trip at the
  IRS rate from Settings; the deduction appears in the year-end package.
- **Unpaid bills (AP aging)** — open expenses and supplier bills aged by
  due date (a bill with no due date is aged from its bill date), with
  buckets for not yet due / 1–30 / 31–60 / over 60 days late. **Mark paid**
  inline when you pay one by check; let the bank feed do it otherwise.
- **Needs review** — the register's *Needs review* filter
  (`Expenses → ?review=yes`, also the dashboard link) lists rows created by
  a rule or a recurring template that still want a human glance.

### Importing a supplier order (Tradepost, distributor portals)

Receiving → **Import an order** turns a supplier's order into a draft RCV
without typing each line:

1. Copy the item rows from the order page or confirmation email (or download
   the portal's CSV export) and paste / upload them.
2. Click **Match products**. Each line is matched to a product by UPC, extra
   barcode or SKU. Unmatched lines can be pointed at an existing product or
   ticked to create a new one (SKU = the code on the order).
3. Fix any amber quantity / cost cells, then **Create supplier order**. You
   land on the new RCV, still open, ready for tracking numbers and
   **Mark received**.

Headers such as `UPC, Description, Qty, Unit Price, Total` are recognised;
without headers each line is scanned for a barcode, a quantity (`x4`,
`Qty: 4`, or a lone number) and the money amounts.

### Tradepost purchases (API)

Receiving → **Tradepost** pulls the fills you bought from Tradepost's Partner
Exchange API, matches them to supplier orders you already logged, tracks
every package with Shippo, and turns the rest into supplier orders.

Setup (once): in Tradepost **Terminal → Settings → API Keys** generate a key
(`tp_live_…`) and paste it into **Settings → Tradepost API key**. A Shippo
token (Settings → Shipping) gives live carrier scans and delivery dates.

How the screen works:

* **Sync.** Fills are pulled automatically when you open the page (if the
  last sync is older than 30 min), hourly in the background, or with
  **Sync now**. Look-back is adjustable (30 days – 2 years).
* **Matching logged orders.** A fill is linked to a supplier order when the
  Tradepost order number (`TPST-…`) appears in that order's **Supplier
  invoice #**, Reference or Notes — so orders you logged by hand show up as
  *Logged* with a link to the RCV. If one didn't match, open
  *already logged? link it* on the row and type the RCV number.
* **Coming in, by product.** The panel above the fill list totals every
  open fill whose order hasn't been received yet, per product: units
  coming, weighted average cost per unit across those fills, total, number
  of orders, what you have on hand now and what your average cost becomes
  once they land.
* **Disputes.** A fill in dispute (or with an open dispute) is logged at
  the *original* price and quantity you bought — the cross price, not
  Tradepost's post-dispute figures, which can move while it is open. The
  row says *original price* and shows the dispute reason. When Tradepost
  settles it, record the outcome on the supplier order (Damaged write-off
  or Return with the credit you received).
* **Logging new fills.** Tick fills and **Log selected as a supplier
  order**, or **Log all new**: one RCV, supplier "Tradepost", one line per
  fill at the fees-in unit cost, order numbers in both Supplier invoice #
  and Reference. Products are matched by Tradepost ID, TCGplayer ID, then
  exact name. A fill that matches nothing is **never** turned into a
  product on its own: the row shows a product picker (match it to
  something you already carry) and a **+ create product** link that opens
  a new-product form prefilled from the order and returns here with the
  fill matched. Either way the match is remembered on the product, so
  every later fill of that item matches itself. *Clear match* forgets it.
* **Open vs closed.** *Open* (the default tab) is every order still in
  play. An order closes by itself when its supplier order is marked
  received; close anything else by hand (**Close selected** — e.g. old
  orders you won't log). Closed orders stay under the *Closed* tab and can
  be reopened. Nothing is ever deleted.
* **Shipping.** Each fill shows its packages (an order can have several):
  carrier, tracking link, status and ETA. Tradepost's label status is shown
  immediately; with Shippo, every undelivered package is re-checked hourly
  and on **Refresh tracking**. Tracking numbers are copied onto the linked
  supplier order, so Receiving's Expected date follows the last box.

Technical notes: GraphQL `platform-api.tradepost.co/graphql`, header
`X-API-Key`, `listOrderExecutions(side: BUY)` with `includeProductData`,
`includePnl`, `includeTransfers` (labels via `shipmentGroup.shippingLabels`),
keyset pagination. Cache model `TradepostFill`; code in
`inventory/tradepost.py`; hourly job `inventory.tasks.sync_tradepost`.

### Not everything arrived (partial receiving)

On an open supplier order click **⚠ Not everything arrived…**, enter the
quantity that actually came in on each line, add a note for the dispute
and **Receive what arrived**. Those units go into stock immediately (this
shipment's freight and duties are spread over them) so you can sell them.
The missing units move to a new linked order marked **Short-shipped**,
with the same supplier, order numbers and unit costs, which stays open:

* when the supplier ships the rest, open it and **Mark received**;
* when they credit or refund you instead, **Cancel missing units**. The
  order closes, its value becomes a supplier credit, and if you had
  already paid for the whole order the short order shows the **refund
  due** — click *Refund received* on its bill when the money lands.

A payment made for the whole order (by hand or matched from Banking) is
shared across the original and the short order by value, so neither one
shows as over- or under-paid. The Tradepost fill stays open until the
short order is received or cancelled. Cancelled orders sit under the
**Cancelled** filter on Receiving and never count as incoming.

### A line was logged against the wrong product

On the supplier order, under the product name on the line, click **wrong
product? change it**, pick the right product and **Move line**. On a
received order the units and their landed cost move out of the wrong
product and into the right one (both weighted averages recomputed); on an
open order the line simply changes. The Tradepost fill behind the line
learns the right product so it won't happen again. Refused if some of the
units were already sold under the wrong product.

### Wrong quantity, right total

Typed 20 cases when it was really 30 for the same money? Every line on a supplier order has
a **wrong qty?** link under the quantity: enter the real count and click **Fix, same total**.
The unit cost rescales so the line total (and the bill) does not move.

* On an open order the line is simply rewritten.
* On a received order the extra or missing units pass through the ledger at $0, so the
  inventory value stays the same and the average cost becomes value ÷ new quantity. The
  landed unit cost is recomputed from the same freight share.
* It is refused once any of that product was sold after the receipt. Then the chain is:
  void the invoice (unapply payments first) → **Un-finalize** the sales order → fix the
  receipt line → fix the sales order line (same link on its rows, "fix, same total") →
  finalize again → create the invoice again. Every step is reversible and the numbers come
  out exactly as if the right quantity had been entered the first time.

Sales orders have the same **fix, same total** control on each line until they are finalized;
the unit price rescales to the cent.

### Undoing things on a supplier order

The **⋯ More** menu at the top of a supplier order holds the undo actions:

* **Undo "Mark received"** — reopens the order, takes the units back out of
  stock at the landed cost they came in at and rolls the weighted average
  cost back. Refused if some of those units have already been sold, or
  while a damaged / returned entry is still active (undo those first).
* **Undo "Mark paid"** — clears a paid date entered by hand. A payment
  matched from Banking is unlinked in Banking instead (send the bank
  transaction back to review).
* **Delete this order** — for orders that were never received (or were
  un-received). Linked Tradepost fills go back to *To log*. Lines and
  packages are removed with the × buttons while the order is open;
  damaged / returned entries have their own *undo*.

### Damaged boxes and returns (after receiving)

On a received supplier order, **Damaged or returned boxes** records what
happened after the fact. The order stays received either way.

* **Damaged — write off.** Boxes that arrived unsellable are taken out of
  stock at the product's average cost. The value is booked as a loss to
  *Inventory adjustments & shrinkage* (5200), less any credit or discount
  the supplier gives you, which comes off the bill. The average cost of the
  remaining units does not change.
* **Returned to supplier.** Boxes sent back leave stock at the landed cost
  they came in at and the weighted average cost is rolled back
  (`(on-hand × avg − qty × landed) ÷ remaining`). The supplier credit
  (defaults to qty × unit cost) reduces the bill; any freight you don't
  get back shows as a small loss.
* **Credits after you paid.** If the bill was already paid, the credit
  becomes *Supplier owes you* on the bill. Click **Refund received** when
  the money comes back (cash basis books the refund on that date).
* **Undo** on any row puts the units back exactly as they were taken out.
  The movement ledger then shows the entry and its reversal (netting to
  zero). If you'd rather the pair not appear at all, **erase** next to an
  undone row removes both lines — allowed only when nothing else moved
  for that product in between, so the before → after chain stays intact.

The Receiving list shows *Refund due* on orders with money coming back.

### A product that is not in inventory yet

On an open supplier order, the "Add item" row has a link **not in inventory yet? + create it**.
It opens the normal new-product form with a box at the top for the qty and unit cost on this
order (anything you had typed in the row is carried over). Saving creates the product, puts the
line on the order and returns you to it. Stock and average cost only move when you mark the
order received, exactly as for any other line.

### Suppliers

Receiving → **Suppliers** lists every supplier with order count, last
order, unpaid bills and what you owe. Open one to rename it (the new name
shows on every past and future order), add contact details, or **merge**
a duplicate into another supplier (its orders move, the duplicate is
retired). The supplier name on any received order links straight to its
edit page and brings you back afterwards.

### Supplier bills on Receiving

A supplier order (Receiving) is also the supplier's **bill**. On the
Receiving document the **Supplier bill** card holds the supplier's invoice
number, the due date, and — when you paid by check or wire outside the feed —
the paid date, check/ref # and the account it was paid from. Once the order
is posted the bill is open (badge **Unpaid**, **Overdue** after the due date)
until a bank payment is matched to it: in the inbox the payment's **Match**
list offers the receipt, and linking it fills in the paid date and account.
Receiving → **Unpaid bills** filters the list to open bills; the *Unpaid
bills* report shows them together with open expenses.

**Prepayments (allocations, pre-orders).** You can pay a supplier before the
product arrives: link the bank payment to the not-yet-posted receipt (the
Match list marks it *not posted yet*), or type the paid date on the Supplier
bill card. The card shows **Prepaid**, and on the accrual books the money
sits in the asset **Supplier deposits & prepayments** — the cash-vs-accrual
bridge calls it *Paid to suppliers ahead of delivery* — until the receipt is
posted. The rule is applied **per supplier**: a deposit paid to Panini is
shown as a prepayment even while you still owe Topps a bill, so one supplier
never hides behind another.

**Supplier refunds.** When a supplier refunds you, the deposit lands in the
inbox like any other. **Match → Link** it to the receipt it belongs to (the
bill's balance goes back up by the refund), or categorize it to *Inventory
purchases* if it is a general credit; either way the refund reduces your
cost of product, on both bases.

## Local deliveries (your driver)

Check **🚐 Local delivery** on a PO and, once it's picked/finalized, it appears
on the **Deliveries** screen under "Ready to schedule". Pick a day, and your
driver (Fulfillment Manager role) sees that day's stops on his phone: tap a
stop for the address, phone, item list and a **Navigate** button; **🗺 Route
from warehouse** builds a Google Maps route from your address in Settings
through every open stop. At drop-off he takes a **proof photo** and taps *Mark
delivered* — the photo is saved on the shipment and the order flips to Shipped.

## Shipping weights & packages

Give each product a **unit weight** (product page, or the `weight_lbs` CSV
column). Every PO then shows its estimated ship weight. On a shipment, the
**package builder** splits the order into boxes: add a box with estimated
dimensions, assign items into it, and the box weight auto-sums from unit
weights (override it after weighing the packed box). Box dims + weights are
what you feed to Pirate Ship / ShipStation / uShip quotes.

## How the money side is meant to be used

- **Your books are cash basis.** Categorize what the bank feed brings in (or
  type expenses in), mark supplier orders paid, and the cash-basis statements
  are your tax books. At year end, open **Accounting → Tax summary PDF**: one
  page with revenue, cost of goods, every expense category mapped to its
  Schedule C line with the deductible share, mileage, sales tax collected vs.
  sent to the state, and 1099 vendors. Send that (plus the two year-end ZIPs
  if your accountant wants detail) and you are done.
- **Accrual is only for "am I building equity?"** The Accounting hub shows
  equity today, the change this month and a 6-month trend on the accrual
  basis, because inventory on the shelf and invoices waiting to be paid count.
  You never need accrual for taxes.
- **Supplier orders:** on a Receiving document, **✓ Mark paid today** records
  the payment with no other details (default bank account, today's date; or
  "paid personally" if no default account is set). The same one-click button
  is on the Receiving list and the Unpaid bills report. Match the bank
  transaction later if you want the exact date and account.

## Pack Up labels (your own case packs, mixed cartons too)

When you pack loose boxes into a fresh carton to sell as one unit, open the
product and click **📦 Pack Up label**. Enter how many are inside, how many
cartons you packed (one label each), the date, your initials and an
optional note (e.g. the RCV they came from). Each label is a 4″×6″
landscape page for the thermal printer: product name, brand / category /
bin, the count in a big box, the SKU barcode (scans into orders, picking
and receiving like any SKU), UPC, box n of N, your company name and contact line (phone and email from Settings) across the top, a PACK UP tag with date and
initials. No cost or price. Print dialog: 4 x 6 in, landscape, no margins,
100%.

**Mixed cartons.** Tick several products on the Inventory page and click **📦 Pack Up label**, or add rows with **+ Add another product** on the builder. The label prints MIXED CARTON with the total units in the box, then one line per product with its SKU barcode, name and count (up to 6 products per label). From a product page the builder opens with that product already filled in.

## Stock list PDF for customers

On Inventory, tick the products (or none for everything), choose the
toggles — **hide 0 stock**, **refresh TCGplayer prices** (pulls a fresh
market price for each sealed product as the PDF is built) — and click
**📄 Stock list PDF**. The PDF carries your logo and contact line, the
date and time, totals, and one row per product grouped by category:
SKU/UPC, name (with available vs committed when some are spoken for),
brand, on hand and TCGplayer market. Tick **Price column on the PDF** to
add a price set as a percentage of each item's TCGplayer market (e.g. 90%),
rounded up, down or to the nearest dollar / 50¢ / 25¢ / cent; items with
no market price print "ask". Your cost and your default wholesale price
never appear. Save or share it from the phone like an invoice.

**Preview prices & margin** (costs role only) opens the owner's view first:
the same selection with each item's price at your % of market next to your
average cost, margin per unit, margin % and totals. Change the % or the
rounding and recalculate until it looks right, then click through to the
customer PDF (with or without the price column) — the PDF uses exactly
that selection and those market prices, and never shows cost.

**Setting prices by hand.** On the preview page every price is an editable box. Type over any of them (margins and the totals update as you type; Enter jumps to the next row) and the PDF uses what you typed. A hand-set price is highlighted, with the % of market figure shown under it; clear the box to go back to that figure. "Reset all to % of market" drops every typed price at once. Items with no market price can be given a price the same way instead of printing "ask".

## Average cost: how it is guaranteed

`inventory/test_cost_integrity.py` drives every stock path through the real
models — Tradepost fills into orders, receipts with freight and duties
split by merchandise value, sales, partial receiving, un-receive and
re-receive (including down to zero), damaged write-offs, returns with undo
and erase, credit-memo restock and void, moving a line to the right
product — and checks the product after **every step** against an
independent weighted-average calculation, plus two invariants: on-hand
equals the sum of the movement ledger, and replaying the ledger reproduces
the stored average. It finishes with 900 randomly ordered operations
across three products on three seeds. Rules: units come in at landed cost
and roll the average (4 dp at each step); sales and write-offs leave at the
average; un-receives, returns and voided restocks leave at the cost they
came in at and roll the average back; when stock hits zero the next units
in start the average fresh.

## Checking a product's average cost

A product's page (costs visible) has **Check average cost**: it replays
every movement in that SKU's ledger — receipts at their landed cost,
un-receives and supplier returns rolling the average back, sales at the
average, revaluations set outright — and compares the result with the
stored average. If they differ it says where the history and the stored
value first part ways and offers **Use $X from history**, which records a
revaluation to that figure. If the ledger itself is wrong (a receipt was
logged at the wrong price and already sold through), use **Set average
cost directly** with a note instead.

## Returns, credit memos and refunds

On an invoice click **↩ Credit / return**. For each item enter how many are
coming back (capped at what hasn't been credited yet), tick whether the
units are physically returning, and optionally set a **restocking fee %**
that is kept back. The credit per unit is the price the customer actually
paid (after any line discount) less the fee; the total is shown live.
**Issue credit memo** takes the credit off the invoice balance immediately.

The credit memo page then drives the rest:

* **Mark returned goods received** — when the boxes arrive, enter what
  came back; those units go into stock at the cost they left at. Anything
  short stays credited but is not restocked. Until then the memo shows
  *awaiting return* and the units are not in inventory.
* **If the invoice was already paid**, the credit is *owed to the
  customer*. Either **Record refund** (date, method, bank account,
  reference — match the bank withdrawal to it later in Banking) or **apply
  the credit to another open invoice** of theirs as store credit (no cash
  moves). Partial amounts are fine; the memo tracks what is still owed.
* An unpaid invoice simply ends up with a smaller balance — nothing to
  pay back.

**Made a mistake on a memo?** The credit memo page has a *Made a mistake*
panel: tick or untick which items are coming back (money unchanged; items
switched to coming back wait to be marked received), or **Void credit
memo** to reverse it completely — the invoice balance goes back up and
any units it restocked leave stock at the cost they came in at — then
issue a fresh one from the invoice. A memo with a refund or moved credit
has to have those removed first (History on the memo page).

Books: accrual posts the credit memo as a sales return against receivables
on its date and the refund clears the customer's credit from the bank
account; cash basis posts the refund itself as the sales return on the day
the money goes out. Store-credit transfers move nothing in the ledger.
Refunds are listed under Payments / AR and on the invoice.

## TCGplayer market prices (sealed product)

For products in the **Sealed TCG Product** category (the name is a setting),
paste the product's tcgplayer.com link on the product's Edit page. The
system pulls the TCGplayer market price at the top of every hour and shows
**your cost as a percentage of market** on the product page, in the Inventory
list ("Mkt %") and on **Reports → Market check**, which lists every priced
product cheapest-relative-to-market first with on-hand value at cost vs. at
market. Green under 70%, blue under 90%, amber under 100%, red at or above
market. Prices come from TCGplayer's public price points, so no keys are
needed; official API keys can be entered in Settings if you have them.

**Case SKUs — apples to apples with the singles.** A case product can carry
a second link: *TCGplayer link of the SINGLE unit inside* (one booster box,
ETB or bundle). Its market price × the product's case pack qty is shown as
**Case at singles' market** next to the case's own market price, with your
cost as a % of that too — so a case that looks expensive against the thin
case market can still show as 78% of what the singles inside sell for. Both
prices refresh hourly; Market check gets *Case at singles* and *Cost % of
singles* columns when any product has a single-unit link.

## What's coming in for a product

Search the product (Inventory search, the top search bar, or 📷 scan) and open
it. The **Incoming** tile shows how many units are on open supplier orders
and the next expected date; the **Incoming** section below lists each open
order with supplier, expected date (the carrier's ETA when tracking is on),
tracking status, quantity, unit cost and line total, plus the total cost and
average cost per unit of everything on the way. The Inventory list has an
**Incoming** column too. Freight and duties are added to the cost when the
order is marked received.

## Tracking an inbound supplier order

On a Receiving document, the **Shipment tracking** card takes any number of
tracking numbers — paste them one per line, or 📷 scan each shipping label and
it adds a line. The carrier is guessed from each number if you leave it blank.
Each box shows its own status, latest scan and ETA; the order's badge sums
them up ("2 of 3 delivered", "In transit (3 boxes)"), and "Expected" follows
the latest carrier ETA until the last box arrives. With a Shippo token set in
Settings the statuses refresh on save, with **↻ Refresh all**, hourly, and
with the **↻ Refresh tracking** button on the Receiving list. Marking the
order received settles every box as delivered.

## Finding a supplier order

The search box at the top of Receiving finds an order by anything on it:
type part of a product's SKU, UPC, extra barcode or name, the supplier's
name, your reference or the supplier's invoice number — or 📷 scan the
shipping label's tracking barcode on the box that just arrived.

## One product, several barcodes

Retail packaging often changes UPC between print runs while the product is
the same. On the product form, **Other barcodes / UPCs** takes extra codes
(one per line, or 📷 scan each). Every code finds the product when scanned
or typed anywhere — picking, order lines, receiving, searches — and they all
share one stock count and one weighted-average cost.

## Picking products

Product pickers (order lines, receiving lines, price lists) are search boxes:
type part of a SKU, UPC or name and the list narrows as you type, showing the
full product name. Pick with a click, the arrow keys and Enter, or the 📷
scanner.

## Themes

**Settings → Appearance** picks the look for everyone who logs in: Classic
(indigo), Ocean, Forest, Sunset, Slate, Dark, Midnight, or "Match the device"
(Classic by day, Dark at night, following the phone's or computer's setting).
Tap a swatch to preview it on the page, then Save.

## Saving an invoice PDF to your phone

On an invoice, **📄 PDF** opens the PDF with a toolbar: **⬇ Save to this
phone** — on iPhone this opens the share sheet, where **Save to Files** keeps
it on the phone (Safari cannot download a PDF silently); on a computer it downloads —
**📤 Share / AirDrop** opens the phone's share sheet so you can AirDrop it,
save it to Files, or send it by text or email, and **Open full screen** shows
the plain PDF. Tick "show account balance" first to include the customer's
total balance on the PDF.

## Scanning barcodes with your phone

Every field where you can type a SKU has a **📷** button next to it: the pick
screen, the PO "scan barcode" box and product picker, the Receiving and
price-list product pickers, the SKU and UPC fields on a product, the
Inventory search, the search bar at the top of every page, and the SKU filter
on the movements report. Tap it, allow camera access once, and point the
phone at the barcode. The code is filled in (and submitted where that makes
sense); on the pick screen the camera stays open so you can scan item after
item. UPC-A/EAN, Code 128/39 and QR codes are read. The camera only works on
an https:// address (your Railway or nginx deployment, or localhost) — plain
http:// over the LAN will show the button but the browser will block the
camera. A Bluetooth or USB scanner still works as before by typing into the
same fields.

## Inventory

- **Starting from an existing business?** Enter opening stock at *your* costs:
  on a new product's form fill "Opening quantity + your cost per unit"; on an
  existing product use an adjustment with the optional **unit cost** field
  (adding at a cost rolls the weighted average, removals never change it); or
  bulk-load via CSV import columns `opening_qty` and `opening_unit_cost`.
  Opening stock lands in *Starting balances (opening balance equity)* on
  the accrual books.
- **Receiving**: enter a supplier order (SKUs, qty, unit cost, freight/duties,
  supplier invoice # and due date). *Mark received* puts stock in, rolls the
  **weighted average landed cost**, and opens the supplier bill.
- **Adjustments**: on any product page — reason code required, everything logged.
  *Personal use* goes to owner draws; damaged/shrinkage/corrections go to
  inventory adjustments on the P&L.
- **Cycle counts**: create a count sheet (all / category / bin), type counted
  quantities, apply — the system writes the deltas.
- **"Why is this SKU at this number?"** — every product page shows the full
  movement ledger: each receipt, sale, adjustment, count, and restock with
  before/after, user, time and source document.
- **Labels**: select products → print Code 128 labels for SKUs or bins.
- **CSV**: import/export products from the Inventory screen.

## Month-end & year-end

### Cash basis vs. accrual basis (the one thing worth understanding)

You file taxes on the **cash basis**: income counts when the money arrives,
costs count when the money leaves. It is simple and it is what the IRS gets.
But it is a poor way to tell how the business is *doing*: the month you buy
$30,000 of product looks like a disaster and the month you sell it looks like
a windfall, even if you made a steady 20% all along.

The **accrual basis** fixes that: revenue counts when you invoice, product
is an asset on the shelf until it is sold (then it is cost of goods sold),
and bills count when you receive them. Accrual profit is the real profit of
the period, and accrual **equity** — assets minus what you owe — is what the
business is worth on paper.

SFL ERP System produces **both from the same documents**, every time you
open a statement; there is nothing to post or close. Settings → Accounting
decides which one you see first (cash, since that is your tax basis). Every
statement has a Cash / Accrual toggle, and **Accounting → Cash vs. accrual**
shows the two side by side with the exact reasons they differ.

### What "building equity" means

> Equity = what you put in + profits kept in the business − what you took out

On the accrual basis that equals **assets** (cash, receivables, inventory at
cost, deposits with suppliers) **minus liabilities** (cards, unpaid supplier
bills, sales tax you have collected but not remitted). If accrual equity is
higher at the end of this month than last — after your draws — the business
grew. If cash is up but equity is flat, you sold inventory you have not
replaced. If equity is up but cash is down, you turned cash into stock or
receivables; fine as long as it keeps turning.

The dashboard shows equity and its change since last month-end;
**Accounting → Equity trend** shows twelve months with a chart; Reports →
*Am I building equity?* is the same page.

### Month-end routine (30 minutes)

Open **Accounting → Month close** (`/accounting/month-close/?month=YYYY-MM`;
the dashboard tile and the Reports page take you to last month). It is a
checklist for one month: the automatic steps show their live count (bank
transactions still to review, expenses to confirm, bills without a due
date, receipts missing) and the manual steps are tick boxes. When every step
is done, **Close the month**; the dashboard tile turns green and the period
lock moves to the month-end. The steps:

1. **Inbox to zero** — every bank transaction reviewed; bank balances on
   Banking → Accounts match the real statements.
2. **Bills** — supplier receipts posted with invoice numbers and due dates;
   recurring expenses confirmed; *Unpaid bills* report looks right.
3. **Receipts** — *Missing receipts* report cleared.
4. **Stock** — spot cycle count; *Month-end inventory valuation* saved.
5. **Statements** — Accounting → Income statement and Balance sheet for the
   month on both bases; *Cash vs. accrual* to understand the gap; *Equity
   trend* to see the direction. Accounting → Year-end package → **Month-end**
   downloads the month's statements as one ZIP if you want to file them.
6. **Sales tax** — Reports → Sales tax report for your filing period
   (monthly/quarterly per Settings) when it is due.
7. **Close the month** on the Month close page (or Accounting → **Close the
   books** through the month-end). Editing a document in a closed period
   then shows a warning (admins can override).

### Year-end (what your tax preparer gets)

Two ZIP packages, both linked from the Reports page and from each other's
page; hand over both.

- **Accounting → Year-end package** (`/accounting/year-end/`): one ZIP for
  the fiscal year with the income statement, balance sheet and cash-vs-accrual
  comparison as **CSV and PDF**, the trial balance on both bases (cash and
  accrual), the general ledger on both bases, the general journal on both
  bases, and a README that tells the preparer which files are cash basis (the
  return) and which are accrual (the true picture). The same ZIP is available
  for any single month.
- **Expenses → Year-end package** (`/expenses/year-end/`): one ZIP with the
  Schedule C worksheet (totals per category with the line and the deductible
  percentage applied), every expense that touches the year with its cash and
  accrual columns, the 1099 vendor list at that year's threshold, the mileage
  deduction, the missing-receipts list, the bills still open on Dec 31, a
  README, and a **`receipts/`** folder holding the receipt file of every
  expense that touches the year — attached to the expense itself or to the
  bank/card transaction it came from — named `date_vendor_amount` (capped at
  200 MB so the ZIP stays practical to email; anything left out is listed in
  the README).
- **Reports → QuickBooks export** if your preparer wants invoices, payments
  and expenses as plain CSVs: pick From/To dates and the file.
- Close the books through December 31 (Accounting → **Close the books**)
  once the return is filed.

### Other reports (Reports page)

- **Operational P&L (margin view)** — revenue, COGS, gross margin, shipping
  pass-through and expenses from invoice cost snapshots; good for margin
  analysis, not a financial statement.
- **Inventory valuation** as of any date, **revenue/profit by customer**,
  **by day of week**, **sales by SKU/category/brand**, **AR aging**,
  **shipping charges vs. costs**, **sales tax**.
- Every report exports to **CSV**, and the financial statements, expense
  reports and operational reports also to **PDF**. CSV only: the general
  journal and general ledger (your accountant imports them), the equity trend
  (it has a chart on screen instead), the expense register and mileage lists,
  and the QuickBooks files.

## Certificates & tax

Upload resale certificates on the customer page. Expired/missing certs show
warnings on the dashboard and customer page. Per customer, choose what
happens without a valid cert: **charge tax** or **block finalization**.

## Settings (admin only)

- **Company identity** — name, PNG logo, address, phone, contacts, website;
  these appear on invoices, POs, packing slips and statements.
- **Invoicing & tax** — default tax rate, invoice layout (Modern/Classic),
  footer, starting numbers and prefixes for PO/Invoice/Credit memo.
- **Accounting** — which basis to show first, fiscal year start month,
  books start date, mileage rate, sales-tax filing frequency.
- **Bank feed (Plaid)** — client ID, secret, sandbox/production, hourly sync
  on/off, the weekly money review email on/off. The green **Plaid
  configured** badge shows when both keys are present (here or in `.env`);
  otherwise it reads *Not configured — CSV import still works*.
- **Alerts** — alert email, daily low-stock digest.
- **Integrations** — ShipStation, Shippo, uShip keys.

## Safety nets

- Nothing is hard-deleted — deletions are recoverable soft-deletes.
- The books are rebuilt from documents on demand, so there is no ledger to
  corrupt or get out of sync; fix the document and the statements follow.
- Global **Activity log** (admin) records who did what and when, including
  every transaction review.
- Nightly `backup_db` keeps 14 compressed database backups.
- Global search (top bar) finds SKUs, customers, PO/invoice/tracking numbers.

## Marketplace buyers (DealernetX and others) and sales tax

On a new order, **+ new customer (DealernetX / other platform)** opens a one-screen quick-add:
name, platform and username, ship-to address, payment terms, and (optionally) their resale
number. Saving creates the customer with a default ship-to and returns to the order form with
them selected. The customer page shows the platform badge.

Sales tax defaults itself on the order form from two facts: where it ships and whether the
customer has a valid resale certificate on file.

* Ships **out of state** → no Florida sales tax, certificate or not (interstate shipment).
* Ships **inside Florida** with a valid certificate on file → no tax.
* Ships **inside Florida** with none → the "Charge sales tax" box is ticked; untick it only if
  you are sure.

Buying "through the platform" is not a substitute for documentation: DealernetX's terms leave
taxes to the buyer and seller. For a Florida buyer you do not need paperwork from them: verify
their sales-tax number on the Department of Revenue's resale-certificate check and record the
authorization number in the **Verification authorization #** field (quick-add or the
certificate form). It is saved as valid through December 31 and must be re-verified each
January. Out-of-state buyers: record their home-state resale number and state.

## Selling fees (DealernetX, Whatnot, eBay…)

Fees a platform charges **you** on a sale go in **Selling fee you pay** on the order form
(with a note such as "DealernetX 3%"). They are never billed to the customer. The order and
its invoice show *Gross profit*, the fee, and **Profit after fees**; the invoice has an
"edit selling fees" link if the amount only becomes known later. Consolidated invoices add
the fees of all their orders. Customer pages and the "Revenue and profit by customer" report
use profit after fees.

The fee is informational on the sale side. The money actually leaves through your card, and
that charge is categorized in Banking as *Bank & merchant fees* (a starter rule does this for
DealernetX), which is where the P&L and taxes count it, once.

## Preorders (selling stock that is still on a supplier order)

Tick **Preorder** on a new order and, optionally, pick the supplier order (RCV) it is waiting on. Confirming a preorder reserves incoming units instead of on-hand stock: the check is on-hand available + units on open supplier orders − units already promised to other preorders. The order shows a violet **Preorder — waiting on stock** badge, does not count against on-hand availability, and stays out of the pick queue.

* **Invoicing** uses the ordinary **Create invoice** screen: a confirmed preorder is listed there (with a ⏳ preorder badge) next to finalized orders, so you can bill it on its own or together with other orders and extra items. An invoice that includes an unshipped preorder is a preorder invoice. The sale is final when the deal is made, so the invoice counts as revenue and profit on its date on both bases, exactly like any other sale. Because the product has not shipped, each preorder line is costed at the **expected landed cost** of the incoming units (on-hand units at today's average blended with the supplier order's price plus its freight and duties). The line shows "est." next to its profit, and the accrual books carry **Product owed to customers (preorders, at cost)** as a liability for what you still have to deliver. When the order ships, the estimate is replaced by the real average cost, the liability clears, and the invoice's profit becomes exact.
* **Release.** When the supplier order is marked received, every waiting preorder whose lines are now on the shelf releases automatically (orders tied to that RCV first, then oldest). From then on it commits stock and can be picked and finalized like any order. If stock arrives another way, the order page offers **Release to picking** once the units are there. Finalizing snapshots the real average cost onto the order and onto the preorder invoice, so COGS and margin are exact.
* **Mixed orders.** Units that are on the shelf when a preorder is confirmed are held for that customer right away (they show as committed), and only the balance is promised from the shipment. Click **Ship in-stock items now** on the waiting order to send the held units today: the balance moves to a linked preorder (same prices, waiting on the same RCV, no second shipping charge) and the original becomes a normal order. The split is refused while a whole-order preorder invoice exists; void it first and invoice each part on its own.
* A short shipment releases only the preorders that fit; the rest wait for the short order.
* The product page's Incoming tile and the dashboard's Incoming inventory tile show how many incoming units are **presold**. The RCV page lists the customer preorders waiting on it.
* A preorder with an invoice cannot be cancelled until that invoice is voided; voiding frees the reserved units again. Un-finalize puts the stock back and defers the invoice's revenue again.
