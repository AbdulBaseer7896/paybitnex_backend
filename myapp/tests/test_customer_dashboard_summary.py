"""#2: customer dashboard totals (GET /transactions/payments/summary/).

- "Pending in foreign currency" must not count completed (or PKR-sent /
  rejected) payments: pending_by_currency.
- "Total transferred to you (Lifetime)" must ignore the dashboard's date
  filter: transferred_lifetime.
- A pkr_sent payment (PKR sent, waiting for the customer to confirm) counts
  as received, not as pending: received_pkr / received_count / lifetime.
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from myapp.Models.Auth_models import UserRole
from myapp.Models.Core_models import Currency, PaymentMethod
from myapp.Models.Transaction_models import IncomingPayment

User = get_user_model()
SUMMARY = "/api/v1/transactions/payments/summary/"
NOVEMBER = {"date_by": "tx_date", "date_from": "2026-11-01", "date_to": "2026-11-30"}


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class CustomerDashboardSummaryTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = User.objects.create_user(
            email="dash@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, is_active=True)
        cls.other = User.objects.create_user(
            email="dash-other@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, is_active=True)
        Currency.objects.get_or_create(code="USD", defaults={"name": "US Dollar", "symbol": "$"})
        Currency.objects.get_or_create(code="GBP", defaults={"name": "Pound", "symbol": "£"})
        zelle, _ = PaymentMethod.objects.get_or_create(code="zelle", defaults={"label": "Zelle"})

        def pay(ref, amount, st, day, month=11, ccy="USD", net=None, who=None):
            p = IncomingPayment.objects.create(
                reference=ref, customer=who or cls.customer, payment_method=zelle,
                sender_name="S", external_transaction_id=f"E-{ref}", currency_id=ccy,
                amount=Decimal(amount), occurred_on=date(2026, month, day),
                screenshot_transaction="p/x.png")
            # Set status / PKR directly: no status-change side effects needed.
            IncomingPayment.objects.filter(pk=p.pk).update(
                status=st, net_pkr=Decimal(net) if net else None)

        # In November (the dashboard window used below)
        pay("SUB", "100.00", "submitted", 2)
        pay("REV", "200.00", "under_review", 3)
        pay("VER", "300.00", "verified", 4)
        pay("HOLD", "50.00", "on_hold", 5, ccy="GBP")
        pay("SENT", "400.00", "pkr_sent", 6, net="110000.00")
        pay("DONE", "500.00", "completed", 7, net="133000.00")
        pay("REJ", "999.00", "rejected", 8)
        # Outside the window
        pay("DONE-OCT", "1000.00", "completed", 15, month=10, net="270000.00")
        pay("SUB-OCT", "70.00", "submitted", 16, month=10)
        # Another customer
        pay("OTHER", "800.00", "completed", 9, net="210000.00", who=cls.other)

    def setUp(self):
        self.client.force_authenticate(self.customer)

    def test_pending_by_currency_leaves_out_completed_sent_and_rejected(self):
        body = self.client.get(SUMMARY, NOVEMBER).json()
        self.assertEqual(body["pending_by_currency"], {
            "USD": {"total": 600.0, "count": 3},   # SUB + REV + VER
            "GBP": {"total": 50.0, "count": 1},    # HOLD
        })
        # Unchanged: "Total sent by currency" still counts everything but rejected.
        self.assertEqual(body["submitted_by_currency"]["USD"],
                         {"total": 1500.0, "count": 5})

    def test_transferred_lifetime_ignores_the_date_filter(self):
        body = self.client.get(SUMMARY, NOVEMBER).json()
        # DONE + SENT (pkr_sent) + DONE-OCT, not the other customer
        self.assertEqual(body["transferred_lifetime"], 513000.0)
        # Other filters don't narrow it either.
        narrowed = self.client.get(SUMMARY, {**NOVEMBER, "status": "submitted",
                                             "currency": "GBP"}).json()
        self.assertEqual(narrowed["transferred_lifetime"], 513000.0)

    def test_pkr_sent_counts_as_received_not_pending(self):
        body = self.client.get(SUMMARY, NOVEMBER).json()
        # PKR received card (filtered): DONE + SENT
        self.assertEqual(body["received_pkr"], 243000.0)
        self.assertEqual(body["received_count"], 2)
        # Awaiting verification = sum of pending_by_currency counts: SUB, REV, VER, HOLD
        self.assertEqual(sum(c["count"] for c in body["pending_by_currency"].values()), 4)
        # Existing fields keep their meaning (admin dashboard, other clients).
        self.assertEqual(body["transferred"], 133000.0)   # completed only
        self.assertEqual(body["pending"], 5)              # still includes pkr_sent

    def test_pending_follows_the_date_filter(self):
        october = {"date_by": "tx_date", "date_from": "2026-10-01", "date_to": "2026-10-31"}
        body = self.client.get(SUMMARY, october).json()
        self.assertEqual(body["pending_by_currency"], {"USD": {"total": 70.0, "count": 1}})
