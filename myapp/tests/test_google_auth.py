from unittest.mock import patch
from django.urls import reverse
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase
from django.contrib.auth import get_user_model
from myapp.Models.Auth_models import UserRole
from myapp.Models.Profile_models import CustomerProfile
from myapp.Utils.google_auth import verify_google_token

User = get_user_model()


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class GoogleAuthTests(APITestCase):
    def setUp(self):
        self.url = reverse("auth-google")

    @patch("myapp.Views.Auth_views.verify_google_token")
    def test_new_user_signup_via_google_success(self, mock_verify):
        mock_verify.return_value = {
            "google_id": "google_1001",
            "email": "google_new@example.com",
            "email_verified": True,
            "name": "Google Newbie",
            "given_name": "Google",
            "family_name": "Newbie",
        }

        resp = self.client.post(self.url, {"token": "valid_google_token"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertIn("access", data)
        self.assertIn("refresh", data)
        self.assertIn("user", data)
        self.assertEqual(data.get("signin_method"), "google")
        self.assertEqual(data["user"].get("signin_method"), "google")
        self.assertEqual(data["user"]["email"], "google_new@example.com")
        self.assertEqual(data["user"]["full_name"], "Google Newbie")

        # Verify DB records
        user = User.objects.get(email="google_new@example.com")
        self.assertEqual(user.google_id, "google_1001")
        self.assertEqual(user.signin_method, "google")
        self.assertTrue(user.is_active)
        self.assertTrue(user.email_verified)
        self.assertFalse(user.has_usable_password())
        self.assertTrue(CustomerProfile.objects.filter(user=user).exists())

        # Verify onboarding-step endpoint returns name and signin_method
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access']}")
        onboarding_resp = self.client.get(reverse("auth-onboarding-step"))
        self.assertEqual(onboarding_resp.status_code, status.HTTP_200_OK)
        onboarding_data = onboarding_resp.json()
        self.assertEqual(onboarding_data.get("signin_method"), "google")
        self.assertEqual(onboarding_data["data"].get("full_name"), "Google Newbie")
        self.assertEqual(onboarding_data["data"].get("signin_method"), "google")

    @patch("myapp.Views.Auth_views.verify_google_token")
    def test_existing_google_user_login_success(self, mock_verify):
        user = User.objects.create(
            email="google_existing@example.com",
            full_name="Existing Google User",
            google_id="google_1002",
            role=UserRole.CUSTOMER,
            is_active=True,
            email_verified=True,
        )
        user.set_unusable_password()
        user.save()

        mock_verify.return_value = {
            "google_id": "google_1002",
            "email": "google_existing@example.com",
            "email_verified": True,
            "name": "Existing Google User",
        }

        resp = self.client.post(self.url, {"token": "valid_google_token"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertIn("access", data)
        self.assertEqual(data["user"]["id"], str(user.id))

    @patch("myapp.Views.Auth_views.verify_google_token")
    def test_password_user_conflict_returns_409(self, mock_verify):
        # User registered with email + password (no google_id)
        user = User.objects.create_user(
            email="password_user@example.com",
            password="StrongPassword123!",
            full_name="Password User",
            is_active=True,
        )

        mock_verify.return_value = {
            "google_id": "google_different_id",
            "email": "password_user@example.com",
            "email_verified": True,
            "name": "Password User",
        }

        resp = self.client.post(self.url, {"token": "valid_google_token"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT)
        data = resp.json()
        self.assertEqual(data.get("code"), "EMAIL_ALREADY_EXISTS")
        self.assertIn("registered using email and password", data.get("detail", ""))

    @patch("myapp.Views.Auth_views.verify_google_token")
    def test_inactive_account_returns_403(self, mock_verify):
        user = User.objects.create(
            email="inactive_google@example.com",
            full_name="Inactive User",
            google_id="google_inactive_id",
            role=UserRole.CUSTOMER,
            is_active=False,
            email_verified=True,
        )
        user.set_unusable_password()
        user.save()

        mock_verify.return_value = {
            "google_id": "google_inactive_id",
            "email": "inactive_google@example.com",
            "email_verified": True,
            "name": "Inactive User",
        }

        resp = self.client.post(self.url, {"token": "valid_google_token"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        data = resp.json()
        self.assertEqual(data.get("code"), "ACCOUNT_INACTIVE")
        self.assertIn("disabled", data.get("detail", "").lower())

    @patch("myapp.Views.Auth_views.verify_google_token")
    def test_invalid_google_token_returns_401(self, mock_verify):
        mock_verify.side_effect = ValueError("Invalid or expired Google token")

        resp = self.client.post(self.url, {"token": "bad_token"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)
        data = resp.json()
        self.assertEqual(data.get("code"), "GOOGLE_TOKEN_INVALID")

    @patch("myapp.Views.Auth_views.verify_google_token")
    def test_missing_email_in_google_data_returns_400(self, mock_verify):
        mock_verify.return_value = {
            "google_id": "google_no_email_id",
            "email": "",
            "name": "No Email",
        }

        resp = self.client.post(self.url, {"token": "token_without_email"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        data = resp.json()
        self.assertEqual(data.get("code"), "VALIDATION_ERROR")
        self.assertIn("missing scope: email", data.get("detail", ""))

    def test_empty_token_raises_validation_error(self):
        resp = self.client.post(self.url, {"token": ""}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_verify_google_token_empty_input(self):
        with self.assertRaises(ValueError):
            verify_google_token("")
