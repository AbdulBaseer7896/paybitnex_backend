"""Add Company / Add Client: required fields are enforced by the API."""
from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from myapp.Models.Auth_models import UserRole
from myapp.Models.Invoicing_models import Client, CustomerCompany
from myapp.Utils.features import set_user_features

User = get_user_model()
COMPANIES = "/api/v1/invoicing/companies/"
CLIENTS = "/api/v1/invoicing/clients/"

COMPANY = {
    "name": "Acme LLC", "email": "billing@acme.example", "phone": "+12025550100",
    "address_line1": "1 Main St", "city": "Austin", "state": "TX",
    "postal_code": "73301", "country": "US",
}
COMPANY_REQUIRED = ["name", "email", "phone", "address_line1", "city",
                    "state", "postal_code", "country"]
CLIENT = {"name": "Jane Buyer", "email": "jane@buyer.example",
          "phone": "+12025550111", "address": "9 Elm St, Dallas TX"}
CLIENT_REQUIRED = ["name", "email", "phone", "address"]


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class RequiredFieldsTests(APITestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            email="req@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, full_name="Req User",
            is_active=True, email_verified=True,
        )
        set_user_features(self.customer, {"invoicing": True})
        token = RefreshToken.for_user(self.customer).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    # ── company ──────────────────────────────────────────────────────
    def test_company_with_required_fields_only_is_created(self):
        resp = self.client.post(COMPANIES, COMPANY, format="json")
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.content)
        body = resp.json()
        for optional in ("website", "address_line2", "tax_id", "invoice_number_prefix"):
            self.assertEqual(body[optional], "")
        self.assertIsNone(body["logo_url"])
        self.assertIsNone(body["invoice_link_expiry_days"])

    def test_company_missing_each_required_field_is_rejected(self):
        for field in COMPANY_REQUIRED:
            data = {k: v for k, v in COMPANY.items() if k != field}
            resp = self.client.post(COMPANIES, data, format="json")
            self.assertEqual(resp.status_code, 400, field)
            self.assertIn(field, resp.json(), field)

    def test_company_blank_or_spaces_is_rejected(self):
        for field in COMPANY_REQUIRED:
            resp = self.client.post(COMPANIES, {**COMPANY, field: "   "}, format="json")
            self.assertEqual(resp.status_code, 400, field)
            self.assertIn(field, resp.json(), field)
        self.assertFalse(CustomerCompany.objects.filter(customer=self.customer).exists())

    def test_company_multipart_without_logo_works(self):
        resp = self.client.post(COMPANIES, COMPANY, format="multipart")
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.content)

    def test_company_patch_can_skip_fields_but_not_blank_them(self):
        cid = self.client.post(COMPANIES, COMPANY, format="json").json()["id"]
        ok = self.client.patch(f"{COMPANIES}{cid}/", {"website": "acme.example"}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        bad = self.client.patch(f"{COMPANIES}{cid}/", {"phone": ""}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("phone", bad.json())

    def test_old_company_with_blanks_must_be_completed_on_full_edit(self):
        old = CustomerCompany.objects.create(customer=self.customer, name="Old Co", is_primary=True)
        resp = self.client.put(f"{COMPANIES}{old.pk}/", {"name": "Old Co"}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("phone", resp.json())
        resp = self.client.put(f"{COMPANIES}{old.pk}/", {**COMPANY, "name": "Old Co"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        # still readable in the list
        self.assertEqual(self.client.get(COMPANIES).status_code, 200)

    # ── client ───────────────────────────────────────────────────────
    def test_client_without_company_name_is_created(self):
        resp = self.client.post(CLIENTS, CLIENT, format="json")
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.content)
        self.assertEqual(resp.json()["company_name"], "")
        self.assertEqual(resp.json()["notes"], "")

    def test_client_missing_or_blank_required_field_is_rejected(self):
        for field in CLIENT_REQUIRED:
            data = {k: v for k, v in CLIENT.items() if k != field}
            resp = self.client.post(CLIENTS, data, format="json")
            self.assertEqual(resp.status_code, 400, field)
            self.assertIn(field, resp.json(), field)
            resp = self.client.post(CLIENTS, {**CLIENT, field: " "}, format="json")
            self.assertEqual(resp.status_code, 400, field)
        self.assertFalse(Client.objects.filter(customer=self.customer).exists())

    def test_client_bad_email_is_rejected(self):
        resp = self.client.post(CLIENTS, {**CLIENT, "email": "not-an-email"}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("email", resp.json())

    def test_client_archive_patch_still_works(self):
        cid = self.client.post(CLIENTS, CLIENT, format="json").json()["id"]
        resp = self.client.patch(f"{CLIENTS}{cid}/", {"is_archived": True}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)


    def test_archived_client_can_be_restored_and_edited(self):
        cid = self.client.post(CLIENTS, CLIENT, format="json").json()["id"]
        self.assertEqual(self.client.delete(f"{CLIENTS}{cid}/").status_code, 204)
        # hidden from the default list, shown with include_archived
        self.assertNotIn(cid, [c["id"] for c in self._list(CLIENTS)])
        self.assertIn(cid, [c["id"] for c in self._list(CLIENTS + "?include_archived=true")])
        # detail, edit and restore work without the query param
        self.assertEqual(self.client.get(f"{CLIENTS}{cid}/").status_code, 200)
        resp = self.client.patch(f"{CLIENTS}{cid}/", {"phone": "+12025550199"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        resp = self.client.patch(f"{CLIENTS}{cid}/", {"is_archived": False}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn(cid, [c["id"] for c in self._list(CLIENTS)])

    def test_other_customers_archived_client_is_still_404(self):
        cid = self.client.post(CLIENTS, CLIENT, format="json").json()["id"]
        self.client.delete(f"{CLIENTS}{cid}/")
        other = User.objects.create_user(
            email="other@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, is_active=True, email_verified=True,
        )
        set_user_features(other, {"invoicing": True})
        token = RefreshToken.for_user(other).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        resp = self.client.patch(f"{CLIENTS}{cid}/", {"is_archived": False}, format="json")
        self.assertEqual(resp.status_code, 404)

    def _list(self, url):
        data = self.client.get(url).json()
        return data["results"] if isinstance(data, dict) else data
