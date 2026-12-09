"""PR #15 review: provisional rate hidden from customers everywhere, the
dispatch → invoice path follows the invoice rules, one CSV helper."""
import csv
import io
from datetime import date, datetime, timezone as dt_tz
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from myapp.Models.Auth_models import UserRole
from myapp.Models.Core_models import Currency, PaymentMethod
from myapp.Models.Dispatch_models import Dispatch, DispatchCompany
from myapp.Models.Invoicing_models import (
    Client, CustomerAllowedPaymentMethod, CustomerCompany, Invoice,
)
from myapp.Models.Transaction_models import IncomingPayment
from myapp.Utils.features import set_user_features

User = get_user_model()
PAYMENTS = "/api/v1/transactions/payments/"


def read_csv(resp):
    raw = b"".join(resp.streaming_content).decode("utf-8")
    assert raw.startswith("﻿")
    rows = list(csv.reader(io.StringIO(raw[1:])))
    return rows[0], rows[1:]


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class ProvisionalRateTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        Currency.objects.get_or_create(code="USD", defaults={"name": "US Dollar", "symbol": "$"})
        cls.zelle, _ = PaymentMethod.objects.get_or_create(code="zelle", defaults={"label": "Zelle"})
        cls.customer = User.objects.create_user(
            email="prov@example.com", password="Pass12345!", role=UserRole.CUSTOMER, is_active=True)
        cls.admin = User.objects.create_user(
            email="prov-admin@example.com", password="Pass12345!", role=UserRole.ADMIN)

        def pay(ref, provisional, rate, gross):
            return IncomingPayment.objects.create(
                reference=ref, customer=cls.customer, payment_method=cls.zelle,
                sender_name="S", external_transaction_id=f"E-{ref}", currency_id="USD",
                amount=Decimal("100.00"), status="submitted", occurred_on=date(2026, 11, 5),
                screenshot_transaction="p/x.png", exchange_rate=Decimal(rate),
                gross_pkr=Decimal(gross), is_rate_provisional=provisional)
        cls.prov = pay("PR-PROV", True, "280.5", "28050.00")
        cls.final = pay("PR-FINAL", False, "278.25", "27825.00")

    def _as(self, user):
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")

    def test_customer_api_hides_provisional_rate_only(self):
        self._as(self.customer)
        prov = self.client.get(f"{PAYMENTS}{self.prov.id}/").json()
        self.assertIsNone(prov["exchange_rate"])
        self.assertIsNone(prov["gross_pkr"])
        self.assertTrue(prov["is_rate_provisional"])
        final = self.client.get(f"{PAYMENTS}{self.final.id}/").json()
        self.assertEqual(Decimal(final["exchange_rate"]), Decimal("278.25"))
        listed = {r["reference"]: r for r in self.client.get(PAYMENTS).json()["results"]}
        self.assertIsNone(listed["PR-PROV"]["exchange_rate"])
        self.assertIsNone(listed["PR-PROV"]["gross_pkr"])
        self.assertEqual(Decimal(listed["PR-FINAL"]["gross_pkr"]), Decimal("27825.00"))
        dash = {r["id"]: r for r in self.client.get(PAYMENTS, {"view": "dashboard"}).json()["results"]}
        self.assertIsNone(dash[str(self.prov.id)]["exchange_rate"])

    def test_staff_still_see_provisional_rate(self):
        self._as(self.admin)
        prov = self.client.get(f"{PAYMENTS}{self.prov.id}/").json()
        self.assertEqual(Decimal(prov["exchange_rate"]), Decimal("280.5"))
        self.assertEqual(Decimal(prov["gross_pkr"]), Decimal("28050.00"))

    def test_customer_csv_blanks_provisional_rate(self):
        self._as(self.customer)
        header, rows = read_csv(self.client.get(f"{PAYMENTS}my-export.csv/"))
        self.assertNotIn("Rate status", header)
        by_ref = {r[0]: dict(zip(header, r)) for r in rows}
        self.assertEqual(by_ref["PR-PROV"]["Exchange rate"], "")
        self.assertEqual(by_ref["PR-PROV"]["Gross PKR"], "")
        self.assertEqual(by_ref["PR-FINAL"]["Exchange rate"], "278.250000")
        self.assertNotIn("280.5", ",".join(",".join(r) for r in rows))

    def test_csv_exports_share_one_format(self):
        IncomingPayment.objects.filter(pk=self.final.pk).update(
            created_at=datetime(2026, 11, 5, 19, 30, 5, tzinfo=dt_tz.utc))
        self._as(self.customer)
        resp = self.client.get(f"{PAYMENTS}my-export.csv/")
        self.assertIn('filename="my-payments-', resp["Content-Disposition"])
        header, rows = read_csv(resp)
        row = {r[0]: dict(zip(header, r)) for r in rows}["PR-FINAL"]
        # local time (PKT = UTC+5) with seconds, ISO date
        self.assertEqual(row["Submitted at"], "2026-11-06 00:30:05")
        self.assertEqual(row["Date"], "2026-11-05")
        self._as(self.admin)
        header, rows = read_csv(self.client.get(f"{PAYMENTS}export.csv/"))
        row = {r[0]: dict(zip(header, r)) for r in rows}["PR-FINAL"]
        self.assertEqual(row["Submitted at"], "2026-11-06 00:30:05")
        self.assertEqual(row["Date"], "2026-11-05")


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
@mock.patch("myapp.Views.Invoicing_views._build_and_cache_pdf", lambda *a, **k: None)
class DispatchInvoiceRulesTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="disp@example.com", password="Pass12345!", role=UserRole.CUSTOMER,
            is_active=True, email_verified=True)
        set_user_features(self.user, {"invoicing": True, "dispatch": True})
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(self.user).access_token}")
        self.cl = Client.objects.create(customer=self.user, name="Broker", email="b@x.example")
        self.co = CustomerCompany.objects.create(customer=self.user, name="Acme", is_primary=True)
        self.zelle, _ = PaymentMethod.objects.get_or_create(code="zelle", defaults={"label": "Zelle"})
        self.other, _ = PaymentMethod.objects.get_or_create(code="other_d", defaults={"label": "Other"})
        PaymentMethod.objects.filter(code__in=["zelle", "other_d"]).update(is_active=True)
        CustomerAllowedPaymentMethod.objects.create(
            customer=self.user, payment_method=self.zelle, is_primary=True)
        carrier = DispatchCompany.objects.create(customer=self.user, name="Carrier")
        self.load = Dispatch.objects.create(
            customer=self.user, company=carrier, load_number="L-1",
            dispatch_fee=Decimal("250.00"))
        self.url = f"/api/v1/dispatch/loads/{self.load.id}/generate-invoice/"

    def body(self, **over):
        data = {"client_id": str(self.cl.id), "company_id": str(self.co.id),
                "payment_method_codes": ["zelle"], "due_date": "2026-12-31",
                "action": "draft"}
        data.update(over)
        return {k: v for k, v in data.items() if v is not ...}

    def test_due_date_required(self):
        for over in ({"due_date": ...}, {"due_date": None}):
            resp = self.client.post(self.url, self.body(**over), format="json")
            self.assertEqual(resp.status_code, 400, over)
            self.assertIn("due_date", resp.json())
        self.assertFalse(Invoice.objects.exists())

    def test_payment_method_required_no_admin_fallback(self):
        for codes, msg in (([], "Select at least one payment method."),
                           (["other_d"], "None of these payment methods are enabled on your account.")):
            resp = self.client.post(self.url, self.body(payment_method_codes=codes), format="json")
            self.assertEqual(resp.status_code, 400, codes)
            self.assertEqual(resp.json()["payment_method_codes"], [msg])
        CustomerAllowedPaymentMethod.objects.filter(customer=self.user).delete()
        resp = self.client.post(self.url, self.body(), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Ask the PaidiX team", resp.json()["payment_method_codes"][0])
        self.assertFalse(Invoice.objects.exists())

    def test_valid_request_creates_invoice_with_chosen_method_and_due_date(self):
        resp = self.client.post(self.url, self.body(), format="json")
        self.assertIn(resp.status_code, (200, 201), resp.content)
        inv = Invoice.objects.get()
        self.assertEqual(str(inv.due_date), "2026-12-31")
        self.assertEqual(inv.payment_method_id, "zelle")
        self.assertEqual(list(inv.invoice_payment_methods.values_list("payment_method_id", flat=True)),
                         ["zelle"])
