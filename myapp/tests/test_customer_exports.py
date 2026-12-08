"""Item #70: customer exports (payments + invoices CSV) match the screen."""
import csv
import io
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from myapp.Models.Auth_models import UserRole
from myapp.Models.Core_models import Currency, PaymentMethod
from myapp.Models.Invoicing_models import Client, CustomerCompany, Invoice
from myapp.Models.Transaction_models import IncomingPayment
from myapp.Utils.features import set_user_features

User = get_user_model()
P_LIST = "/api/v1/transactions/payments/"
P_EXPORT = "/api/v1/transactions/payments/my-export.csv/"
I_LIST = "/api/v1/invoicing/invoices/"
I_STATS = "/api/v1/invoicing/invoices/stats/"
I_EXPORT = "/api/v1/invoicing/invoices/export.csv/"


def read_csv(resp):
    raw = b"".join(resp.streaming_content).decode("utf-8")
    assert raw.startswith("﻿")
    rows = list(csv.reader(io.StringIO(raw.lstrip("﻿"))))
    return rows[0], rows[1:]


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class CustomerExportTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = User.objects.create_user(
            email="cust@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, full_name="Cara Customer", is_active=True,
        )
        cls.other = User.objects.create_user(
            email="other@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, is_active=True,
        )
        cls.admin = User.objects.create_user(
            email="admin@example.com", password="Pass12345!", role=UserRole.ADMIN,
        )
        Currency.objects.get_or_create(code="USD", defaults={"name": "US Dollar", "symbol": "$"})
        cls.zelle, _ = PaymentMethod.objects.get_or_create(code="zelle", defaults={"label": "Zelle"})
        cls.ach, _ = PaymentMethod.objects.get_or_create(code="ach_wire", defaults={"label": "ACH / Wire"})

        def pay(ref, amount, method, st="submitted", who=None, day=1, **extra):
            return IncomingPayment.objects.create(
                reference=ref, customer=who or cls.customer, payment_method=method,
                sender_name="Sam", sender_company=extra.pop("sender_company", "Acme"),
                external_transaction_id=f"EXT-{ref}", currency_id="USD",
                amount=Decimal(amount), status=st, occurred_on=date(2026, 11, day),
                screenshot_transaction="proofs/txn/x.png", **extra,
            )

        pay("PX-1", "100.00", cls.zelle, day=1)
        pay("PX-2", "250.00", cls.zelle, st="verified", day=10,
            exchange_rate=Decimal("278.5"), real_exchange_rate=Decimal("280.1"),
            fee_percentage=Decimal("5"), fee_amount_foreign=Decimal("12.50"),
            net_amount_foreign=Decimal("237.50"), gross_pkr=Decimal("69625.00"),
            net_pkr=Decimal("66143.75"))
        pay("PX-3", "900.00", cls.ach, st="under_review", day=20, sender_company="=cmd")
        pay("PX-OTHER", "100.00", cls.zelle, who=cls.other, day=5)

        # Invoices
        set_user_features(cls.customer, {"invoicing": True})
        client = Client.objects.create(customer=cls.customer, name="Jane Buyer",
                                       email="jane@buyer.test")
        company = CustomerCompany.objects.create(customer=cls.customer, name="Cara Co",
                                                 is_primary=True)

        def inv(num, total, st, **extra):
            return Invoice.objects.create(
                customer=cls.customer, client=client, company=company, number=num,
                subtotal=Decimal(total), total=Decimal(total), status=st,
                share_token=f"tok-{num}",
                client_snapshot={"name": "Jane Buyer", "email": "jane@buyer.test"},
                company_snapshot={"name": "Cara Co"}, **extra,
            )

        inv("INV-1", "100.00", "sent")
        inv("INV-2", "250.00", "paid", paid_at=timezone.now())
        inv("INV-3", "40.00", "draft")
        inv("INV-4", "999.00", "void")

    def _as(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    # ── payments ─────────────────────────────────────────────────────
    def test_payment_export_matches_list_rows_and_order(self):
        self._as(self.customer)
        for params in ({}, {"status": "verified"}, {"payment_method": "zelle"},
                       {"search": "PX-3"}, {"ordering": "-tx_date,-created_at"},
                       {"date_from": "2026-11-05", "date_to": "2026-11-30"}):
            listed = [r["reference"] for r in
                      self.client.get(P_LIST, {**params, "page_size": 100}).json()["results"]]
            resp = self.client.get(P_EXPORT, params)
            self.assertEqual(resp.status_code, status.HTTP_200_OK, params)
            _, rows = read_csv(resp)
            self.assertEqual([r[0] for r in rows], listed, params)
            self.assertNotIn("PX-OTHER", [r[0] for r in rows])

    def test_payment_export_has_no_internal_columns(self):
        self._as(self.customer)
        header, rows = read_csv(self.client.get(P_EXPORT, {"search": "PX-2"}))
        for internal in ("Actual Rate (Real)", "Rate Spread Profit (PKR)",
                         "Customer email", "Verified by"):
            self.assertNotIn(internal, header)
        row = dict(zip(header, rows[0]))
        self.assertEqual(row["Exchange rate"], "278.500000")
        self.assertEqual(row["Rate status"], "Final")
        self.assertEqual(row["Net PKR"], "66143.75")
        self.assertEqual(row["Status"], "Verified")
        self.assertEqual(row["Payment method"], "Zelle")
        self.assertNotIn("280.1", ",".join(rows[0]))

    def test_payment_export_labels_and_formula_safety(self):
        self._as(self.customer)
        header, rows = read_csv(self.client.get(P_EXPORT, {"search": "PX-3"}))
        row = dict(zip(header, rows[0]))
        self.assertEqual(row["Status"], "Under Processing")
        self.assertEqual(row["Sender company"], "'=cmd")

    def test_staff_and_anonymous_cannot_use_customer_export(self):
        self._as(self.admin)
        self.assertEqual(self.client.get(P_EXPORT).status_code, status.HTTP_403_FORBIDDEN)
        self.client.credentials()
        self.assertEqual(self.client.get(P_EXPORT).status_code, status.HTTP_401_UNAUTHORIZED)

    # ── invoices ─────────────────────────────────────────────────────
    def test_invoice_export_matches_list_and_stats(self):
        self._as(self.customer)
        for params in ({}, {"status": "paid"}, {"search": "INV-1"}):
            listed = [r["number"] for r in
                      self.client.get(I_LIST, {**params, "page_size": 100}).json()["results"]]
            resp = self.client.get(I_EXPORT, params)
            self.assertEqual(resp.status_code, status.HTTP_200_OK, params)
            header, rows = read_csv(resp)
            self.assertEqual([r[0] for r in rows], listed, params)
            # Totals: same as the stats tiles (void excluded from billed).
            stats = self.client.get(I_STATS, params).json()
            col = header.index("Total")
            st = header.index("Status")
            billed = sum(Decimal(r[col]) for r in rows if r[st] != "Void")
            self.assertEqual(billed, Decimal(stats["total_billed"]), params)
            self.assertEqual(sum(1 for r in rows if r[st] != "Void"), stats["count"], params)

    def test_invoice_export_columns(self):
        self._as(self.customer)
        header, rows = read_csv(self.client.get(I_EXPORT, {"search": "INV-2"}))
        row = dict(zip(header, rows[0]))
        self.assertEqual(row["Client"], "Jane Buyer")
        self.assertEqual(row["Issued by (company)"], "Cara Co")
        self.assertEqual(row["Status"], "Paid")
        self.assertEqual(row["Total"], "250.00")
        self.assertTrue(row["Paid at"])

    def test_invoice_export_needs_invoicing_and_is_scoped(self):
        self._as(self.other)   # no invoicing feature
        self.assertEqual(self.client.get(I_EXPORT).status_code, status.HTTP_403_FORBIDDEN)
        set_user_features(self.other, {"invoicing": True})
        from django.core.cache import cache
        cache.clear()
        _, rows = read_csv(self.client.get(I_EXPORT))
        self.assertEqual(rows, [])
