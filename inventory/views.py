import csv
import io
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from urllib.parse import urlencode
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from core.csvutils import csv_response
from core.models import log_activity
from core.roles import can_see_costs, module_required
from inventory.forms import (ReceiptBillForm, ReceiptPackageForm, SupplierForm, AdjustmentForm, CycleCountForm, PriceListForm,
                             PriceListItemForm, ProductForm, ReceiptForm,
                             ReceiptLineForm)
from inventory.models import (Brand, Category, CycleCount, CycleCountLine,
                              PriceList, PriceListItem, Product, Receipt,
                              ReceiptLine, StockAdjustment, StockMovement, Supplier)


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------
def filter_products(params):
    """The Inventory list's filters, shared with the stock-list PDF and labels.

    q: every word must appear in SKU / name / UPC / bin / extra barcode
       ("prismatic etb" finds both words anywhere); a word starting with -
       excludes ("bundle -case"); "quoted phrases" match as one.
    category / brand: ids.  in_stock=1: on hand > 0.  active=1.  low=1.
    """
    import shlex
    qs = Product.objects.select_related("category", "brand").order_by("sku")
    q = (params.get("q") or "").strip()
    if q:
        try:
            words = shlex.split(q)
        except ValueError:
            words = q.split()
        for w in words:
            neg = w.startswith("-") and len(w) > 1
            term = w[1:] if neg else w
            cond = (models.Q(sku__icontains=term) | models.Q(name__icontains=term) |
                    models.Q(upc__icontains=term) | models.Q(bin_location__icontains=term) |
                    models.Q(barcodes__code__icontains=term) | models.Q(description__icontains=term))
            qs = qs.exclude(cond) if neg else qs.filter(cond)
        qs = qs.distinct()
    cat = params.get("category")
    if cat and str(cat).isdigit():
        qs = qs.filter(category_id=cat)
    brand = params.get("brand")
    if brand and str(brand).isdigit():
        qs = qs.filter(brand_id=brand)
    if params.get("active") == "1":
        qs = qs.filter(active=True)
    if params.get("in_stock") == "1":
        qs = qs.filter(qty_on_hand__gt=0)
    products = list(qs)
    if params.get("low") == "1":
        products = [p for p in products if p.is_low_stock and p.active]
    return products


@module_required("inventory")
def product_list(request):
    if request.method == "POST" and request.POST.get("action") == "refresh_market":
        if not can_see_costs(request.user):
            messages.error(request, "You don't have permission to refresh market prices.")
        else:
            from inventory.pricing import refresh_all
            messages.success(request, refresh_all() + " TCGplayer market prices also refresh on their own at the top of every hour.")
        from django.http import QueryDict
        back = QueryDict(request.POST.get("qs") or "", mutable=False).urlencode()
        return redirect(f"{reverse('product_list')}{'?' + back if back else ''}")
    products = filter_products(request.GET)

    if request.GET.get("export") == "csv":
        show_costs = can_see_costs(request.user)
        header = ["sku", "name", "description", "category", "brand", "upc",
                  "case_pack_qty", "unit_of_measure", "weight_lbs",
                  "default_price", "msrp",
                  "reorder_point", "bin_location", "active",
                  "qty_on_hand", "qty_committed", "qty_available"]
        if show_costs:
            header += ["avg_cost", "inventory_value"]
        rows = []
        for p in products:
            row = [p.sku, p.name, p.description, p.category or "", p.brand or "",
                   p.upc, p.case_pack_qty, p.unit_of_measure,
                   p.weight_lbs if p.weight_lbs is not None else "",
                   p.default_price,
                   p.msrp or "", p.reorder_point, p.bin_location,
                   "1" if p.active else "0",
                   p.qty_on_hand, p.qty_committed, p.qty_available]
            if show_costs:
                row += [p.avg_cost, p.inventory_value]
            rows.append(row)
        return csv_response("products.csv", header, rows)

    return render(request, "inventory/product_list.html", {
        "products": products, "categories": Category.objects.all(),
        "brands": Brand.objects.all(),
    })


@module_required("inventory")
def product_import(request):
    """CSV upsert keyed on SKU."""
    if request.method == "POST" and request.FILES.get("file"):
        decoded = request.FILES["file"].read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(decoded))
        created = updated = errors = 0
        for i, row in enumerate(reader, start=2):
            sku = (row.get("sku") or "").strip()
            if not sku:
                errors += 1
                continue
            try:
                defaults = {}
                for field in ["name", "description", "upc", "bin_location"]:
                    if row.get(field) is not None:
                        defaults[field] = row[field].strip()
                for field in ["case_pack_qty", "reorder_point"]:
                    if row.get(field):
                        defaults[field] = int(row[field])
                for field in ["default_price", "msrp", "weight_lbs"]:
                    if row.get(field):
                        defaults[field] = Decimal(row[field])
                if row.get("unit_of_measure"):
                    defaults["unit_of_measure"] = row["unit_of_measure"].strip().lower()
                if row.get("category"):
                    defaults["category"], _ = Category.objects.get_or_create(
                        name=row["category"].strip())
                if row.get("brand"):
                    defaults["brand"], _ = Brand.objects.get_or_create(
                        name=row["brand"].strip())
                if row.get("active") not in (None, ""):
                    defaults["active"] = row["active"].strip() in ("1", "true", "yes")
                obj, was_created = Product.all_objects.update_or_create(
                    sku=sku, defaults=defaults)
                if obj.is_deleted:
                    obj.restore()
                # Opening stock columns: opening_qty (+ optional opening_unit_cost)
                # sets on-hand to that count via an adjustment at your cost.
                if row.get("opening_qty"):
                    target = int(row["opening_qty"])
                    delta = target - obj.qty_on_hand
                    if delta != 0:
                        cost = (Decimal(row["opening_unit_cost"])
                                if row.get("opening_unit_cost") else None)
                        StockAdjustment.create_and_apply(
                            product=obj, qty_delta=delta, reason="opening",
                            unit_cost=cost, user=request.user,
                            note="Opening stock via CSV import")
                # set_avg_cost: force the weighted average cost to this value
                # regardless of quantity (audited zero-qty revaluation).
                if row.get("set_avg_cost"):
                    obj.refresh_from_db()
                    obj.revalue_cost(Decimal(row["set_avg_cost"]),
                                     user=request.user,
                                     note="Cost set via CSV import")
                created += was_created
                updated += (not was_created)
            except (ValueError, InvalidOperation):
                errors += 1
        log_activity(request.user, "product_import", note=f"{created} created, {updated} updated")
        messages.success(request, f"Import done: {created} created, {updated} updated, {errors} rows skipped.")
    return redirect("product_list")


def _maybe_refresh_market(request, product):
    """Pull the TCGplayer price(s) as soon as an id is saved (sealed product only)."""
    if not product.tcgplayer_id and not product.tcgplayer_unit_id:
        return
    from inventory.pricing import eligible_category_name, refresh_product, refresh_unit_price
    if not product.market_eligible:
        messages.info(request, f"TCGplayer id saved, but market prices only apply to the "
                               f"\"{eligible_category_name()}\" category.")
        return
    ok, msg = refresh_product(product) if product.tcgplayer_id else refresh_unit_price(product)
    (messages.success if ok else messages.warning)(request, msg)


@module_required("inventory")
def product_create(request):
    initial, back_fill = {}, None
    if request.method == "GET" and request.GET.get("tradepost"):
        from inventory.models import TradepostFill
        back_fill = TradepostFill.objects.filter(execution_id=request.GET["tradepost"]).first()
        if back_fill:
            name = back_fill.product_name
            if back_fill.set_name and back_fill.set_name.lower() not in name.lower():
                name = f"{back_fill.set_name} — {name}"
            initial = {"name": name[:250], "tcgplayer": back_fill.tcgplayer_id or "",
                       "sku": f"TP-{back_fill.tcgplayer_id}" if back_fill.tcgplayer_id else "",
                       "default_price": (back_fill.unit_cost * Decimal("1.25")).quantize(Decimal("0.01"))}
    back_receipt = None
    rid = (request.GET.get("receipt") or request.POST.get("receipt") or "").strip()
    if rid.isdigit():
        back_receipt = Receipt.objects.filter(pk=int(rid), posted=False).first()
    form = ProductForm(request.POST or None, request.FILES or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        from inventory.models import TradepostFill
        fill_id = request.POST.get("tradepost_fill") or ""
        from django.urls import reverse
        from django.utils.html import format_html
        product = form.save()
        form.save_barcodes(product)
        _maybe_refresh_market(request, product)
        log_activity(request.user, "create", product)
        label_url = f"{reverse('product_labels')}?id={product.pk}&copies=1&mode=sku"
        messages.info(request, format_html(
            '🏷 <a href="{}" target="_blank" class="underline font-semibold">'
            'Print the 2×1 barcode label for {}</a>', label_url, product.sku))
        qty = form.cleaned_data.get("initial_qty")
        cost = form.cleaned_data.get("initial_unit_cost")
        if qty:
            StockAdjustment.create_and_apply(
                product=product, qty_delta=qty, reason="opening",
                unit_cost=cost, user=request.user,
                note="Opening stock entered at product creation")
            messages.success(request,
                             f"{product.sku} created with {qty} on hand"
                             + (f" at ${cost}/unit." if cost is not None else "."))
        else:
            messages.success(request, f"{product.sku} created.")
        if fill_id:
            fill = TradepostFill.objects.filter(execution_id=fill_id).first()
            if fill:
                fill.matched_product = product
                fill.save(update_fields=["matched_product"])
                if fill.config_id:
                    product.tradepost_config_id = fill.config_id
                    product.save(update_fields=["tradepost_config_id"])
                    TradepostFill.objects.filter(config_id=fill.config_id, matched_product__isnull=True)\
                        .update(matched_product=product)
                messages.success(request, f"{fill.product_name} is now matched to {product.sku}.")
                return redirect("receipt_tradepost")
        if back_receipt:
            # Opened from a supplier order: put the new product straight on it.
            try:
                rq = int(request.POST.get("receipt_qty") or 0)
            except ValueError:
                rq = 0
            try:
                rc = Decimal(request.POST.get("receipt_unit_cost") or "0")
            except Exception:
                rc = Decimal("0")
            if rq > 0:
                ReceiptLine.objects.create(receipt=back_receipt, product=product, qty=rq, unit_cost=rc)
                messages.success(request, f"{product.sku} added to RCV-{back_receipt.pk}: {rq} × ${rc}.")
            else:
                messages.info(request, f"{product.sku} created. Add it to RCV-{back_receipt.pk} below.")
            return redirect("receipt_detail", back_receipt.pk)
        return redirect("product_detail", product.pk)
    return render(request, "inventory/product_form.html", {
        "form": form, "product": None, "back_receipt": back_receipt,
        "receipt_qty": request.GET.get("qty") or "", "receipt_unit_cost": request.GET.get("unit_cost") or ""})


@module_required("inventory")
def product_edit(request, pk):
    product = get_object_or_404(Product, pk=pk)
    form = ProductForm(request.POST or None, request.FILES or None, instance=product)
    if request.method == "POST" and form.is_valid():
        changes = {f: str(form.cleaned_data.get(f)) for f in form.changed_data}
        form.save()
        form.save_barcodes(product)
        _maybe_refresh_market(request, product)
        log_activity(request.user, "update", product, changes=changes)
        messages.success(request, f"{product.sku} saved.")
        return redirect("product_detail", product.pk)
    return render(request, "inventory/product_form.html", {"form": form, "product": product})


@module_required("inventory")
def product_delete(request, pk):
    product = get_object_or_404(Product, pk=pk)
    if request.method == "POST":
        # Safety: never delete a product that's still on an open order —
        # that would corrupt picking/finalization.
        from orders.models import POLine, PurchaseOrder
        open_orders = (POLine.objects
                       .filter(product=product, is_deleted=False,
                               po__is_deleted=False,
                               po__status__in=[PurchaseOrder.DRAFT,
                                               PurchaseOrder.CONFIRMED,
                                               PurchaseOrder.PICKING,
                                               PurchaseOrder.PICKED,
                                               PurchaseOrder.FINALIZED,
                                               PurchaseOrder.INVOICED])
                       .select_related("po")
                       .values_list("po__number", flat=True).distinct())
        open_orders = list(open_orders)
        if open_orders:
            messages.error(request,
                           f"Can't delete {product.sku} — it's on open order(s): "
                           f"{', '.join(open_orders[:5])}. Ship or cancel them first.")
            return redirect("product_detail", pk)
        product.delete(user=request.user)
        log_activity(request.user, "delete", product)
        messages.success(request, f"{product.sku} deleted. Its history stays in "
                                  "the ledger and it can be restored by an admin.")
        return redirect("product_list")
    return redirect("product_detail", pk)


@module_required("inventory")
def product_deleted(request):
    """Products that were deleted (hidden) and can be brought back."""
    if request.method == "POST":
        product = get_object_or_404(Product.all_objects, pk=request.POST.get("pk"), is_deleted=True)
        clash = Product.objects.filter(sku=product.sku).exclude(pk=product.pk).first()
        if clash:
            messages.error(request, f"Another live product already uses SKU {product.sku}. Rename that one first, then restore.")
            return redirect("product_deleted")
        product.restore()
        log_activity(request.user, "restore", product)
        messages.success(request, f"{product.sku} — {product.name} restored, with its stock history, costs and quantity intact.")
        return redirect("product_detail", product.pk)
    rows = Product.all_objects.filter(is_deleted=True).select_related("category", "brand", "deleted_by").order_by("-deleted_at")[:200]
    return render(request, "inventory/product_deleted.html", {"rows": rows})


@module_required("inventory")
def product_detail(request, pk):
    product = get_object_or_404(Product, pk=pk)
    adj_form = AdjustmentForm()
    if request.method == "POST" and request.POST.get("action") == "refresh_market":
        from inventory.pricing import refresh_product, refresh_unit_price
        ok, msg = refresh_product(product) if product.tcgplayer_id else refresh_unit_price(product)
        (messages.success if ok else messages.warning)(request, msg)
        return redirect("product_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "recalc_cost":
        if not can_see_costs(request.user):
            messages.error(request, "You don't have permission to change costs.")
            return redirect("product_detail", pk)
        avg, qty, _ = product.replay_cost_history()
        if avg == product.avg_cost:
            messages.info(request, "The average cost already matches the movement history.")
        else:
            product.revalue_cost(avg, user=request.user, note="Recalculated from the movement ledger")
            messages.success(request, f"Average cost recalculated from history: ${avg}.")
        return redirect("product_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "revalue":
        if not can_see_costs(request.user):
            messages.error(request, "You don't have permission to change costs.")
            return redirect("product_detail", pk)
        try:
            new_cost = Decimal(request.POST.get("new_avg_cost", "").strip())
            if new_cost < 0:
                raise InvalidOperation
        except InvalidOperation:
            messages.error(request, "Enter a valid cost.")
            return redirect("product_detail", pk)
        product.revalue_cost(new_cost, user=request.user,
                             note=request.POST.get("note", ""))
        messages.success(request, f"Average cost set to ${new_cost}.")
        return redirect("product_detail", pk)
    if request.method == "POST":
        adj_form = AdjustmentForm(request.POST)
        if adj_form.is_valid():
            try:
                unit_cost = adj_form.cleaned_data.get("unit_cost")
                if unit_cost is not None and not can_see_costs(request.user):
                    unit_cost = None  # cost entry reserved for cost-permitted users
                StockAdjustment.create_and_apply(
                    product=product, user=request.user,
                    qty_delta=adj_form.cleaned_data["qty_delta"],
                    reason=adj_form.cleaned_data["reason"],
                    unit_cost=unit_cost,
                    note=adj_form.cleaned_data["note"])
                messages.success(request, "Adjustment applied.")
                return redirect("product_detail", pk)
            except ValidationError as e:
                messages.error(request, "; ".join(e.messages))
    movements = product.movements.select_related("user")[:200]
    incoming = list(product.incoming_lines())
    replay_avg, replay_qty, replay_steps = product.replay_cost_history()
    return render(request, "inventory/product_detail.html", {
        "replay_avg": replay_avg, "replay_qty": replay_qty,
        "replay_mismatch": replay_avg != product.avg_cost,
        "replay_first_bad": next((st for st in replay_steps if st["mismatch"]), None),
        "product": product, "movements": movements, "adj_form": adj_form,
        "show_costs": can_see_costs(request.user),
        "incoming": incoming, "incoming_summary": product.incoming_summary,
    })


@module_required("inventory")
def toggle_low_stock_mute(request, pk):
    """Mute/unmute low-stock alerts for one product (dashboard 🔕 button)."""
    product = get_object_or_404(Product, pk=pk)
    if request.method == "POST":
        product.low_stock_alert_muted = not product.low_stock_alert_muted
        product.save(update_fields=["low_stock_alert_muted"])
        log_activity(request.user,
                     "low_stock_muted" if product.low_stock_alert_muted else "low_stock_unmuted",
                     product)
        messages.success(request,
                         f"Low-stock alerts {'muted' if product.low_stock_alert_muted else 'back on'} "
                         f"for {product.sku}.")
    ref = request.META.get("HTTP_REFERER")
    return redirect(ref) if ref else redirect("product_detail", pk=pk)


def _stock_list_build(g, allow_refresh=True):
    """Shared by the preview page and the PDF: pick products, refresh market,
    work out list prices. Returns a context dict."""
    from collections import OrderedDict
    from core.models import CompanySettings
    from inventory.pricing import price_from_market
    ids = g.getlist("id")
    if ids:
        qs = list(Product.objects.filter(active=True, pk__in=ids).select_related("brand", "category"))
    else:
        qs = [p for p in filter_products(g) if p.active]          # everything the current filters match
    hide_zero = g.get("hide_zero", "1") != "0"
    show_market = g.get("market", "1") != "0"
    try:
        price_pct = Decimal(g.get("price_pct") or "0")
    except InvalidOperation:
        price_pct = Decimal("0")
    show_price = g.get("show_price", "0") == "1" and price_pct > 0
    round_to = g.get("round_to", "0") if g.get("round_to", "0") in ("0", "0.25", "0.5", "1") else "0"
    round_dir = g.get("round_dir", "nearest") if g.get("round_dir") in ("up", "down", "nearest") else "nearest"
    # refresh whenever market prices are used at all (shown, or behind the price column)
    refresh = allow_refresh and (show_market or show_price) and g.get("refresh", "1") != "0"
    products = [p for p in qs if (p.qty_on_hand > 0 or not hide_zero)]
    refreshed = False
    if refresh:
        from inventory.pricing import get_provider, refresh_product, refresh_unit_price
        provider = get_provider()
        for p in products:
            if not p.market_eligible:
                continue
            if p.tcgplayer_id:
                refresh_product(p, provider)
                refreshed = True
            elif p.tcgplayer_unit_id:
                refresh_unit_price(p, provider)
                refreshed = True
    products.sort(key=lambda x: ((x.category.name if x.category_id else "~"), x.sku))
    groups = OrderedDict()
    for p in products:
        groups.setdefault(p.category.name if p.category_id else "Other", []).append(p)
    # cases can be priced against the single box's market × case qty instead of
    # the case's own market: ticked per product on the preview page
    singles = set(g.getlist("singles"))
    for p in products:
        p.can_price_vs_singles = bool(p.case_market_from_units)
        p.price_vs_singles = p.can_price_vs_singles and str(p.pk) in singles
        p.price_basis = p.case_market_from_units if p.price_vs_singles else p.market_price
        p.auto_price = price_from_market(p.price_basis, price_pct, round_to, round_dir) if price_pct > 0 else None
        p.list_price = p.auto_price
        # a price typed on the preview page wins over the % of market
        p.price_overridden = False
        raw = (g.get(f"px_{p.pk}") or "").replace("$", "").replace(",", "").strip()
        if raw:
            try:
                manual = Decimal(raw).quantize(Decimal("0.01"))
                if manual > 0:
                    p.list_price = manual
                    p.price_overridden = p.auto_price is None or manual != p.auto_price
            except InvalidOperation:
                pass
        if p.list_price is not None:
            p.margin_unit = (p.list_price - p.avg_cost).quantize(Decimal("0.01"))
            p.margin_pct = ((p.list_price - p.avg_cost) / p.list_price * 100).quantize(Decimal("0.1")) if p.list_price else None
            p.cost_pct_of_price = (p.avg_cost / p.list_price * 100).quantize(Decimal("0.1")) if p.list_price else None
        else:
            p.margin_unit = p.margin_pct = p.cost_pct_of_price = None
    round_words = {"0": "to the cent", "0.25": "to the nearest 25¢", "0.5": "to the nearest 50¢", "1": "to the nearest dollar"}[round_to]
    if round_to != "0":
        round_words = round_words.replace("nearest", {"up": "next", "down": "previous", "nearest": "nearest"}[round_dir])
        if round_dir == "up":
            round_words = round_words.replace("to the next", "up to the next")
        elif round_dir == "down":
            round_words = round_words.replace("to the previous", "down to the previous")
    priced = [p for p in products if p.list_price is not None]
    return {
        "company": CompanySettings.get(), "generated": timezone.localtime(), "rows": products,
        "groups": [{"name": k, "rows": v} for k, v in groups.items()],
        "total_units": sum(p.qty_on_hand for p in products),
        "show_market": show_market, "show_price": show_price, "refreshed": refreshed,
        "ncols": 4 + (1 if show_market else 0) + (1 if show_price else 0),
        "price_pct": price_pct, "round_to": round_to, "round_dir": round_dir, "round_words": round_words,
        "hide_zero": hide_zero, "refresh": refresh, "ids": ids, "singles": sorted(singles),
        "n_vs_singles": sum(1 for p in products if p.price_vs_singles),
        "n_manual": sum(1 for p in products if p.price_overridden),
        # owner-only totals for the preview (never rendered in the PDF)
        "total_cost": sum((p.avg_cost * p.qty_on_hand for p in products), Decimal("0")).quantize(Decimal("0.01")),
        "total_at_price": sum((p.list_price * p.qty_on_hand for p in priced), Decimal("0")).quantize(Decimal("0.01")),
        "priced_cost": sum((p.avg_cost * p.qty_on_hand for p in priced), Decimal("0")).quantize(Decimal("0.01")),
        "n_unpriced": len(products) - len(priced),
    }


@module_required("inventory")
def stock_list_preview(request):
    """Owner's look before the customer PDF: the price each item would get
    at the chosen % of market, your cost and the margin — then one click to
    the PDF (which never shows cost)."""
    if not can_see_costs(request.user):
        return redirect("stock_list_pdf")
    g = request.GET.copy()
    g.setdefault("show_price", "1")
    g.setdefault("price_pct", "90")
    g.setdefault("round_to", "1")
    ctx = _stock_list_build(g)
    # the PDF link reuses the exact same selection; market was just refreshed, so don't refresh twice
    keep = g.copy()
    keep["refresh"] = "0"
    keep["show_price"] = "1" if ctx["price_pct"] > 0 else "0"
    keep["market"] = "1" if ctx["show_market"] else "0"
    ctx["pdf_query"] = keep.urlencode()
    ctx["pdf_query_noprice"] = (lambda q: (q.__setitem__("show_price", "0"), q.urlencode())[1])(keep.copy())
    # same page with every typed price dropped (back to % of market)
    reset = g.copy()
    for k in [k for k in reset.keys() if k.startswith("px_")]:
        del reset[k]
    reset["refresh"] = "0"
    ctx["reset_query"] = reset.urlencode()
    ctx["filters_query"] = "&".join(f"{k}={v}" for k, v in g.items() if k in ("q", "category", "brand", "active", "in_stock", "low") and v)
    return render(request, "inventory/stock_list_preview.html", ctx)


@module_required("inventory")
def stock_list_pdf(request):
    """Customer-facing PDF of what's in stock: quantities as of now, TCGplayer
    market refreshed on the spot, optional price as a % of market. Never cost."""
    from core.pdf import pdf_response
    g = request.GET if request.method == "GET" else request.POST
    ctx = _stock_list_build(g)
    for key in ("total_cost", "priced_cost"):          # belt and braces: cost never reaches the PDF template
        ctx.pop(key, None)
    return pdf_response("pdf/stock_list.html", ctx, f"stock-list-{ctx['generated']:%Y-%m-%d-%H%M}.pdf", inline=True)


@module_required("inventory")
def repack_label(request, pk):
    """Old per-product entry point: opens the Pack Up builder with this product."""
    q = request.GET.copy()
    q.setlist("p", [str(pk)])
    if q.get("count"):
        q.setlist("n", [q.get("count")])
    return redirect(f"{reverse('packup_label')}?{q.urlencode()}")


def _barcode_png(value, height=14.0):
    import base64
    import barcode
    from barcode.writer import ImageWriter
    code = barcode.get("code128", value, writer=ImageWriter())
    buf = io.BytesIO()
    code.write(buf, options={"module_height": height, "write_text": False, "quiet_zone": 3.0, "dpi": 300})
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


@module_required("inventory")
def packup_label(request):
    """4×6 landscape thermal label for a carton you packed yourself (your own
    case pack). One product, or a MIXED carton with several products: each
    product gets its SKU barcode and the count inside, plus the total, box n of
    N, packed date / by and a note. Internal — never cost or price.

    GET ``p`` (product ids) and ``n`` (counts) in parallel; without counts the
    builder form is shown with the given products pre-filled."""
    from core.models import CompanySettings
    g = request.GET
    ids = [x for x in g.getlist("p") if x]
    counts = g.getlist("n")
    products = list(Product.objects.filter(pk__in=ids)) if ids else []
    by_id = {str(p.pk): p for p in products}
    rows = [(by_id[x], (counts[i] if i < len(counts) else "")) for i, x in enumerate(ids) if x in by_id]
    have_counts = any(c for _, c in rows)
    picker = Product.objects.filter(active=True).select_related("brand").order_by("sku")
    if not rows or not have_counts:
        if not rows:
            rows = [(None, "")]
        return render(request, "inventory/repack_form.html", {
            "rows": rows, "picker": picker, "today": timezone.localdate(),
            "boxes": g.get("boxes", "1"), "by": g.get("by", ""), "note": g.get("note", "")})
    items = []
    for prod, c in rows:
        try:
            cnt = int(c or 0)
        except ValueError:
            cnt = 0
        if cnt <= 0:
            continue
        items.append({"product": prod, "count": cnt, "img": _barcode_png(prod.barcode_value(), 14.0 if len(rows) == 1 else 9.0)})
    if not items:
        messages.error(request, "Enter how many of each product is in the carton.")
        return redirect(f"{reverse('packup_label')}?" + "&".join(f"p={p.pk}" for p, _ in rows if p))
    if len(items) > 6:
        messages.error(request, "A 4×6 label fits at most 6 different products. Split the carton onto two labels.")
        return redirect(f"{reverse('packup_label')}?" + "&".join(f"p={it['product'].pk}&n={it['count']}" for it in items[:6]))
    try:
        boxes = max(1, min(int(g.get("boxes") or 1), 200))
    except ValueError:
        boxes = 1
    try:
        packed = timezone.datetime.fromisoformat(g.get("date")).date() if g.get("date") else timezone.localdate()
    except ValueError:
        packed = timezone.localdate()
    company = CompanySettings.get()
    contact = " · ".join(x for x in [company.phone, company.email] if x)
    return render(request, "inventory/repack_label.html", {
        "contact": contact, "company": company,
        "items": items, "mixed": len(items) > 1, "total": sum(it["count"] for it in items),
        "product": items[0]["product"], "img": items[0]["img"], "count": items[0]["count"],
        "labels": [{"n": i + 1, "of": boxes} for i in range(boxes)],
        "packed": packed, "by": (g.get("by") or "").strip()[:12], "note": (g.get("note") or "").strip()[:80],
    })


@module_required("inventory")
def product_labels(request):
    """Printable 2" x 1" Code 128 labels for SKUs and/or bin locations."""
    import base64

    from core.models import CompanySettings

    import barcode
    from barcode.writer import ImageWriter

    ids = request.GET.getlist("id") or request.POST.getlist("id")
    copies = int(request.GET.get("copies", request.POST.get("copies", 1)) or 1)
    mode = request.GET.get("mode", request.POST.get("mode", "sku"))
    products = Product.objects.filter(pk__in=ids) if ids else Product.objects.none()

    labels = []
    seen_bins = set()
    for p in products:
        if mode == "bin":
            if not p.bin_location or p.bin_location in seen_bins:
                continue
            seen_bins.add(p.bin_location)
            value, title, sub = p.bin_location, p.bin_location, "BIN LOCATION"
        else:
            value, title, sub = p.barcode_value(), p.sku, p.name[:40]
        # High-DPI PNG, bars only (the SKU is printed by the template),
        # quiet zone preserved for reliable scanning on 2" labels.
        code = barcode.get("code128", value, writer=ImageWriter())
        buf = io.BytesIO()
        code.write(buf, options={"module_height": 12.0, "write_text": False,
                                 "quiet_zone": 2.0, "dpi": 300})
        img_b64 = base64.b64encode(buf.getvalue()).decode()
        for _ in range(copies):
            labels.append({"img": f"data:image/png;base64,{img_b64}",
                           "title": title, "sub": sub})
    return render(request, "inventory/labels.html", {"labels": labels, "company": CompanySettings.get()})


# ---------------------------------------------------------------------------
# Receiving (supplier orders)
# ---------------------------------------------------------------------------
@module_required("receiving")
def supplier_list(request):
    from django.db.models import Count, Max
    suppliers = (Supplier.objects.annotate(n_orders=Count("receipts", filter=models.Q(receipts__is_deleted=False)),
                                           last_order=Max("receipts__date"))
                 .order_by("name"))
    rows = []
    for sup in suppliers:
        open_bills = [r for r in sup.receipts.filter(is_deleted=False, posted=True)
                      .prefetch_related("lines", "supplier_payments", "adjustments") if not r.is_paid]
        rows.append({"s": sup, "owed": sum((r.balance_due for r in open_bills), Decimal("0")),
                     "n_unpaid": len(open_bills)})
    return render(request, "inventory/supplier_list.html", {"rows": rows})


@module_required("receiving")
def supplier_edit(request, pk=None):
    supplier = get_object_or_404(Supplier, pk=pk) if pk else None
    form = SupplierForm(request.POST or None, instance=supplier)
    others = Supplier.objects.exclude(pk=pk).order_by("name") if supplier else []
    if request.method == "POST" and request.POST.get("action") == "merge" and supplier:
        target = Supplier.objects.filter(pk=request.POST.get("into")).exclude(pk=supplier.pk).first()
        if not target:
            messages.error(request, "Pick the supplier to merge into.")
            return redirect("supplier_edit", supplier.pk)
        from django.db import transaction
        with transaction.atomic():
            n = Receipt.all_objects.filter(supplier=supplier).update(supplier=target)
            supplier.is_deleted, supplier.deleted_at = True, timezone.now()
            supplier.save(update_fields=["is_deleted", "deleted_at"])
        log_activity(request.user, "merge", target, note=f"Merged supplier {supplier.name} ({n} orders) into {target.name}")
        messages.success(request, f"Merged “{supplier.name}” into “{target.name}” — {n} order{'s' if n != 1 else ''} moved.")
        return redirect("supplier_edit", target.pk)
    if request.method == "POST" and request.POST.get("action") != "merge" and form.is_valid():
        old = supplier.name if supplier else None
        supplier = form.save()
        log_activity(request.user, "update" if old else "create", supplier,
                     changes={"name": [old, supplier.name]} if old and old != supplier.name else None)
        messages.success(request, f"Supplier “{supplier.name}” saved." if old else f"Supplier “{supplier.name}” added.")
        return redirect(request.POST.get("next") or "supplier_list")
    return render(request, "inventory/supplier_form.html", {
        "form": form, "supplier": supplier, "others": others, "next": request.GET.get("next") or "",
        "orders": supplier.receipts.filter(is_deleted=False).order_by("-date", "-id")[:25] if supplier else []})


@module_required("receiving")
def receipt_list(request):
    if request.method == "POST" and request.POST.get("action") == "refresh_tracking":
        from inventory.tracking import refresh_receipt
        from shipping.providers import get_provider
        provider = get_provider("shippo")
        if not provider.is_configured():
            messages.warning(request, "Add a Shippo token in Settings to refresh tracking automatically; "
                                      "the tracking links still open the carrier's page.")
            return redirect(request.get_full_path())
        open_tracked = (Receipt.objects.filter(is_deleted=False, posted=False, cancelled_at__isnull=True, packages__isnull=False)
                        .exclude(packages__status="DELIVERED").distinct())
        ok = failed = 0
        for r in open_tracked:
            good, _ = refresh_receipt(r, provider)
            ok += good
            failed += (not good)
        if ok or failed:
            messages.success(request, f"Tracking refreshed on {ok} order{'s' if ok != 1 else ''}"
                                      + (f"; {failed} could not be updated (see each order)." if failed else "."))
        else:
            messages.info(request, "No open supplier orders have a tracking number yet.")
        return redirect(request.get_full_path())
    qs = (Receipt.objects.select_related("supplier")
          .prefetch_related("packages", "lines__product", "supplier_payments", "adjustments", "short_orders"))
    q = (request.GET.get("q") or "").strip()
    if q:
        from django.db import models as dj
        cond = (dj.Q(supplier__name__icontains=q) | dj.Q(reference__icontains=q)
                | dj.Q(supplier_invoice_number__icontains=q)
                | dj.Q(packages__tracking_number__icontains=q)
                | dj.Q(lines__product__sku__icontains=q) | dj.Q(lines__product__name__icontains=q)
                | dj.Q(lines__product__upc__icontains=q)
                | dj.Q(lines__product__barcodes__code__icontains=q))
        num = q.upper().replace("RCV-", "").replace("RCV", "").strip()
        if num.isdigit():
            cond |= dj.Q(pk=int(num))
        qs = qs.filter(cond).distinct()
    status = request.GET.get("status")
    if status == "open":
        qs = qs.filter(posted=False, cancelled_at__isnull=True)
    elif status == "cancelled":
        qs = qs.filter(cancelled_at__isnull=False)
    elif status == "posted":
        qs = qs.filter(posted=True)
    elif status == "unpaid":
        qs = [r for r in qs.filter(posted=True) if not r.is_paid]
    receipts = list(qs[:200]) if not isinstance(qs, list) else qs[:200]
    sort, direction = _receipt_sort(request, receipts)
    keep = {k: v for k, v in request.GET.items() if k not in ("sort", "dir")}
    return render(request, "inventory/receipt_list.html", {
        "receipts": receipts, "q": q, "sort": sort, "dir": direction,
        "sort_base": urlencode(keep), "columns": RECEIPT_SORT_COLUMNS,
    })


# (key, header label, numeric?) — the sortable columns on the Receiving list
RECEIPT_SORT_COLUMNS = [
    ("id", "#", False), ("supplier", "Supplier", False), ("date", "Ordered", False),
    ("expected", "Expected", False), ("reference", "Ref", False), ("merch", "Merch $", True),
    ("freight", "Freight+duty", True), ("status", "Status", False), ("bill", "Bill", False),
]


def _receipt_sort(request, receipts):
    """Sort the (already filtered, ≤200) list in place by ?sort=&dir=."""
    from datetime import date as _date
    sort = request.GET.get("sort") or "id"
    direction = "asc" if request.GET.get("dir") == "asc" else "desc"
    far = _date.max
    keys = {
        "id": lambda r: r.pk,
        "supplier": lambda r: (r.supplier.name if r.supplier else "").lower(),
        "date": lambda r: (r.date, r.pk),
        "expected": lambda r: (r.expected_date or far, r.pk),
        "reference": lambda r: (r.reference or "").lower(),
        "merch": lambda r: r.merchandise_total,
        "freight": lambda r: r.freight_cost + r.duties_cost,
        # open first, then received (most recent received last)
        "status": lambda r: (2 if r.is_cancelled else 1 if r.posted else 0, r.posted_at or timezone.now(), r.pk),
        # overdue, then unpaid, then not yet received, then paid
        "bill": lambda r: ((0 if r.is_overdue else 1 if (r.posted and not r.is_paid) else 2 if not r.posted else 3),
                           r.due_date or far, r.pk),
    }
    if sort not in keys:
        sort = "id"
    receipts.sort(key=keys[sort], reverse=(direction == "desc"))
    return sort, direction


@module_required("receiving")
def receipt_import(request):
    """
    Paste / upload a supplier order (Tradepost export, order-confirmation
    email, any distributor CSV) → review the matched lines → draft RCV.
    """
    from inventory.order_import import ParsedLine, match_products, parse_text
    suppliers = Supplier.objects.order_by("name")
    ctx = {"suppliers": suppliers, "text": "", "lines": None,
           "products": Product.objects.filter(active=True).only("pk", "sku", "name", "upc").order_by("sku"),
           "supplier_id": request.GET.get("supplier") or "", "new_supplier": "",
           "reference": "", "date": timezone.localdate().isoformat(), "expected_date": "",
           "freight_cost": "", "notes": ""}
    if request.method != "POST":
        return render(request, "inventory/receipt_import.html", ctx)

    for k in ("supplier_id", "new_supplier", "reference", "date", "expected_date", "freight_cost", "notes"):
        ctx[k] = (request.POST.get(k) or "").strip()
    action = request.POST.get("action")

    if action == "preview":
        text = (request.POST.get("paste") or request.POST.get("text") or "")
        if request.FILES.get("file"):
            text = request.FILES["file"].read().decode("utf-8-sig", errors="replace")
        ctx["text"] = text
        lines = match_products(parse_text(text), Product)
        if not lines:
            messages.error(request, "Couldn't find any order lines in that text. Paste the item rows "
                                    "(one per line) or upload the order's CSV export.")
        ctx["lines"] = lines
        return render(request, "inventory/receipt_import.html", ctx)

    if action == "create":
        # rebuild the reviewed lines from the form
        lines, errors = [], []
        n = int(request.POST.get("n") or 0)
        for i in range(n):
            if request.POST.get(f"skip_{i}"):
                continue
            ln = ParsedLine(code=request.POST.get(f"code_{i}", "").strip(),
                            name=request.POST.get(f"name_{i}", "").strip(),
                            qty=None, cost=None)
            try:
                ln.qty = int(request.POST.get(f"qty_{i}") or 0)
                ln.cost = Decimal(request.POST.get(f"cost_{i}") or "")
            except (ValueError, InvalidOperation):
                errors.append(f"Line {i + 1}: quantity and unit cost must be numbers.")
                continue
            if ln.qty <= 0 or ln.cost < 0:
                errors.append(f"Line {i + 1}: quantity must be at least 1 and cost can't be negative.")
                continue
            pid = request.POST.get(f"product_{i}") or ""
            if pid.isdigit():
                ln.product_id = int(pid)
            elif request.POST.get(f"create_{i}"):
                ln.product_id = None          # create below
            else:
                errors.append(f"Line {i + 1}: pick a product or tick “create it”.")
                continue
            lines.append(ln)
        supplier = None
        if ctx["new_supplier"]:
            supplier, _ = Supplier.objects.get_or_create(name=ctx["new_supplier"])
        elif ctx["supplier_id"].isdigit():
            supplier = Supplier.objects.filter(pk=int(ctx["supplier_id"])).first()
        if not lines and not errors:
            errors.append("Nothing to import — every line was skipped.")
        if errors:
            for e in errors:
                messages.error(request, e)
            ctx["lines"] = match_products(parse_text(request.POST.get("text") or ""), Product)
            ctx["text"] = request.POST.get("text") or ""
            return render(request, "inventory/receipt_import.html", ctx)

        from django.db import transaction
        with transaction.atomic():
            receipt = Receipt(supplier=supplier, reference=ctx["reference"][:100],
                              notes=ctx["notes"], created_by=request.user)
            for f in ("date", "expected_date"):
                if ctx[f]:
                    try:
                        setattr(receipt, f, timezone.datetime.fromisoformat(ctx[f]).date())
                    except ValueError:
                        pass
            if ctx["freight_cost"]:
                try:
                    receipt.freight_cost = Decimal(ctx["freight_cost"])
                except InvalidOperation:
                    pass
            receipt.save()
            created_products = 0
            for ln in lines:
                if ln.product_id is None:
                    sku = ln.code or _next_import_sku()
                    product = Product.objects.filter(sku=sku).first()
                    if product is None:
                        product = Product.objects.create(
                            sku=sku, name=(ln.name or sku)[:250],
                            upc=ln.code if ln.code.isdigit() else "",
                            default_price=(ln.cost * Decimal("1.25")).quantize(Decimal("0.01")))
                        created_products += 1
                    ln.product_id = product.pk
                ReceiptLine.objects.create(receipt=receipt, product_id=ln.product_id,
                                           qty=ln.qty, unit_cost=ln.cost)
        log_activity(request.user, "create", receipt)
        msg = f"Imported {len(lines)} line{'s' if len(lines) != 1 else ''} into RCV-{receipt.pk}."
        if created_products:
            msg += f" {created_products} new product{'s' if created_products != 1 else ''} created — " \
                   "set their prices and categories when you get a chance."
        messages.success(request, msg)
        return redirect("receipt_detail", receipt.pk)
    return render(request, "inventory/receipt_import.html", ctx)


@module_required("receiving")
def receipt_tradepost(request):
    """Tradepost purchases: synced from the API, matched to logged supplier
    orders, with Shippo tracking per package. Pick fills → one RCV."""
    from core.models import CompanySettings
    from inventory import tradepost as tp
    from inventory.models import TradepostFill
    from shipping.providers import get_provider
    company = CompanySettings.get()
    client = tp.TradepostClient(company.tradepost_api_key)
    view = request.GET.get("view") or request.POST.get("view") or "open"
    try:
        days = max(1, min(int(request.GET.get("days") or request.POST.get("days") or 120), 730))
    except ValueError:
        days = 120
    ctx = {"configured": client.is_configured(), "fills": [], "error": "", "days": days, "view": view,
           "shippo": get_provider("shippo").is_configured(), "last_sync": None}
    if not client.is_configured():
        return render(request, "inventory/receipt_tradepost.html", ctx)
    back = f"?view={view}&days={days}"

    def do_sync(refresh=True):
        try:
            new, upd = tp.sync_fills(client, since=timezone.now() - timezone.timedelta(days=days))
        except tp.TradepostError as e:
            ctx["error"] = str(e)
            return False
        linked = tp.link_logged_fills(Receipt, ReceiptLine)
        n = 0
        if refresh and ctx["shippo"]:
            provider = get_provider("shippo")
            for fill in TradepostFill.objects.filter(closed=False).exclude(packages=[]):
                if _fill_needs_refresh(fill):
                    n += tp.refresh_fill_tracking(fill, provider)
        ctx["sync_note"] = (f"Synced with Tradepost: {new} new fill{'s' if new != 1 else ''}, {upd} updated"
                            + (f", {linked} matched to orders you already logged" if linked else "")
                            + (f", tracking refreshed on {n} package{'s' if n != 1 else ''}" if n else "") + ".")
        return True

    if request.method == "POST":
        action = request.POST.get("action")
        ids = request.POST.getlist("fill")
        chosen = TradepostFill.objects.filter(execution_id__in=ids)
        if action == "sync":
            if do_sync():
                messages.success(request, ctx["sync_note"])
            else:
                messages.error(request, ctx["error"])
            return redirect(request.path + back)
        if action == "close":
            n = chosen.update(closed=True)
            messages.success(request, f"Closed {n} order{'s' if n != 1 else ''}. Find them under the Closed tab any time.")
            return redirect(request.path + back)
        if action == "reopen":
            n = chosen.update(closed=False)
            messages.success(request, f"Reopened {n} order{'s' if n != 1 else ''}.")
            return redirect(request.path + back)
        if action == "unlink":
            n = chosen.filter(receipt__isnull=False).update(receipt=None)
            messages.success(request, f"Unlinked {n} fill{'s' if n != 1 else ''} from their supplier orders.")
            return redirect(request.path + back)
        if action == "link":
            fill = TradepostFill.objects.filter(execution_id=request.POST.get("fill_id")).first()
            num = (request.POST.get("rcv") or "").upper().replace("RCV-", "").replace("RCV", "").strip()
            receipt = Receipt.objects.filter(pk=int(num)).first() if num.isdigit() else None
            if fill and receipt:
                fill.receipt, fill.closed = receipt, False
                fill.save(update_fields=["receipt", "closed"])
                tp.mirror_packages(fill)
                messages.success(request, f"{fill.order_number} linked to RCV-{receipt.pk}.")
            else:
                messages.error(request, "Enter the number of an existing supplier order, e.g. RCV-12.")
            return redirect(request.path + back)
        if action == "match":
            fill = TradepostFill.objects.filter(execution_id=request.POST.get("fill_id")).first()
            pid = request.POST.get("product") or ""
            product = Product.objects.filter(pk=int(pid)).first() if pid.isdigit() else None
            if fill and product:
                fill.matched_product = product
                fill.save(update_fields=["matched_product"])
                # remember it on the product so every later fill of this item matches itself
                tp.product_for_fill(fill, Product)
                # apply to the other unlogged fills of the same Tradepost product
                n = 0
                if fill.config_id:
                    n = (TradepostFill.objects.filter(config_id=fill.config_id, matched_product__isnull=True)
                         .exclude(pk=fill.pk).update(matched_product=product))
                messages.success(request, f"{fill.product_name} → {product.sku}."
                                          + (f" Applied to {n} other fill{'s' if n != 1 else ''} of the same item." if n else ""))
            else:
                messages.error(request, "Pick a product from the list first.")
            return redirect(request.path + back)
        if action == "unmatch":
            fills = list(chosen.filter(receipt__isnull=True))
            cfg_ids = {f.config_id for f in fills if f.config_id}
            forgot = Product.objects.filter(tradepost_config_id__in=cfg_ids).update(tradepost_config_id="") if cfg_ids else 0
            n = TradepostFill.objects.filter(pk__in=[f.pk for f in fills]).update(matched_product=None)
            messages.success(request, f"Cleared the product match on {n} fill{'s' if n != 1 else ''}"
                                      + (f" and made {forgot} product{'s' if forgot != 1 else ''} forget that Tradepost item, "
                                         "so it won't auto-match to it again." if forgot else "."))
            return redirect(request.path + back)
        if action == "refresh_tracking":
            if not ctx["shippo"]:
                messages.warning(request, "Add a Shippo token in Settings to track packages automatically.")
                return redirect(request.path + back)
            provider = get_provider("shippo")
            qs = chosen if ids else TradepostFill.objects.filter(closed=False).exclude(packages=[])
            n = sum(tp.refresh_fill_tracking(f, provider, force=bool(ids)) for f in qs)
            messages.success(request, f"Tracking refreshed on {n} package{'s' if n != 1 else ''}.")
            return redirect(request.path + back)
        if action == "create":
            if request.POST.get("all_new"):
                picked = list(TradepostFill.objects.filter(receipt__isnull=True, closed=False)
                              .exclude(status__in=["FAILED", "REVERSED"]))
            else:
                picked = list(chosen.filter(receipt__isnull=True))
            if not picked:
                messages.error(request, "Pick at least one Tradepost fill that isn't on a supplier order yet.")
                return redirect(request.path + back)
            unmatched = [f for f in picked if f.product is None]
            if unmatched:
                names = ", ".join(f"{f.order_number} ({f.product_name})" for f in unmatched[:5])
                messages.error(request, f"Match these to a product first — pick one on the row or create it: {names}"
                                        + (" …" if len(unmatched) > 5 else ""))
                return redirect(request.path + back)
            receipt, new_products = tp.build_receipt(picked, request.user, Receipt, ReceiptLine,
                                                     Product, Supplier,
                                                     reference=(request.POST.get("reference") or "").strip())
            log_activity(request.user, "create", receipt)
            msg = f"Created RCV-{receipt.pk} from {len(picked)} Tradepost fill{'s' if len(picked) != 1 else ''}."
            if new_products:
                msg += (f" {new_products} new product{'s' if new_products != 1 else ''} added — "
                        "check their names, categories and prices.")
            messages.success(request, msg)
            return redirect("receipt_detail", receipt.pk)

    # GET: sync automatically when the cache is empty, stale, or ?sync=1
    latest = TradepostFill.objects.order_by("-fetched_at").values_list("fetched_at", flat=True).first()
    ctx["last_sync"] = latest
    if request.GET.get("sync") == "1" or latest is None or (timezone.now() - latest).total_seconds() > 1800:
        do_sync()
        ctx["last_sync"] = timezone.now()

    qs = TradepostFill.objects.select_related("receipt").exclude(status__in=["FAILED", "REVERSED"])
    if view == "new":
        qs = qs.filter(receipt__isnull=True, closed=False)
    elif view == "logged":
        qs = qs.filter(receipt__isnull=False, closed=False)
    elif view == "closed":
        qs = qs.filter(closed=True)
    elif view == "all":
        pass
    else:                                  # "open" (default): anything not closed
        qs = qs.filter(closed=False)
    fills = list(qs[:500])
    ctx["products"] = Product.objects.filter(active=True).only("pk", "sku", "name", "upc").order_by("sku")
    from inventory.tracking import carrier_url
    for f in fills:
        for p in f.packages or []:
            p["url"] = carrier_url(p.get("carrier"), p.get("tracking"))
    ctx["fills"] = fills
    allq = TradepostFill.objects.exclude(status__in=["FAILED", "REVERSED"])
    # What's on its way from Tradepost, per product: every OPEN fill (logged or
    # not, as long as its order hasn't been received), with the weighted
    # average unit cost across those fills and what your average becomes once
    # they land.
    incoming = {}
    for f in allq.filter(closed=False).select_related("receipt", "matched_product"):
        if f.receipt_id and f.receipt and f.receipt.posted:
            continue
        prod = f.product
        key = ("p", prod.pk) if prod else ("n", f.config_id or f.product_name)
        row = incoming.setdefault(key, {"product": prod, "name": prod.name if prod else f.product_name,
                                        "sku": prod.sku if prod else "", "qty": 0, "cost": Decimal("0"),
                                        "orders": set(), "disputed": False})
        row["qty"] += f.quantity
        row["cost"] += f.line_total
        row["orders"].add(f.order_number)
        row["disputed"] = row["disputed"] or f.disputed
    rows = []
    for row in incoming.values():
        if not row["qty"]:
            continue
        row["avg"] = (row["cost"] / row["qty"]).quantize(Decimal("0.01"))
        row["n_orders"] = len(row["orders"])
        p = row["product"]
        if p is not None:
            on_hand = max(p.qty_on_hand, 0)
            row["on_hand"], row["avg_now"] = on_hand, p.avg_cost
            row["avg_after"] = ((Decimal(on_hand) * p.avg_cost + row["cost"]) / Decimal(on_hand + row["qty"])).quantize(Decimal("0.01"))
        rows.append(row)
    rows.sort(key=lambda r: -r["cost"])
    ctx["incoming_rows"] = rows
    ctx["incoming_qty"] = sum(r["qty"] for r in rows)
    ctx["incoming_cost"] = sum((r["cost"] for r in rows), Decimal("0"))
    ctx["n_open"] = allq.filter(closed=False).count()
    ctx["n_new"] = allq.filter(receipt__isnull=True, closed=False).count()
    ctx["n_logged"] = allq.filter(receipt__isnull=False, closed=False).count()
    ctx["n_closed"] = allq.filter(closed=True).count()
    ctx["total_new"] = sum((f.line_total for f in allq.filter(receipt__isnull=True, closed=False)), Decimal("0"))
    return render(request, "inventory/receipt_tradepost.html", ctx)


def _fill_needs_refresh(fill, max_age_minutes=55):
    """Refresh when any undelivered package hasn't been checked in the last hour."""
    from datetime import datetime
    for p in fill.packages or []:
        if p.get("status") == "DELIVERED":
            continue
        chk = p.get("checked_at")
        if not chk:
            return True
        try:
            if (timezone.now() - datetime.fromisoformat(chk)).total_seconds() > max_age_minutes * 60:
                return True
        except ValueError:
            return True
    return False


def _next_import_sku():
    base = "IMP-"
    n = Product.all_objects.filter(sku__startswith=base).count() + 1
    while Product.all_objects.filter(sku=f"{base}{n:04d}").exists():
        n += 1
    return f"{base}{n:04d}"


@module_required("receiving")
def receipt_create(request):
    form = ReceiptForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        receipt = form.save(commit=False)
        receipt.created_by = request.user
        receipt.save()
        log_activity(request.user, "create", receipt)
        return redirect("receipt_detail", receipt.pk)
    return render(request, "inventory/receipt_form.html", {"form": form})


@module_required("receiving")
def receipt_detail(request, pk):
    receipt = get_object_or_404(Receipt, pk=pk)
    line_form = ReceiptLineForm()
    header_form = ReceiptForm(instance=receipt)
    bill_form = ReceiptBillForm(instance=receipt)
    package_form = ReceiptPackageForm()
    if request.method == "POST" and request.POST.get("action") == "add_packages":
        from inventory.models import ReceiptPackage
        from inventory.tracking import guess_carrier, refresh_receipt
        package_form = ReceiptPackageForm(request.POST)
        if package_form.is_valid():
            carrier = package_form.cleaned_data["carrier"]
            added = []
            for num in package_form.cleaned_data["tracking_numbers"]:
                pkg, created = ReceiptPackage.objects.get_or_create(
                    receipt=receipt, tracking_number=num,
                    defaults={"carrier": carrier or guess_carrier(num)})
                if created:
                    added.append(pkg)
            if added:
                log_activity(request.user, "tracking_added", receipt,
                             note=", ".join(p.tracking_number for p in added))
                ok, msg = refresh_receipt(receipt)
                messages.success(request, f"Added {len(added)} tracking number{'s' if len(added) != 1 else ''}. {msg}")
            else:
                messages.info(request, "Those tracking numbers are already on this order.")
            return redirect("receipt_detail", pk)
        messages.error(request, "; ".join(f"{v[0]}" for v in package_form.errors.values()))
    if request.method == "POST" and request.POST.get("action") == "del_package":
        from inventory.tracking import sync_expected_date
        pkg = get_object_or_404(receipt.packages, pk=request.POST.get("package_id"))
        log_activity(request.user, "tracking_removed", receipt, note=pkg.tracking_number)
        pkg.delete()
        sync_expected_date(receipt)
        messages.success(request, "Tracking number removed.")
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "refresh_tracking":
        from inventory.tracking import refresh_receipt
        ok, msg = refresh_receipt(receipt)
        (messages.success if ok else messages.warning)(request, msg)
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "mark_paid":
        # One tap: paid today from the default bank account (or personally
        # if none is set). Details can be edited afterwards; matching a bank
        # transaction later replaces these values.
        from banking.models import BankAccount
        if receipt.is_paid:
            messages.info(request, "This bill is already marked paid.")
        else:
            receipt.paid_date = timezone.localdate()
            receipt.paid_from = BankAccount.objects.filter(active=True, is_default=True).first()
            receipt.save(update_fields=["paid_date", "paid_from"])
            log_activity(request.user, "supplier_bill_paid", receipt,
                         note=f"Marked paid {receipt.paid_date}"
                              + (f" from {receipt.paid_from}" if receipt.paid_from else " (paid personally)"))
            messages.success(request, f"RCV-{receipt.pk} marked paid today"
                                      + (f" from {receipt.paid_from}." if receipt.paid_from
                                         else ". No default bank account is set, so it counts as paid personally."))
        nxt = request.POST.get("next")
        return redirect(nxt if nxt and nxt.startswith("/") else "receipt_detail", *([] if nxt and nxt.startswith("/") else [pk]))
    if request.method == "POST" and request.POST.get("action") == "adjust":
        from inventory.models import ReceiptAdjustment
        line = get_object_or_404(ReceiptLine, pk=request.POST.get("line_id"), receipt=receipt)
        try:
            d = request.POST.get("date")
            adj = ReceiptAdjustment.create_and_apply(
                receipt=receipt, line=line, kind=request.POST.get("kind") or "damaged",
                qty=request.POST.get("qty") or 0, credit_amount=request.POST.get("credit") or 0,
                date=timezone.datetime.fromisoformat(d).date() if d else None,
                note=request.POST.get("note") or "", user=request.user)
        except (ValidationError, ValueError, InvalidOperation) as e:
            messages.error(request, "; ".join(getattr(e, "messages", [str(e)])))
            return redirect("receipt_detail", pk)
        if adj.kind == "return":
            messages.success(request, f"Returned {adj.qty} × {line.product.sku}: stock and average cost rolled back"
                                      f"{', $' + format(adj.credit_amount, ',.2f') + ' credit from the supplier' if adj.credit_amount else ''}.")
        else:
            messages.success(request, f"Wrote off {adj.qty} × {line.product.sku} as damaged: "
                                      f"${adj.loss:,.2f} loss booked to Inventory adjustments & shrinkage"
                                      f"{' after a $' + format(adj.credit_amount, ',.2f') + ' supplier credit' if adj.credit_amount else ''}.")
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "undo_adjust":
        from inventory.models import ReceiptAdjustment
        adj = get_object_or_404(ReceiptAdjustment, pk=request.POST.get("adjustment_id"), receipt=receipt)
        try:
            adj.undo(user=request.user)
            messages.success(request, "Undone — the units are back in stock.")
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "erase_adjust":
        from inventory.models import ReceiptAdjustment
        adj = get_object_or_404(ReceiptAdjustment, pk=request.POST.get("adjustment_id"), receipt=receipt)
        try:
            adj.erase(user=request.user)
            messages.success(request, "Erased — the entry and its undo are gone from the movement ledger.")
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "refund_received":
        receipt.credit_refunded_date = timezone.localdate()
        receipt.save(update_fields=["credit_refunded_date"])
        log_activity(request.user, "supplier_refund", receipt, note=f"Refund received {receipt.credit_refunded_date}")
        messages.success(request, "Refund recorded — the supplier no longer owes you on this order.")
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "partial":
        received = {}
        for key, val in request.POST.items():
            if key.startswith("got_") and key[4:].isdigit():
                received[int(key[4:])] = val or 0
        try:
            short = receipt.receive_partially(received, user=request.user, note=request.POST.get("note") or "")
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
            return redirect("receipt_detail", pk)
        if short is None:
            messages.success(request, "Everything arrived — received in full. Stock and average costs updated.")
        else:
            messages.success(request, f"Received what arrived; stock and average costs updated. "
                                      f"{short.total_qty} missing unit{'s' if short.total_qty != 1 else ''} moved to "
                                      f"RCV-{short.pk}, which stays open for the dispute.")
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "cancel_short":
        try:
            receipt.cancel_short(user=request.user, note=request.POST.get("note") or "")
            messages.success(request, f"RCV-{pk} cancelled — the missing units are credited"
                                      + (" and the supplier owes you the refund." if receipt.refund_due else "."))
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "swap_line":
        from inventory.models import swap_receipt_line_product
        line = get_object_or_404(ReceiptLine, pk=request.POST.get("line_id"), receipt=receipt, is_deleted=False)
        new_product = Product.objects.filter(pk=request.POST.get("product") or 0).first()
        if new_product is None:
            messages.error(request, "Pick the right product first.")
            return redirect("receipt_detail", pk)
        try:
            old_sku = line.product.sku
            swap_receipt_line_product(line, new_product, user=request.user)
            messages.success(request, f"Line moved from {old_sku} to {new_product.sku}"
                                      + (f": {line.qty} unit{'s' if line.qty != 1 else ''} and their cost moved between the two products." if receipt.posted else "."))
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "fix_line_qty":
        from inventory.models import fix_receipt_line_qty
        line = get_object_or_404(ReceiptLine, pk=request.POST.get("line_id"), receipt=receipt, is_deleted=False)
        try:
            old_qty = line.qty
            fix_receipt_line_qty(line, request.POST.get("qty") or 0, user=request.user)
            messages.success(request, f"{line.product.sku}: quantity {old_qty} → {line.qty}, unit cost now "
                                      f"${line.unit_cost}, line total unchanged."
                                      + (f" Average cost is now ${line.product.avg_cost}." if receipt.posted else ""))
        except (ValidationError, ValueError) as e:
            messages.error(request, "; ".join(getattr(e, "messages", [str(e)])))
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "unpost":
        try:
            receipt.unpost(user=request.user)
            messages.success(request, f"RCV-{pk} is open again — stock and average costs rolled back. "
                                      "Fix what you need, then Mark received when ready.")
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "unpay":
        try:
            receipt.unpay(user=request.user)
            messages.success(request, "Paid mark cleared — the bill shows as unpaid again.")
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
        return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "delete":
        try:
            receipt.soft_delete(user=request.user)
            messages.success(request, f"Supplier order RCV-{pk} deleted.")
            return redirect("receipt_list")
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
            return redirect("receipt_detail", pk)
    if request.method == "POST" and request.POST.get("action") == "save_bill":
        # Bill / payment details stay editable after receiving
        bill_form = ReceiptBillForm(request.POST, instance=receipt)
        if bill_form.is_valid():
            bill_form.save()
            log_activity(request.user, "supplier_bill_updated", receipt,
                         changes={f: str(bill_form.cleaned_data.get(f))
                                  for f in bill_form.changed_data})
            messages.success(request, "Bill details saved.")
            return redirect("receipt_detail", pk)
        messages.error(request, "Bill details not saved — check the fields.")
    elif request.method == "POST" and not receipt.posted:
        action = request.POST.get("action")
        if action == "add_line":
            line_form = ReceiptLineForm(request.POST)
            if line_form.is_valid():
                line = line_form.save(commit=False)
                line.receipt = receipt
                line.save()
                return redirect("receipt_detail", pk)
        elif action == "del_line":
            line = get_object_or_404(ReceiptLine, pk=request.POST.get("line_id"),
                                     receipt=receipt)
            line.delete(user=request.user)
            return redirect("receipt_detail", pk)
        elif action == "save_header":
            header_form = ReceiptForm(request.POST, instance=receipt)
            if header_form.is_valid():
                header_form.save()
                messages.success(request, "Saved.")
                return redirect("receipt_detail", pk)
        elif action == "post":
            try:
                receipt.post(user=request.user)
                messages.success(request, "Received! Stock and average costs updated.")
                rel = getattr(receipt, "released_preorders", [])
                if rel:
                    messages.info(request, "Preorders released to picking: " + ", ".join(p.number for p in rel))
            except ValidationError as e:
                messages.error(request, "; ".join(e.messages))
            return redirect("receipt_detail", pk)
    linked_payments = (receipt.supplier_payments.filter(is_deleted=False)
                       .exclude(status="ignored").select_related("account").order_by("-date"))
    from orders.models import PurchaseOrder
    waiting_preorders = list(PurchaseOrder.objects.filter(
        is_deleted=False, is_preorder=True, status=PurchaseOrder.CONFIRMED,
        preorder_released_at__isnull=True, preorder_receipt=receipt).select_related("customer"))
    released_preorders = list(receipt.preorders.filter(is_deleted=False, preorder_released_at__isnull=False)
                              .select_related("customer")) if receipt.posted else []
    return render(request, "inventory/receipt_detail.html", {
        "waiting_preorders": waiting_preorders, "released_preorders": released_preorders,
        "receipt": receipt, "line_form": line_form, "header_form": header_form,
        "bill_form": bill_form, "linked_payments": linked_payments,
        "package_form": package_form, "packages": receipt.packages.all(),
        "lines": receipt.lines.filter(is_deleted=False).select_related("product"),
        "adjustments": receipt.adjustments.select_related("line__product", "created_by"),
        "products": Product.objects.filter(active=True),
    })


# ---------------------------------------------------------------------------
# Cycle counts
# ---------------------------------------------------------------------------
@module_required("receiving")
def cyclecount_list(request):
    return render(request, "inventory/cyclecount_list.html",
                  {"counts": CycleCount.objects.all()[:100]})


@module_required("receiving")
def cyclecount_create(request):
    form = CycleCountForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        cc = form.save(commit=False)
        cc.created_by = request.user
        cc.save()
        qs = Product.objects.filter(active=True)
        scope = form.cleaned_data["scope"]
        if scope == "category" and form.cleaned_data["category"]:
            qs = qs.filter(category=form.cleaned_data["category"])
        elif scope == "bin" and form.cleaned_data["bin_prefix"]:
            qs = qs.filter(bin_location__istartswith=form.cleaned_data["bin_prefix"])
        CycleCountLine.objects.bulk_create([
            CycleCountLine(cycle_count=cc, product=p, snapshot_qty=p.qty_on_hand)
            for p in qs])
        log_activity(request.user, "create", cc)
        return redirect("cyclecount_detail", cc.pk)
    return render(request, "inventory/cyclecount_form.html", {"form": form})


@module_required("receiving")
def cyclecount_detail(request, pk):
    cc = get_object_or_404(CycleCount, pk=pk)
    if request.method == "POST" and cc.status == "open":
        action = request.POST.get("action")
        if action == "save":
            for line in cc.lines.all():
                raw = request.POST.get(f"count_{line.pk}", "").strip()
                line.counted_qty = int(raw) if raw != "" else None
                line.save(update_fields=["counted_qty"])
            messages.success(request, "Counts saved.")
            return redirect("cyclecount_detail", pk)
        elif action == "apply":
            for line in cc.lines.all():
                raw = request.POST.get(f"count_{line.pk}", "").strip()
                line.counted_qty = int(raw) if raw != "" else None
                line.save(update_fields=["counted_qty"])
            try:
                cc.apply(user=request.user)
                messages.success(request, "Cycle count applied — adjustments written to the ledger.")
            except ValidationError as e:
                messages.error(request, "; ".join(e.messages))
            return redirect("cyclecount_detail", pk)
        elif action == "cancel":
            cc.status = "cancelled"
            cc.save(update_fields=["status"])
            return redirect("cyclecount_list")
    return render(request, "inventory/cyclecount_detail.html", {
        "cc": cc, "lines": cc.lines.select_related("product").order_by("product__bin_location", "product__sku")})


# ---------------------------------------------------------------------------
# Price lists
# ---------------------------------------------------------------------------
@module_required("inventory")
def pricelist_list(request):
    return render(request, "inventory/pricelist_list.html",
                  {"lists": PriceList.objects.all()})


@module_required("inventory")
def pricelist_create(request):
    form = PriceListForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        pl = form.save()
        log_activity(request.user, "create", pl)
        return redirect("pricelist_detail", pl.pk)
    return render(request, "inventory/pricelist_form.html", {"form": form})


@module_required("inventory")
def pricelist_detail(request, pk):
    pl = get_object_or_404(PriceList, pk=pk)
    item_form = PriceListItemForm()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            item_form = PriceListItemForm(request.POST)
            if item_form.is_valid():
                PriceListItem.objects.update_or_create(
                    price_list=pl, product=item_form.cleaned_data["product"],
                    is_deleted=False,
                    defaults={"price": item_form.cleaned_data["price"]})
                return redirect("pricelist_detail", pk)
        elif action == "del":
            item = get_object_or_404(PriceListItem, pk=request.POST.get("item_id"), price_list=pl)
            item.delete(user=request.user)
            return redirect("pricelist_detail", pk)
        elif action == "rename":
            form = PriceListForm(request.POST, instance=pl)
            if form.is_valid():
                form.save()
                return redirect("pricelist_detail", pk)
    return render(request, "inventory/pricelist_detail.html", {
        "pl": pl, "items": pl.items.filter(is_deleted=False).select_related("product"),
        "item_form": item_form, "form": PriceListForm(instance=pl),
        "products": Product.objects.filter(active=True),
    })
