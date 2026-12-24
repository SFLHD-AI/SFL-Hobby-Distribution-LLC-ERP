from django import forms

from customers.models import Contact, Customer, ResaleCertificate, ShippingAddress


class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ["business_name", "source", "platform_handle", "email", "phone",
                  "billing_line1", "billing_line2", "billing_city",
                  "billing_state", "billing_zip",
                  "payment_terms", "credit_limit", "price_list", "discount_pct",
                  "no_cert_policy", "notes", "active"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 3})}


class ContactForm(forms.ModelForm):
    class Meta:
        model = Contact
        fields = ["name", "email", "phone", "role", "is_primary"]


class ShippingAddressForm(forms.ModelForm):
    class Meta:
        model = ShippingAddress
        fields = ["label", "attention", "line1", "line2", "city", "state",
                  "zip_code", "phone", "is_default"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["label"].required = False  # defaults to "Main"

    def clean_label(self):
        return self.cleaned_data.get("label", "").strip() or "Main"


class CertificateForm(forms.ModelForm):
    class Meta:
        model = ResaleCertificate
        fields = ["file", "certificate_number", "issuing_state",
                  "issue_date", "expiration_date", "verification_number", "verified_on"]
        widgets = {
            "issue_date": forms.DateInput(attrs={"type": "date"}),
            "expiration_date": forms.DateInput(attrs={"type": "date"}),
            "verified_on": forms.DateInput(attrs={"type": "date"}),
        }


class QuickCustomerForm(forms.Form):
    """One screen to add a marketplace buyer (DealernetX etc.) in the middle of
    writing an order: name, where they came from, a ship-to address and, if you
    have it, their resale number. Returns to the order form with them selected."""
    business_name = forms.CharField(max_length=200, label="Business / buyer name")
    source = forms.ChoiceField(choices=Customer.SOURCES, initial="dealernetx")
    platform_handle = forms.CharField(max_length=100, required=False, label="Username on the platform")
    email = forms.EmailField(required=False)
    phone = forms.CharField(max_length=50, required=False)
    line1 = forms.CharField(max_length=200, label="Ship-to address")
    line2 = forms.CharField(max_length=200, required=False)
    city = forms.CharField(max_length=100)
    state = forms.CharField(max_length=50)
    zip_code = forms.CharField(max_length=20, label="ZIP")
    resale_number = forms.CharField(
        max_length=100, required=False, label="Resale / sales tax number",
        help_text="Their state sales-tax registration number. Florida buyers: verify it on the "
                  "Department of Revenue site and paste the authorization number below.")
    resale_state = forms.CharField(max_length=50, required=False, label="Issuing state")
    verification_number = forms.CharField(max_length=60, required=False,
                                          label="Verification authorization #")
    payment_terms = forms.ChoiceField(choices=Customer._meta.get_field("payment_terms").choices,
                                      initial="due_on_receipt")
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}))
