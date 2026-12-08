"""Item #15: admin all-payments list filters + CSV export."""
import csv
import io
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from myapp.Models.Auth_models import UserRole
from myapp.Models.Core_models import Currency, PaymentMethod
from myapp.Models.Transaction_models import IncomingPayment

User = get_user_model()
LIST = "/api/v1/transactions/payments/"
EXPORT = "/api/v1/transactions/payments/export.csv/"


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class PaymentsListExportTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            email="admin@example.com", password="Pass12345!", role=UserRole.ADMIN,
        )
        cls.accountant = User.objects.create_user(
            email="acc@example.com", password="Pass12345!", role=UserRole.ACCOUNTANT,
        )
        cls.customer = User.objects.create_user(
            email="cust@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, full_name="Cara Customer",
            is_active=True, email_verified=True,
        )
        Currency.objects.get_or_create(code="USD", defaults={"name": "US Dollar", "symbol": "$"})
        Currency.objects.get_or_create(code="EUR", defaults={"name": "Euro", "symbol": "€"})
        cls.zelle, _ = PaymentMethod.objects.get_or_create(
            code="zelle", defaults={"label": "Zelle"})
        cls.ach, _ = PaymentMethod.objects.get_or_create(
            code="ach_wire", defaults={"label": "ACH / Wire"})

        def pay(ref, amount, method, cur="USD", st="submitted", day=1, **extra):
            return IncomingPayment.objects.create(
                reference=ref, customer=cls.customer, payment_method=method,
                sender_name=extra.pop("sender_name", "Sam Sender"),
                sender_company=extra.pop("sender_company", "Acme"),
                external_transaction_id=extra.pop("ext", f"EXT-{ref}"),
                currency_id=cur, amount=Decimal(amount), status=st,
                occurred_on=date(2026, 11, day),
                screenshot_transaction="proofs/txn/x.png", **extra,
            )

        pay("PX-1", "100.00", cls.zelle, day=1)
        pay("PX-2", "250.00", cls.zelle, day=10, st="verified")
        pay("PX-3", "900.00", cls.ach, day=20)
        pay("PX-4", "50.00", cls.ach, cur="EUR", day=25, st="rejected")
        # A row with spreadsheet-dangerous text and a long numeric ID.
        pay("PX-5", "75.00", cls.zelle, day=28,
            sender_name="=HYPERLINK(\"http://evil\")", sender_company="+cmd",
            ext="0012345678901234")

    def _as(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _refs(self, **params):
        params.setdefault("include_stale", "true")
        params.setdefault("page_size", 100)
        resp = self.client.get(LIST, params)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)
        data = resp.json()
        refs = sorted(r["reference"] for r in data["results"])
        self.assertEqual(data["count"], len(refs), "count must equal the rows")
        return refs

    def _csv(self, **params):
        params.setdefault("include_stale", "true")
        resp = self.client.get(EXPORT, params)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        raw = b"".join(resp.streaming_content).decode("utf-8")
        self.assertTrue(raw.startswith("﻿"), "UTF-8 BOM for Excel")
        rows = list(csv.reader(io.StringIO(raw.lstrip("﻿"))))
        return rows[0], rows[1:]

    # ── list filters ─────────────────────────────────────────────
    def test_method_filter(self):
        self._as(self.admin)
        self.assertEqual(self._refs(payment_method="ach_wire"), ["PX-3", "PX-4"])

    def test_amount_range_is_inclusive(self):
        self._as(self.admin)
        self.assertEqual(self._refs(amount_min="100", amount_max="250"), ["PX-1", "PX-2"])

    def test_invalid_amount_is_ignored(self):
        self._as(self.admin)
        self.assertEqual(len(self._refs(amount_min="abc")), 5)

    def test_filters_combine(self):
        self._as(self.admin)
        self.assertEqual(
            self._refs(payment_method="zelle", status="submitted",
                       date_from="2026-11-01", date_to="2026-11-15"),
            ["PX-1"],
        )
        self.assertEqual(self._refs(currency="EUR"), ["PX-4"])

    # ── export ───────────────────────────────────────────────────
    def test_export_matches_list_for_same_filters(self):
        self._as(self.admin)
        for params in ({}, {"payment_method": "zelle"},
                       {"amount_min": "60", "amount_max": "300"},
                       {"status": "submitted", "date_to": "2026-11-21"},
                       {"search": "PX-3"}):
            _, rows = self._csv(**params)
            self.assertEqual(sorted(r[0] for r in rows), self._refs(**params), params)

    def test_export_columns_line_up_with_header(self):
        self._as(self.admin)
        header, rows = self._csv(search="PX-3")
        self.assertEqual(len(rows), 1)
        row = dict(zip(header, rows[0]))
        self.assertEqual(len(rows[0]), len(header))
        self.assertEqual(row["Reference"], "PX-3")
        self.assertEqual(row["Date"], "2026-11-20")
        self.assertEqual(row["Customer email"], "cust@example.com")
        self.assertEqual(row["Amount"], "900.00")
        self.assertEqual(row["Payment method"], "ACH / Wire")

    def test_export_neutralises_formulas_and_keeps_ids_as_text(self):
        self._as(self.admin)
        header, rows = self._csv(search="PX-5")
        row = dict(zip(header, rows[0]))
        self.assertEqual(row["Sender name"], "'=HYPERLINK(\"http://evil\")")
        self.assertEqual(row["Sender company"], "'+cmd")
        self.assertEqual(row["External tx ID"], '="0012345678901234"')

    def test_export_defaults_match_list(self):
        # Same query string, no flags: the CSV must give the same rows in
        # the same order as the list (stale rows hidden in both, newest
        # submission first in both). Nothing is sorted before comparing.
        IncomingPayment.objects.create(
            reference="PX-STALE", customer=self.customer, payment_method=self.zelle,
            sender_company="Acme", currency_id="USD", amount=Decimal("10.00"),
            status="pkr_sent", is_stale=True, occurred_on=date(2026, 11, 2),
            screenshot_transaction="proofs/txn/x.png",
        )
        self._as(self.admin)
        for params in ({}, {"include_stale": "true"}, {"ordering": "amount"},
                       {"payment_method": "zelle"}):
            resp = self.client.get(LIST, {**params, "page_size": 100})
            listed = [r["reference"] for r in resp.json()["results"]]
            resp = self.client.get(EXPORT, params)
            raw = b"".join(resp.streaming_content).decode("utf-8")
            exported = [r[0] for r in
                        list(csv.reader(io.StringIO(raw.lstrip("\ufeff"))))[1:]]
            self.assertEqual(exported, listed, params)
            self.assertEqual("PX-STALE" in exported,
                             params.get("include_stale") == "true", params)

    def test_numeric_search_respects_other_filters(self):
        # Another customer with a payment of the same amount (100.00).
        other = User.objects.create_user(
            email="other@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, full_name="Olly Other", is_active=True,
        )
        IncomingPayment.objects.create(
            reference="PX-OTHER", customer=other, payment_method=self.zelle,
            sender_company="Acme", currency_id="USD", amount=Decimal("100.00"),
            status="submitted", occurred_on=date(2026, 11, 3),
            screenshot_transaction="proofs/txn/x.png",
        )
        self._as(self.admin)
        scoped = {"customer": str(self.customer.pk), "search": "100"}
        self.assertEqual(self._refs(**scoped), ["PX-1"])
        _, rows = self._csv(**scoped)
        self.assertEqual([r[0] for r in rows], ["PX-1"])
        # Status / currency / exact amount still apply to numeric matches.
        self.assertEqual(self._refs(search="100", status="verified"), [])
        self.assertEqual(self._refs(search="100", currency="EUR"), [])
        self.assertEqual(self._refs(search="100", amount="250.00"), [])
        # Unscoped numeric search still finds both customers' payments.
        self.assertEqual(self._refs(search="100"), ["PX-1", "PX-OTHER"])

    def test_non_finite_numbers_are_ignored(self):
        self._as(self.admin)
        for params in ({"amount_min": "NaN"}, {"amount_max": "Infinity"},
                       {"amount_min": "-inf"}, {"search": "NaN"},
                       {"search": "Infinity"}):
            resp = self.client.get(LIST, {**params, "include_stale": "true"})
            self.assertEqual(resp.status_code, status.HTTP_200_OK, params)
            resp = self.client.get(EXPORT, {**params, "include_stale": "true"})
            self.assertEqual(resp.status_code, status.HTTP_200_OK, params)
        self.assertEqual(len(self._refs(amount_min="NaN")), 5)

    def test_accountant_can_export(self):
        self._as(self.accountant)
        self.assertEqual(self.client.get(EXPORT).status_code, status.HTTP_200_OK)

    def test_customer_cannot_export(self):
        self._as(self.customer)
        self.assertEqual(self.client.get(EXPORT).status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_cannot_export(self):
        self.assertEqual(self.client.get(EXPORT).status_code, status.HTTP_401_UNAUTHORIZED)
