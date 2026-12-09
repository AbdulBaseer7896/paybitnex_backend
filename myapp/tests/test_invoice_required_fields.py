"""Create Invoice: action, due_date and at least one payment method are required."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from myapp.Models.Auth_models import UserRole
from myapp.Models.Core_models import PaymentMethod
from myapp.Models.Invoicing_models import (
    Client, CustomerAllowedPaymentMethod, CustomerCompany, Invoice,
)
from myapp.Utils.features import set_user_features

User = get_user_model()
INVOICES = "/api/v1/invoicing/invoices/"


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
@mock.patch("myapp.Views.Invoicing_views._build_and_cache_pdf", lambda *a, **k: None)
@mock.patch("myapp.Views.Invoicing_views.InvoiceViewSet._send_emails", lambda *a, **k: [])
class _InvoiceTestBase(APITestCase):
    """Customer, client, company and allowed methods; no tests of its own."""
    def setUp(self):
        self.user = User.objects.create_user(
            email="inv@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, full_name="Inv User",
            is_active=True, email_verified=True,
        )
        set_user_features(self.user, {"invoicing": True})
        token = RefreshToken.for_user(self.user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.cl = Client.objects.create(customer=self.user, name="Jane", email="j@x.example")
        self.co = CustomerCompany.objects.create(customer=self.user, name="Acme", is_primary=True)
        self.zelle, _ = PaymentMethod.objects.get_or_create(code="zelle", defaults={"label": "Zelle"})
        self.ach, _ = PaymentMethod.objects.get_or_create(code="ach_t", defaults={"label": "ACH"})
        self.other, _ = PaymentMethod.objects.get_or_create(code="other_t", defaults={"label": "Other"})
        for pm in (self.zelle, self.ach, self.other):
            pm.is_active = True
            pm.save()
        CustomerAllowedPaymentMethod.objects.create(
            customer=self.user, payment_method=self.zelle, is_primary=True)
        CustomerAllowedPaymentMethod.objects.create(
            customer=self.user, payment_method=self.ach)

    def body(self, **over):
        data = {
            "client": str(self.cl.id), "company": str(self.co.id),
            "action": "draft", "due_date": "2026-12-31",
            "payment_methods": ["zelle"],
            "line_items": [{"name": "Work", "quantity": "1", "unit_price": "100"}],
        }
        data.update(over)
        return {k: v for k, v in data.items() if v is not ...}



@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
@mock.patch("myapp.Views.Invoicing_views._build_and_cache_pdf", lambda *a, **k: None)
@mock.patch("myapp.Views.Invoicing_views.InvoiceViewSet._send_emails", lambda *a, **k: [])
class InvoiceRequiredFieldsTests(_InvoiceTestBase):
    # ── create ────────────────────────────────────────────────────────
    def test_full_body_creates_for_every_action(self):
        for action in ("draft", "create", "send"):
            resp = self.client.post(INVOICES, self.body(action=action), format="json")
            self.assertEqual(resp.status_code, 201, (action, resp.content))
            self.assertEqual(resp.json()["due_date"], "2026-12-31")
            self.assertEqual([m["code"] for m in resp.json()["invoice_payment_methods"]], ["zelle"])

    def test_missing_action_and_due_date_reported_together(self):
        resp = self.client.post(
            INVOICES, self.body(action=..., due_date=...), format="json")
        self.assertEqual(resp.status_code, 400)
        body = resp.json()
        self.assertEqual(body["action"], ["This field is required."])
        self.assertEqual(body["due_date"], ["Due date is required."])
        self.assertFalse(Invoice.objects.exists())

    def test_missing_payment_methods(self):
        resp = self.client.post(INVOICES, self.body(payment_methods=...), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["payment_methods"], ["Select at least one payment method."])

    def test_bad_action_message_lists_the_choices(self):
        resp = self.client.post(INVOICES, self.body(action="publish"), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["action"],
                         ['"publish" is not a valid choice. Use draft, create, send.'])

    def test_action_is_ignored_on_draft_edit(self):
        iid = self.client.post(INVOICES, self.body(), format="json").json()["id"]
        resp = self.client.patch(f"{INVOICES}{iid}/", {"notes": "x"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertNotIn("action", resp.json())

    def test_blank_and_bad_values_rejected(self):
        for over, field in (
            ({"action": ""}, "action"),
            ({"action": "publish"}, "action"),
            ({"due_date": None}, "due_date"),
            ({"due_date": ""}, "due_date"),
            ({"payment_methods": []}, "payment_methods"),
        ):
            resp = self.client.post(INVOICES, self.body(**over), format="json")
            self.assertEqual(resp.status_code, 400, over)
            self.assertIn(field, resp.json(), over)
        self.assertFalse(Invoice.objects.exists())

    def test_only_not_allowed_methods_rejected_mixed_keeps_allowed(self):
        resp = self.client.post(INVOICES, self.body(payment_methods=["other_t"]), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["payment_methods"],
                         ["None of these payment methods are enabled on your account."])
        resp = self.client.post(INVOICES, self.body(payment_methods=["other_t", "ach_t", "zelle"]),
                                format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual([m["code"] for m in resp.json()["invoice_payment_methods"]],
                         ["ach_t", "zelle"])

    def test_legacy_single_payment_method_still_accepted(self):
        resp = self.client.post(
            INVOICES, self.body(payment_methods=..., payment_method="zelle"), format="json")
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_customer_without_any_method_gets_clear_message(self):
        CustomerAllowedPaymentMethod.objects.filter(customer=self.user).delete()
        resp = self.client.post(INVOICES, self.body(), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["payment_methods"],
                         ["No payment method is enabled on your account. "
                          "Ask the PaidiX team to enable one."])

    # ── edit draft ────────────────────────────────────────────────────
    def _draft(self):
        resp = self.client.post(INVOICES, self.body(payment_methods=["zelle", "ach_t"]), format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()["id"]

    def test_patch_may_skip_but_not_clear(self):
        iid = self._draft()
        ok = self.client.patch(f"{INVOICES}{iid}/", {"notes": "hi"}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(len(ok.json()["invoice_payment_methods"]), 2)   # kept
        for over, field in (({"due_date": None}, "due_date"),
                            ({"payment_methods": []}, "payment_methods"),
                            ({"payment_methods": ["other_t"]}, "payment_methods")):
            bad = self.client.patch(f"{INVOICES}{iid}/", over, format="json")
            self.assertEqual(bad.status_code, 400, over)
            self.assertIn(field, bad.json(), over)
        inv = Invoice.objects.get(pk=iid)
        self.assertEqual(str(inv.due_date), "2026-12-31")
        self.assertEqual(inv.invoice_payment_methods.count(), 2)

    def test_patch_can_change_methods_and_due_date(self):
        iid = self._draft()
        resp = self.client.patch(f"{INVOICES}{iid}/",
                                 {"payment_methods": ["ach_t"], "due_date": "2027-01-15"},
                                 format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["due_date"], "2027-01-15")
        self.assertEqual([m["code"] for m in resp.json()["invoice_payment_methods"]], ["ach_t"])

    def test_put_requires_due_date(self):
        iid = self._draft()
        body = self.body(due_date=..., action=...)
        resp = self.client.put(f"{INVOICES}{iid}/", body, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("due_date", resp.json())


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
@mock.patch("myapp.Views.Invoicing_views._build_and_cache_pdf", lambda *a, **k: None)
@mock.patch("myapp.Views.Invoicing_views.InvoiceViewSet._send_emails", lambda *a, **k: [])
class QuantityAndVoidTests(_InvoiceTestBase):
    """Senior feedback: whole-number quantities; void invoices have no link."""

    def _line(self, qty):
        return [{"name": "Work", "quantity": qty, "unit_price": "12"}]

    @staticmethod
    def _first_line_error(body):
        # DRF reports nested list errors as {"0": {...}} (or a list).
        errs = body["line_items"]
        return errs["0"] if isinstance(errs, dict) else errs[0]

    # ── quantity ───────────────────────────────────────────────────────
    def test_whole_quantities_accepted(self):
        for qty in (1, "2", "3.00", 10):
            resp = self.client.post(INVOICES, self.body(line_items=self._line(qty)), format="json")
            self.assertEqual(resp.status_code, 201, (qty, resp.content))

    def test_decimal_zero_negative_or_missing_quantity_rejected(self):
        for qty in ("1.41", "0.5", 0, -2, ...):
            line = self._line(qty) if qty is not ... else [{"name": "Work", "unit_price": "12"}]
            resp = self.client.post(INVOICES, self.body(line_items=line), format="json")
            self.assertEqual(resp.status_code, 400, qty)
            self.assertIn("quantity", self._first_line_error(resp.json()), qty)
        self.assertFalse(Invoice.objects.exists())
        msg = self._first_line_error(self.client.post(
            INVOICES, self.body(line_items=self._line("1.41")), format="json").json())["quantity"]
        self.assertEqual(msg, ["Quantity must be a whole number (1 or more)."])

    def test_draft_edit_needs_whole_quantity_old_data_untouched(self):
        from myapp.Models.Invoicing_models import InvoiceLineItem
        iid = self.client.post(INVOICES, self.body(), format="json").json()["id"]
        # an invoice saved before the rule, with a decimal quantity
        InvoiceLineItem.objects.filter(invoice_id=iid).update(quantity="1.41")
        got = self.client.get(f"{INVOICES}{iid}/").json()["line_items"][0]["quantity"]
        self.assertEqual(got, "1.41")                       # still shown as issued
        ok = self.client.patch(f"{INVOICES}{iid}/", {"notes": "x"}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)  # other edits still work
        bad = self.client.patch(f"{INVOICES}{iid}/", {"line_items": self._line("1.41")}, format="json")
        self.assertEqual(bad.status_code, 400)
        good = self.client.patch(f"{INVOICES}{iid}/", {"line_items": self._line(2)}, format="json")
        self.assertEqual(good.status_code, 200, good.content)
        self.assertEqual(good.json()["subtotal"], "24.00")

    # ── void ───────────────────────────────────────────────────────────
    def _void(self):
        iid = self.client.post(INVOICES, self.body(action="create"), format="json").json()["id"]
        Invoice.objects.filter(pk=iid).update(status="sent")   # issued → delete voids it
        token = Invoice.objects.get(pk=iid).share_token
        self.assertEqual(self.client.delete(f"{INVOICES}{iid}/").status_code, 204)
        self.assertEqual(Invoice.objects.get(pk=iid).status, "void")
        return iid, token

    def test_void_invoice_has_no_share_link_in_api(self):
        iid, _ = self._void()
        detail = self.client.get(f"{INVOICES}{iid}/").json()
        self.assertIsNone(detail["public_url"])
        self.assertIsNone(detail["share_token"])
        row = next(r for r in self.client.get(INVOICES).json()["results"] if r["id"] == iid)
        self.assertIsNone(row["public_url"])
        live = self.client.post(INVOICES, self.body(action="create"), format="json").json()
        self.assertTrue(live["public_url"])

    def test_void_invoice_cannot_be_sent_and_public_link_is_gone(self):
        iid, token = self._void()
        resp = self.client.post(f"{INVOICES}{iid}/send/")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["detail"], "A voided invoice can't be sent.")
        self.client.credentials()
        self.assertEqual(self.client.get(f"/api/v1/public-invoice/{token}/").status_code, 410)
