"""Item #27: a customer can get a default company built from their profile."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from myapp.Models.Auth_models import UserRole
from myapp.Models.Invoicing_models import CustomerCompany
from myapp.Models.Profile_models import CustomerProfile
from myapp.Utils.features import set_user_features

User = get_user_model()
URL = "/api/v1/invoicing/companies/default/"

# Every field the API requires for a new company.
FULL_COMPANY = {
    "email": "ops@second.example", "phone": "+12025550100",
    "address_line1": "1 Main St", "city": "Austin", "state": "TX",
    "postal_code": "73301", "country": "US",
}


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class DefaultCompanyTests(APITestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            email="sara@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, full_name="Sara User", phone="+923001234567",
            is_active=True, email_verified=True,
        )
        set_user_features(self.customer, {"invoicing": True})
        self._as(self.customer)

    def _as(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_creates_primary_company_from_profile(self):
        CustomerProfile.objects.update_or_create(
            user=self.customer,
            defaults={"full_name": "Sara Traders", "phone": "+923009998887",
                      "address": "12 Mall Road\nLahore", "city": "Lahore"},
        )
        resp = self.client.post(URL)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.content)

        company = CustomerCompany.objects.get(customer=self.customer)
        self.assertTrue(company.is_primary)
        self.assertEqual(company.name, "Sara Traders")
        self.assertEqual(company.email, "sara@example.com")
        self.assertEqual(company.phone, "+923009998887")
        self.assertEqual(company.address_line1, "12 Mall Road, Lahore")
        self.assertEqual(company.city, "Lahore")
        self.assertEqual(resp.json()["id"], str(company.pk))

    def test_falls_back_to_user_details_without_profile(self):
        CustomerProfile.objects.filter(user=self.customer).delete()
        resp = self.client.post(URL)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.content)
        company = CustomerCompany.objects.get(customer=self.customer)
        self.assertEqual(company.name, "Sara User")
        self.assertEqual(company.phone, "+923001234567")

    def test_is_idempotent_and_returns_existing_primary(self):
        first = self.client.post(URL).json()
        again = self.client.post(URL)
        self.assertEqual(again.status_code, status.HTTP_200_OK)
        self.assertEqual(again.json()["id"], first["id"])
        self.assertEqual(CustomerCompany.objects.filter(customer=self.customer).count(), 1)

    def test_existing_company_is_not_replaced(self):
        mine = CustomerCompany.objects.create(
            customer=self.customer, name="Existing Co", is_primary=True,
        )
        resp = self.client.post(URL)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["id"], str(mine.pk))
        self.assertEqual(CustomerCompany.objects.filter(customer=self.customer).count(), 1)

    def test_customer_without_invoicing_feature_is_refused(self):
        set_user_features(self.customer, {"invoicing": False})
        resp = self.client.post(URL)
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(CustomerCompany.objects.exists())

    def test_admin_gets_403(self):
        admin = User.objects.create_user(
            email="boss@example.com", password="Pass12345!", role=UserRole.ADMIN,
        )
        self._as(admin)
        resp = self.client.post(URL)
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(CustomerCompany.objects.exists())

    # ── review fix (PR #14): one lock for every primary-company write ──
    def test_every_primary_write_takes_the_customer_lock(self):
        lock = "myapp.Views.Invoicing_views._lock_company_owner"
        base = "/api/v1/invoicing/companies/"
        with mock.patch(lock, wraps=lambda u: None) as m:
            self.client.post(URL)                                   # default
            first = CustomerCompany.objects.get(customer=self.customer)
            resp = self.client.post(base, {"name": "Second Co", **FULL_COMPANY}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.content)
            second = resp.json()["id"]
            self.client.patch(f"{base}{second}/", {"is_primary": True}, format="json")
            self.client.post(f"{base}{first.pk}/make-primary/")
            self.client.delete(f"{base}{first.pk}/")
        self.assertEqual(m.call_count, 5)

    def test_create_after_default_keeps_one_primary(self):
        self.client.post(URL)
        resp = self.client.post("/api/v1/invoicing/companies/",
                                {"name": "Second Co", **FULL_COMPANY}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.content)
        self.assertFalse(resp.json()["is_primary"])
        self.assertEqual(
            CustomerCompany.objects.filter(customer=self.customer, is_primary=True).count(), 1,
        )
