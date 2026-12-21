from django.urls import path

from inventory import views

urlpatterns = [
    path("", views.product_list, name="product_list"),
    path("import/", views.product_import, name="product_import"),
    path("new/", views.product_create, name="product_create"),
    path("labels/", views.product_labels, name="product_labels"),
    path("deleted/", views.product_deleted, name="product_deleted"),
    path("stock-list.pdf", views.stock_list_pdf, name="stock_list_pdf"),
    path("stock-list/preview/", views.stock_list_preview, name="stock_list_preview"),
    path("<int:pk>/", views.product_detail, name="product_detail"),
    path("<int:pk>/edit/", views.product_edit, name="product_edit"),
    path("<int:pk>/repack-label/", views.repack_label, name="repack_label"),
    path("pack-up/", views.packup_label, name="packup_label"),
    path("<int:pk>/delete/", views.product_delete, name="product_delete"),
    path("<int:pk>/mute-low-stock/", views.toggle_low_stock_mute, name="toggle_low_stock_mute"),

    path("receiving/", views.receipt_list, name="receipt_list"),
    path("suppliers/", views.supplier_list, name="supplier_list"),
    path("suppliers/new/", views.supplier_edit, name="supplier_create"),
    path("suppliers/<int:pk>/", views.supplier_edit, name="supplier_edit"),
    path("receiving/new/", views.receipt_create, name="receipt_create"),
    path("receiving/import/", views.receipt_import, name="receipt_import"),
    path("receiving/tradepost/", views.receipt_tradepost, name="receipt_tradepost"),
    path("receiving/<int:pk>/", views.receipt_detail, name="receipt_detail"),

    path("cycle-counts/", views.cyclecount_list, name="cyclecount_list"),
    path("cycle-counts/new/", views.cyclecount_create, name="cyclecount_create"),
    path("cycle-counts/<int:pk>/", views.cyclecount_detail, name="cyclecount_detail"),

    path("price-lists/", views.pricelist_list, name="pricelist_list"),
    path("price-lists/new/", views.pricelist_create, name="pricelist_create"),
    path("price-lists/<int:pk>/", views.pricelist_detail, name="pricelist_detail"),
]
