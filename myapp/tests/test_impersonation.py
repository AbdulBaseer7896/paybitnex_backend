"""Item #64: impersonation sessions are recorded and closed."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from myapp.Models.Audit_models import ImpersonationSession
from myapp.Models.Auth_models import UserRole

User = get_user_model()


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class ImpersonationSessionTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email="admin@example.com", password="Pass12345!",
            role=UserRole.ADMIN, full_name="Admin One",
        )
        self.customer = User.objects.create_user(
            email="customer@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, full_name="Cara Customer",
            is_active=True,
        )
        self.other_admin = User.objects.create_user(
            email="admin2@example.com", password="Pass12345!",
            role=UserRole.ADMIN,
        )

    def _as(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _impersonate(self, user=None, **extra):
        self._as(self.admin)
        url = reverse("auth-impersonate", args=[str((user or self.customer).pk)])
        return self.client.post(url, **extra)

    def test_start_creates_open_session_and_tags_tokens(self):
        # Behind our Nginx (peer = 127.0.0.1) the real client is the
        # right-most address; "203.0.113.7" was typed by the client.
        resp = self._impersonate(HTTP_X_FORWARDED_FOR="203.0.113.7, 198.51.100.20")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()

        session = ImpersonationSession.objects.get()
        self.assertEqual(data["impersonation_session"], str(session.pk))
        self.assertEqual(session.admin, self.admin)
        self.assertEqual(session.customer, self.customer)
        self.assertEqual(session.admin_email, "admin@example.com")
        self.assertEqual(session.customer_email, "customer@example.com")
        self.assertEqual(session.ip_address, "198.51.100.20")
        self.assertIsNone(session.ended_at)

        # Both tokens carry the session id and still belong to the customer.
        access = AccessToken(data["access"])
        refresh = RefreshToken(data["refresh"])
        self.assertEqual(access["imp_sid"], str(session.pk))
        self.assertEqual(refresh["imp_sid"], str(session.pk))
        self.assertEqual(access["imp_by"], str(self.admin.pk))
        self.assertEqual(str(access["user_id"]), str(self.customer.pk))

    def test_invalid_forwarded_ip_does_not_break_impersonation(self):
        resp = self._impersonate(HTTP_X_FORWARDED_FOR="not-an-ip")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(ImpersonationSession.objects.get().ip_address)

    def test_tag_survives_token_refresh(self):
        data = self._impersonate().json()
        self.client.credentials()
        resp = self.client.post(reverse("auth-refresh"),
                                {"refresh": data["refresh"]}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        session_id = str(ImpersonationSession.objects.get().pk)
        self.assertEqual(AccessToken(resp.json()["access"])["imp_sid"], session_id)
        self.assertEqual(RefreshToken(resp.json()["refresh"])["imp_sid"], session_id)

    def test_back_to_admin_closes_session_and_blacklists_token(self):
        data = self._impersonate().json()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access']}")
        resp = self.client.post(reverse("auth-logout"),
                                {"refresh": data["refresh"], "reason": "exit"},
                                format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        session = ImpersonationSession.objects.get()
        self.assertIsNotNone(session.ended_at)
        self.assertEqual(session.end_reason, ImpersonationSession.END_EXIT)

        # The impersonation refresh token can no longer be used.
        self.client.credentials()
        resp = self.client.post(reverse("auth-refresh"),
                                {"refresh": data["refresh"]}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_logout_closes_session_with_logout_reason(self):
        data = self._impersonate().json()
        self.client.credentials()
        self.client.post(reverse("auth-logout"),
                         {"refresh": data["refresh"], "reason": "anything"},
                         format="json")
        self.assertEqual(ImpersonationSession.objects.get().end_reason,
                         ImpersonationSession.END_LOGOUT)

    def test_closing_twice_keeps_first_end_time(self):
        data = self._impersonate().json()
        self.client.credentials()
        self.client.post(reverse("auth-logout"),
                         {"refresh": data["refresh"], "reason": "exit"}, format="json")
        first = ImpersonationSession.objects.get().ended_at
        self.client.post(reverse("auth-logout"),
                         {"refresh": data["refresh"], "reason": "logout"}, format="json")
        session = ImpersonationSession.objects.get()
        self.assertEqual(session.ended_at, first)
        self.assertEqual(session.end_reason, ImpersonationSession.END_EXIT)

    def test_normal_logout_creates_no_session(self):
        refresh = RefreshToken.for_user(self.customer)
        self.client.post(reverse("auth-logout"), {"refresh": str(refresh)},
                         format="json")
        self.assertFalse(ImpersonationSession.objects.exists())

    def test_rejected_impersonation_creates_no_session(self):
        # Another admin cannot be impersonated.
        resp = self._impersonate(user=self.other_admin)
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        # A customer cannot impersonate anyone.
        self._as(self.customer)
        resp = self.client.post(
            reverse("auth-impersonate", args=[str(self.admin.pk)]))
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(ImpersonationSession.objects.exists())

    # ── review fixes (PR #14) ─────────────────────────────────────
    def test_forwarded_header_ignored_without_trusted_proxy(self):
        # Request not coming through a trusted proxy: X-Forwarded-For is
        # not believed at all; the TCP peer address is recorded.
        self._impersonate(REMOTE_ADDR="198.51.100.9",
                          HTTP_X_FORWARDED_FOR="203.0.113.7")
        self.assertEqual(ImpersonationSession.objects.get().ip_address, "198.51.100.9")

    def _logout(self, access=None, **body):
        if access:
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        else:
            self.client.credentials()
        return self.client.post(reverse("auth-logout"), body, format="json")

    def test_logout_without_refresh_closes_session_via_access_token(self):
        data = self._impersonate().json()
        resp = self._logout(access=data["access"], reason="exit")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        session = ImpersonationSession.objects.get()
        self.assertIsNotNone(session.ended_at)
        self.assertEqual(session.end_reason, ImpersonationSession.END_EXIT)

    def test_logout_with_rotated_refresh_closes_session_via_access_token(self):
        data = self._impersonate().json()
        self.client.credentials()
        rotated = self.client.post(reverse("auth-refresh"),
                                   {"refresh": data["refresh"]}, format="json").json()
        # The old refresh token is now blacklisted (rotation).
        resp = self._logout(access=rotated["access"], refresh=data["refresh"])
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(ImpersonationSession.objects.get().ended_at)

    def test_access_claim_only_closes_own_session(self):
        self._impersonate()
        session = ImpersonationSession.objects.get()
        # A token for a different user carrying this session id.
        stranger = User.objects.create_user(
            email="stranger@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, is_active=True,
        )
        forged = RefreshToken.for_user(stranger).access_token
        forged["imp_sid"] = str(session.pk)
        self._logout(access=str(forged))
        session.refresh_from_db()
        self.assertIsNone(session.ended_at)

    def test_close_and_blacklist_are_saved_together(self):
        data = self._impersonate().json()
        with mock.patch.object(RefreshToken, "blacklist",
                               side_effect=RuntimeError("db down")):
            resp = self._logout(refresh=data["refresh"], reason="exit")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        # Blacklisting failed, so closing the session was rolled back too.
        self.assertIsNone(ImpersonationSession.objects.get().ended_at)

        # A retry with the same refresh token now does both.
        self._logout(refresh=data["refresh"], reason="exit")
        self.assertIsNotNone(ImpersonationSession.objects.get().ended_at)
        resp = self.client.post(reverse("auth-refresh"),
                                {"refresh": data["refresh"]}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)
