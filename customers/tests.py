"""Address saving (the silent-failure bug) and PO ship-to scoping."""
from django.contrib.auth.models import User
from django.test import TestCase

from core.models import Role, UserProfile
from customers.forms import ShippingAddressForm
from customers.models import Customer, ShippingAddress
from orders.forms import POForm


class AddressSaveTests(TestCase):
    def setUp(self):
        role = Role.objects.create(name="OfficeT",
                                   modules=["dashboard", "customers", "orders"])
        self.user = User.objects.create_user("off", password="x")
        UserProfile.objects.create(user=self.user, role=role)
        self.client.force_login(self.user)
        self.customer = Customer.objects.create(business_name="Addr Test Co")

    def test_blank_label_no_longer_blocks_save(self):
        form = ShippingAddressForm({"label": "", "line1": "1 Main St",
                                    "city": "Tampa", "state": "FL",
                                    "zip_code": "33610"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["label"], "Main")

    def test_add_address_via_customer_page(self):
        r = self.client.post(f"/customers/{self.customer.pk}/", {
            "action": "add_address", "label": "", "attention": "",
            "line1": "42 Store Rd", "line2": "", "city": "Tampa",
            "state": "FL", "zip_code": "33610", "phone": ""}, follow=True)
        addr = self.customer.shipping_addresses.filter(is_deleted=False).first()
        self.assertIsNotNone(addr, "address was not saved")
        self.assertEqual(addr.line1, "42 Store Rd")
        self.assertTrue(addr.is_default)  # first address becomes default

    def test_invalid_address_shows_error_message(self):
        r = self.client.post(f"/customers/{self.customer.pk}/", {
            "action": "add_address", "label": "X", "line1": "",  # missing line1
            "city": "Tampa", "state": "FL", "zip_code": "33610"}, follow=True)
        self.assertContains(r, "Address not saved")
        self.assertFalse(self.customer.shipping_addresses.filter(is_deleted=False).exists())


class POShipToScopingTests(TestCase):
    def setUp(self):
        self.c1 = Customer.objects.create(business_name="Customer One")
        self.c2 = Customer.objects.create(business_name="Customer Two")
        self.a1 = ShippingAddress.objects.create(
            customer=self.c1, label="Store", line1="1 One St", city="Tampa",
            state="FL", zip_code="33610", is_default=True)
        self.a2 = ShippingAddress.objects.create(
            customer=self.c2, label="Store", line1="2 Two St", city="Miami",
            state="FL", zip_code="33101", is_default=True)

    def test_other_customers_address_rejected(self):
        form = POForm({"customer": self.c1.pk, "ship_to": self.a2.pk,
                       "priority": 3, "order_discount_pct": 0,
                       "shipping_charge": 0, "tax_rate": 0})
        self.assertFalse(form.is_valid())
        self.assertIn("ship_to", form.errors)

    def test_own_address_accepted(self):
        form = POForm({"customer": self.c1.pk, "ship_to": self.a1.pk,
                       "priority": 3, "order_discount_pct": 0,
                       "shipping_charge": 0, "tax_rate": 0})
        self.assertTrue(form.is_valid(), form.errors)


class QuickCustomerTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_superuser("qc", password="x"))

    def _data(self, **kw):
        d = {"business_name": "Ross Cards", "source": "dealernetx", "platform_handle": "rosscards",
             "email": "", "phone": "", "line1": "9 Elm", "line2": "", "city": "Austin", "state": "TX",
             "zip_code": "73301", "resale_number": "", "resale_state": "", "verification_number": "",
             "payment_terms": "due_on_receipt", "notes": "", "next": "po"}
        d.update(kw); return d

    def test_link_on_new_order_form(self):
        html = self.client.get("/orders/new/").content.decode()
        i = html.find("Customer *")
        self.assertIn("/customers/quick/?next=po", html[i:i + 1500] if i >= 0 else html)

    def test_creates_customer_address_and_returns_to_order(self):
        r = self.client.post("/customers/quick/?next=po", self._data())
        c = Customer.objects.get(business_name="Ross Cards")
        self.assertRedirects(r, f"/orders/new/?customer={c.pk}")
        self.assertEqual((c.source, c.platform_handle), ("dealernetx", "rosscards"))
        a = c.shipping_addresses.get() if hasattr(c, "shipping_addresses") else c.addresses.get()
        self.assertEqual((a.city, a.state, a.is_default), ("Austin", "TX", True))
        self.assertFalse(c.has_valid_certificate)
        # the new order form carries the customer and knows its state
        html = self.client.get(f"/orders/new/?customer={c.pk}").content.decode()
        self.assertIn('"state": "TX"', html)

    def test_resale_number_becomes_a_certificate_through_year_end(self):
        from django.utils import timezone
        r = self.client.post("/customers/quick/", self._data(
            state="FL", city="Tampa", zip_code="33610", resale_number="12-3456789012-3",
            verification_number="AUTH-778", next=""))
        c = Customer.objects.get(business_name="Ross Cards")
        self.assertRedirects(r, f"/customers/{c.pk}/")
        cert = c.certificates.get()
        self.assertEqual((cert.issuing_state, cert.verification_number), ("FL", "AUTH-778"))
        self.assertEqual(cert.expiration_date.month, 12)
        self.assertEqual(cert.expiration_date.year, timezone.localdate().year)
        self.assertEqual(cert.verified_on, timezone.localdate())
        self.assertTrue(c.has_valid_certificate)
