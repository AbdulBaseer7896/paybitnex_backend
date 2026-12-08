"""Item #23: payment edit / delete rules.

Customers may edit or delete their own payment only before it is cleared
(verified), every edit / delete needs a reason, and each one is written to
the audit log. Staff are not status-locked but also need a reason.
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from myapp.Models.Audit_models import AuditLog
from myapp.Models.Auth_models import UserRole
from myapp.Models.Core_models import Currency, PaymentMethod
from myapp.Models.Invoicing_models import CustomerAllowedPaymentMethod
from myapp.Models.Transaction_models import IncomingPayment

User = get_user_model()


def url(payment):
    return f"/api/v1/transactions/payments/{payment.pk}/"


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class PaymentEditDeleteTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            email="admin@example.com", password="Pass12345!", role=UserRole.ADMIN,
        )
        cls.customer = User.objects.create_user(
            email="cust@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, full_name="Cara Customer", is_active=True,
        )
        cls.other = User.objects.create_user(
            email="other@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, is_active=True,
        )
        Currency.objects.get_or_create(code="USD", defaults={"name": "US Dollar", "symbol": "$"})
        Currency.objects.get_or_create(code="EUR", defaults={"name": "Euro", "symbol": "€"})
        Currency.objects.filter(code__in=["USD", "EUR"]).update(is_active=True)
        cls.zelle, _ = PaymentMethod.objects.get_or_create(
            code="zelle", defaults={"label": "Zelle"})
        cls.ach, _ = PaymentMethod.objects.get_or_create(
            code="ach_wire", defaults={"label": "ACH / Wire"})
        PaymentMethod.objects.filter(code__in=["zelle", "ach_wire"]).update(is_active=True)

    def pay(self, ref, st="submitted", customer=None, cur="USD", **extra):
        return IncomingPayment.objects.create(
            reference=ref, customer=customer or self.customer,
            payment_method=self.zelle, sender_name="Sam Sender",
            sender_company="Acme", external_transaction_id=f"EXT-{ref}",
            currency_id=cur, amount=Decimal("100.00"), status=st,
            occurred_on=date(2026, 12, 1),
            screenshot_transaction="proofs/txn/x.png", **extra,
        )

    def _as(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _audits(self, payment, action):
        # Only the #23 entries (they carry the reason); generic activity
        # signals may also log saves of the same payment.
        return AuditLog.objects.filter(
            target_model="IncomingPayment", target_id=str(payment.pk), action=action,
            metadata__has_key="reason",
        )

    # ── the gap: customer locked after cleared ───────────────────────
    def test_customer_cannot_edit_or_delete_after_cleared(self):
        self._as(self.customer)
        for st in ("verified", "pkr_sent", "completed", "on_hold", "rejected"):
            p = self.pay(f"PX-{st}", st=st)
            resp = self.client.patch(url(p), {"sender_name": "X", "reason": "typo"}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, st)
            self.assertIn("can no longer be edited", resp.json()["detail"])
            resp = self.client.delete(url(p), {"reason": "typo"}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, st)
            p.refresh_from_db()
            self.assertEqual(p.sender_name, "Sam Sender")
        self.assertFalse(AuditLog.objects.filter(
            target_model="IncomingPayment", metadata__has_key="reason").exists())

    def test_customer_can_edit_while_submitted_or_under_review(self):
        self._as(self.customer)
        for st in ("submitted", "under_review"):
            p = self.pay(f"PX-ok-{st}", st=st)
            resp = self.client.patch(url(p), {"sender_name": "Sam S.", "reason": "Name typo"},
                                     format="json")
            self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)
            p.refresh_from_db()
            self.assertEqual(p.sender_name, "Sam S.")
            self.assertEqual(p.status, st)

    # ── reason ───────────────────────────────────────────────────────
    def test_reason_is_required(self):
        p = self.pay("PX-R")
        self._as(self.customer)
        resp = self.client.patch(url(p), {"sender_name": "X"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("reason", resp.json())
        resp = self.client.patch(url(p), {"sender_name": "X", "reason": "   "}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        resp = self.client.patch(url(p), {"sender_name": "X", "reason": "x" * 501}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        resp = self.client.delete(url(p))
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        p.refresh_from_db()
        self.assertEqual(p.sender_name, "Sam Sender")

    # ── audit ────────────────────────────────────────────────────────
    def test_edit_is_audited_with_old_and_new_values(self):
        p = self.pay("PX-A", exchange_rate=Decimal("280"), is_rate_provisional=True,
                     gross_pkr=Decimal("28000.00"))
        self._as(self.customer)
        resp = self.client.patch(url(p), {"amount": "200.00", "sender_name": "Sam S.",
                                          "reason": "Wrong amount"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)
        p.refresh_from_db()
        self.assertEqual(p.amount, Decimal("200.00"))
        # Provisional PKR figure follows the new amount.
        self.assertEqual(p.gross_pkr, Decimal("56000.00"))
        log = self._audits(p, AuditLog.ACTION_UPDATE).get()
        self.assertEqual(log.user, self.customer)
        self.assertEqual(log.metadata["reason"], "Wrong amount")
        self.assertEqual(log.metadata["reference"], "PX-A")
        self.assertIn("amount", log.metadata["changed_fields"])
        self.assertIn("sender_name", log.metadata["changed_fields"])
        self.assertEqual(log.before["amount"], "100.00")
        self.assertEqual(log.after["amount"], "200.00")
        self.assertEqual(log.before["sender_name"], "Sam Sender")
        self.assertIn("Wrong amount", log.description)

    def test_delete_is_audited_and_reason_can_be_a_query_param(self):
        self._as(self.customer)
        p = self.pay("PX-D1")
        resp = self.client.delete(url(p), {"reason": "Submitted twice"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(IncomingPayment.objects.filter(pk=p.pk).exists())
        log = self._audits(p, AuditLog.ACTION_DELETE).get()
        self.assertEqual(log.metadata["reason"], "Submitted twice")
        self.assertEqual(log.before["reference"], "PX-D1")
        self.assertEqual(log.before["amount"], "100.00")
        self.assertEqual(log.before["status"], "submitted")

        p2 = self.pay("PX-D2")
        resp = self.client.delete(url(p2) + "?reason=Duplicate")
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(self._audits(p2, AuditLog.ACTION_DELETE).get().metadata["reason"],
                         "Duplicate")

    # ── what a customer may change ───────────────────────────────────
    def test_customer_cannot_send_staff_fields(self):
        p = self.pay("PX-F")
        self._as(self.customer)
        for field, value in (("status", "completed"), ("fee_percentage", "0"),
                             ("exchange_rate", "999"), ("customer", str(self.other.pk))):
            resp = self.client.patch(url(p), {field: value, "reason": "x"}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, field)
            self.assertEqual(resp.json()["fields"], [field])
        p.refresh_from_db()
        self.assertEqual(p.status, "submitted")
        self.assertEqual(p.customer, self.customer)

    def test_create_rules_still_apply(self):
        self._as(self.customer)
        # Only granted methods are allowed once the customer has grants.
        CustomerAllowedPaymentMethod.objects.create(customer=self.customer,
                                                    payment_method=self.zelle)
        p = self.pay("PX-M")
        resp = self.client.patch(url(p), {"payment_method": "ach_wire", "reason": "x"},
                                 format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("payment_method", resp.json())
        # Confirmation code must stay unique among non-rejected payments.
        self.pay("PX-OTHER")
        resp = self.client.patch(url(p), {"external_transaction_id": "EXT-PX-OTHER",
                                          "reason": "x"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("external_transaction_id", resp.json())

    def test_partial_edit_keeps_currency(self):
        p = self.pay("PX-EUR", cur="EUR")
        self._as(self.customer)
        resp = self.client.patch(url(p), {"sender_name": "New", "reason": "x"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)
        p.refresh_from_db()
        self.assertEqual(p.currency_id, "EUR")

    def test_amount_fixed_once_real_figures_applied(self):
        p = self.pay("PX-FEE", st="under_review", exchange_rate=Decimal("278.5"),
                     is_rate_provisional=False, fee_percentage=Decimal("5"))
        self._as(self.customer)
        resp = self.client.patch(url(p), {"amount": "50", "reason": "x"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        resp = self.client.patch(url(p), {"sender_name": "Ok", "reason": "x"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)

    def test_customer_cannot_touch_someone_elses_payment(self):
        p = self.pay("PX-O", customer=self.other)
        self._as(self.customer)
        self.assertEqual(self.client.patch(url(p), {"reason": "x"}, format="json").status_code,
                         status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.delete(url(p) + "?reason=x").status_code,
                         status.HTTP_404_NOT_FOUND)

    # ── staff ────────────────────────────────────────────────────────
    def test_staff_need_a_reason_and_are_audited_but_not_locked(self):
        p = self.pay("PX-S", st="verified")
        self._as(self.admin)
        resp = self.client.patch(url(p), {"sender_name": "Fixed"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        resp = self.client.patch(url(p), {"sender_name": "Fixed", "reason": "Bank name"},
                                 format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)
        log = self._audits(p, AuditLog.ACTION_UPDATE).get()
        self.assertEqual(log.user, self.admin)
        self.assertEqual(log.after["sender_name"], "Fixed")
        resp = self.client.delete(url(p), {"reason": "Test data"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(self._audits(p, AuditLog.ACTION_DELETE).exists())
