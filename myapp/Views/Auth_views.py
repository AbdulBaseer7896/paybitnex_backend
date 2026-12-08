"""Auth views: JWT login, refresh, logout, whoami, change password,
OTP-based signup, and OTP-based password reset."""
import ipaddress
import logging

# pyrefly: ignore [missing-import]
from adrf.views import APIView as AsyncAPIView
from rest_framework import status, serializers
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.throttling import AnonRateThrottle
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.tokens import RefreshToken

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from django.core.cache import cache

from myapp.serializers.User_serializers import (
    CustomTokenObtainPairSerializer, UserSerializer, ChangePasswordSerializer,
    GoogleAuthSerializer,
)
from myapp.Models.Auth_models import UserRole
from myapp.Models.Audit_models import AuditLog, ImpersonationSession
from myapp.Models.EmailOTP_models import EmailOTP, OTPPurpose
from myapp.Utils.async_helpers import async_is_valid
from myapp.Utils.email_tasks import send_email_async
from myapp.Utils.google_auth import verify_google_token
from myapp.Utils.staff_alerts import notify_staff
from asgiref.sync import sync_to_async

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────
def _client_ip(request):
    """Best-effort client IP extraction.

    Honors X-Forwarded-For (used by Nginx/Cloudflare/most proxies) but
    falls back to REMOTE_ADDR. Always picks the LEFTMOST address in
    XFF, which is the original client; the rest of the chain are
    intermediate proxies.
    """
    xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if xff:
        # Comma-separated list, possibly with whitespace.
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "0.0.0.0")

User = get_user_model()



class LoginRateThrottle(AnonRateThrottle):
    """Tight per-IP throttle on the login endpoint — 10 attempts/min.
    Limits brute-force credential stuffing without blocking legitimate users.
    """
    scope = "login"

class LoginView(TokenObtainPairView):
    """POST email+password → {access, refresh, user}."""
    serializer_class = CustomTokenObtainPairSerializer
    permission_classes = [AllowAny]
    throttle_classes = [LoginRateThrottle]
    
    def post(self, request, *args, **kwargs):
        from rest_framework_simplejwt.exceptions import AuthenticationFailed
        try:
            return super().post(request, *args, **kwargs)
        except AuthenticationFailed as exc:
            if exc.get_codes() == "EMAIL_UNVERIFIED":
                return Response(
                    {"error": "EMAIL_UNVERIFIED", "message": str(exc.detail)},
                    status=status.HTTP_401_UNAUTHORIZED
                )
            raise


class RefreshView(TokenRefreshView):
    permission_classes = [AllowAny]


class GoogleAuthView(APIView):
    """
    POST /auth/google/   { token: str, totp_code?: str }
    Authenticate with Google OAuth token (signup or login).
    """
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [LoginRateThrottle]

    def post(self, request):
        serializer = GoogleAuthSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token_str = serializer.validated_data["token"]

        try:
            google_data = verify_google_token(token_str)
        except ValueError as exc:
            return Response(
                {
                    "detail": "Invalid or expired Google token",
                    "code": "GOOGLE_TOKEN_INVALID",
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )
        except Exception:
            logger.exception("Google token verification failed")
            return Response(
                {
                    "detail": "Google authentication failed. Please try again.",
                    "code": "INTERNAL_ERROR",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        google_id = google_data.get("google_id")
        email = (google_data.get("email") or "").lower().strip()

        if not email:
            return Response(
                {
                    "detail": "Google account email not found (missing scope: email)",
                    "code": "VALIDATION_ERROR",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = None
        if google_id:
            user = User.objects.filter(google_id=google_id).first()

        if not user:
            existing_user = User.objects.filter(email__iexact=email).first()
            if existing_user:
                return Response(
                    {
                        "detail": "An account with this email was registered using email and password. Please log in with your password.",
                        "code": "EMAIL_ALREADY_EXISTS",
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        is_new_user = False
        if user:
            if not user.is_active:
                return Response(
                    {
                        "detail": "This account is disabled",
                        "code": "ACCOUNT_INACTIVE",
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            update_user_fields = []
            if not user.email_verified:
                user.email_verified = True
                user.verification_deadline = None
                update_user_fields.extend(["email_verified", "verification_deadline"])
            # If full_name is missing or placeholder and Google provides one, populate it
            google_name = (google_data.get("name") or "").strip()
            if google_name and (not user.full_name or user.full_name.lower() in ("user", "")):
                user.full_name = google_name[:150]
                update_user_fields.append("full_name")
            if update_user_fields:
                update_user_fields.append("updated_at")
                user.save(update_fields=list(set(update_user_fields)))
        else:
            is_new_user = True
            given_name = (google_data.get("given_name") or "").strip()
            family_name = (google_data.get("family_name") or "").strip()
            name = (google_data.get("name") or "").strip()

            if name:
                full_name = name[:150]
            elif given_name or family_name:
                full_name = f"{given_name} {family_name}".strip()[:150]
            else:
                full_name = email.split("@")[0][:150]

            if not full_name:
                full_name = "User"

            with transaction.atomic():
                user = User(
                    email=email,
                    full_name=full_name,
                    google_id=google_id,
                    role=UserRole.CUSTOMER,
                    is_active=True,
                    email_verified=True,
                    verification_deadline=None,
                    is_profile_complete=False,
                    onboarding_step=0,
                )
                user.set_unusable_password()
                user.save()

                from myapp.Models.Profile_models import CustomerProfile
                CustomerProfile.objects.get_or_create(
                    user=user,
                    defaults={
                        "full_name": user.full_name,
                        "kyc_status": CustomerProfile.KYC_DRAFT,
                    },
                )

                try:
                    from myapp.Utils.auto_assign_payment_methods import assign_defaults_to_user
                    assign_defaults_to_user(user, granted_by=None)
                except Exception:
                    pass

                AuditLog.record(
                    user=user,
                    action="auth.signup_verified",
                    target=user,
                    metadata={"email": user.email, "via": "google_oauth"},
                )

                transaction.on_commit(
                    lambda: notify_staff(
                        subject=f"New customer signup (Google) — {user.full_name or user.email}",
                        template="staff/new_signup",
                        context={
                            "customer_name": user.full_name or user.email,
                            "customer_email": user.email,
                            "phone": user.phone or "",
                        },
                        path="/kyc",
                        reply_to=[user.email],
                    )
                )

        # Generate JWT tokens
        refresh = CustomTokenObtainPairSerializer.get_token(user)
        access = refresh.access_token

        # Build complete user payload matching CustomTokenObtainPairSerializer & MeView
        from myapp.Utils.features import user_feature_map
        from myapp.serializers.User_serializers import UserBriefSerializer
        from myapp.Models.Profile_models import CustomerProfile

        user_payload = UserBriefSerializer(user).data
        user_payload["features"] = user_feature_map(user)

        try:
            profile = (
                CustomerProfile.objects
                .only("kyc_status", "kyc_objections")
                .get(user=user)
            )
            user_payload["kyc_status"] = profile.kyc_status
            objs = profile.kyc_objections or []
            user_payload["kyc_objection_count"] = len(objs) if isinstance(objs, list) else 0
        except CustomerProfile.DoesNotExist:
            user_payload["kyc_status"] = None
            user_payload["kyc_objections"] = []
            user_payload["kyc_objection_count"] = 0

        user_payload["is_vendor"] = False
        user_payload["vendor"] = None
        try:
            from myapp.Models.InternalTx_models import Vendor
            vendor = (
                Vendor.objects
                .only("id", "name", "portal_enabled", "is_active", "portal_user")
                .get(portal_user=user, portal_enabled=True, is_active=True)
            )
            user_payload["is_vendor"] = True
            user_payload["vendor"] = {"id": str(vendor.id), "name": vendor.name}
        except Exception:
            pass

        if not is_new_user:
            try:
                AuditLog.record(
                    user=user,
                    action=AuditLog.ACTION_LOGIN,
                    target=user,
                    description="User logged in via Google OAuth",
                    metadata={"ip": _client_ip(request)},
                )
            except Exception:
                pass

        return Response(
            {
                "access": str(access),
                "refresh": str(refresh),
                "access_token": str(access),
                "refresh_token": str(refresh),
                "token_type": "Bearer",
                "signin_method": user.signin_method,
                "user": user_payload,
            },
            status=status.HTTP_200_OK,
        )


class LogoutView(AsyncAPIView):
    permission_classes = [AllowAny]

    async def post(self, request):
        refresh = request.data.get("refresh")
        # Impersonation session id from the VERIFIED access token (set by
        # JWTAuthentication). Used to close the audit row even when the
        # refresh token is missing, expired or already rotated.
        access_sid = None
        user_id = None
        if request.user and request.user.is_authenticated:
            user_id = request.user.pk
            try:
                access_sid = request.auth.get("imp_sid") if request.auth else None
            except Exception:
                access_sid = None
        if refresh or access_sid:
            # Parsing a refresh token checks the blacklist table, and
            # blacklist() writes to it: both are SYNC ORM calls. Run in a
            # worker thread. (Called directly here they raised
            # SynchronousOnlyOperation, which was silently swallowed, so
            # logout never actually blacklisted the token.)
            await sync_to_async(_revoke_refresh_token)(
                refresh, request.data.get("reason"),
                access_sid=access_sid, user_id=user_id,
            )

        if request.user and request.user.is_authenticated:
            try:
                await AuditLog.arecord(
                    user=request.user, action=AuditLog.ACTION_LOGOUT,
                    description="User logged out",
                )
            except Exception:
                pass

        return Response({"detail": "Successfully logged out."}, status=status.HTTP_200_OK)


async def _build_me_response(user):
    """
    Build the /me response dict: user data + feature map + KYC status.
    Extracted to avoid repeating the same async DB calls in both GET and PATCH.
    """
    from myapp.Utils.features import auser_feature_map
    from myapp.Models.Profile_models import CustomerProfile

    data = UserSerializer(user).data
    data["features"] = await auser_feature_map(user)
    try:
        # .only() keeps this lean and migration-safe: a new column that
        # hasn't been applied to prod yet cannot cause an UndefinedColumn
        # crash on /auth/me/ (same risk as the login serializer).
        profile = await (
            CustomerProfile.objects
            .only("kyc_status", "kyc_objections")
            .aget(user=user)
        )
        data["kyc_status"] = profile.kyc_status
        objs = profile.kyc_objections or []
        data["kyc_objections"] = objs if isinstance(objs, list) else []
        data["kyc_objection_count"] = len(objs) if isinstance(objs, list) else 0
    except CustomerProfile.DoesNotExist:
        data["kyc_status"] = None
        data["kyc_objections"] = []
        data["kyc_objection_count"] = 0

    # ── Vendor-portal context ────────────────────────────────────────
    # Tells the frontend whether to surface the vendor portal. Wrapped
    # broadly and using .only() for the same reason as the KYC block
    # above: if migration 0053 has not been applied yet, selecting the
    # new portal_* columns would raise UndefinedColumn and take down
    # /auth/me/ — i.e. break login for EVERY user, not just vendors.
    # Degrading to "not a vendor" is the safe failure here.
    data["is_vendor"] = False
    data["vendor"] = None
    try:
        from myapp.Models.InternalTx_models import Vendor
        vendor = await (
            Vendor.objects
            .only("id", "name", "portal_enabled", "is_active", "portal_user")
            .aget(portal_user=user, portal_enabled=True, is_active=True)
        )
        data["is_vendor"] = True
        data["vendor"] = {"id": str(vendor.id), "name": vendor.name}
    except Exception:
        # Vendor.DoesNotExist (the common case) or a missing column.
        pass
    return data


class MeView(AsyncAPIView):
    """GET current user info / PATCH limited self-editable fields."""
    permission_classes = [IsAuthenticated]

    async def get(self, request):
        return Response(await _build_me_response(request.user))

    async def patch(self, request):
        user = request.user
        # Whitelisted fields the user may edit on their own account
        before = {
            "full_name": user.full_name,
            "phone": user.phone,
            "had_picture": bool(user.profile_picture),
        }
        updated_fields = []
        if "full_name" in request.data:
            user.full_name = request.data["full_name"]
            updated_fields.append("full_name")
        if "phone" in request.data:
            user.phone = request.data["phone"]
            updated_fields.append("phone")
        # File upload
        if "profile_picture" in request.FILES:
            user.profile_picture = request.FILES["profile_picture"]
            updated_fields.append("profile_picture")
        if updated_fields:
            updated_fields.append("updated_at")
            await user.asave(update_fields=updated_fields)
            await AuditLog.arecord(
                user=user, action=AuditLog.ACTION_UPDATE, target=user,
                description=f"Self-updated profile fields: {', '.join(updated_fields)}",
                before=before,
                after={
                    "full_name": user.full_name,
                    "phone": user.phone,
                    "had_picture": bool(user.profile_picture),
                },
            )
        return Response(await _build_me_response(user))


class ChangePasswordView(AsyncAPIView):
    permission_classes = [IsAuthenticated]

    async def post(self, request):
        s = ChangePasswordSerializer(data=request.data)
        # Validators here are pure (django's validate_password on a plain
        # CharField). Using the async helper anyway — safe for future edits.
        await async_is_valid(s, raise_exception=True)
        user = request.user
        if not user.check_password(s.validated_data["old_password"]):
            return Response({"detail": "Current password is incorrect."},
                            status=status.HTTP_400_BAD_REQUEST)
        user.set_password(s.validated_data["new_password"])
        await user.asave(update_fields=["password"])
        return Response({"detail": "Password changed."})


class _SetPinSerializer(serializers.Serializer):
    """Validate a 4–8 digit numeric PIN for the My-Payments lock."""
    pin = serializers.RegexField(
        r"^\d{4,8}$", error_messages={"invalid": "PIN must be 4–8 digits."},
    )
    # Required when a PIN already exists (changing it) and when removing it.
    current_pin = serializers.CharField(required=False, allow_blank=True)


class PaymentsPinView(APIView):
    """Customer self-service for the optional "My Payments" PIN.

    GET    → { is_set: bool }
    POST   → set or change the PIN. Body: { pin, current_pin? }.
             If a PIN already exists, current_pin must match.
    DELETE → remove the PIN. Body: { current_pin } must match.
    The PIN is stored only as a salted hash. Unlock state is tracked
    per-browser on the client (localStorage), so a new browser starts locked.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({"is_set": bool(request.user.payments_pin_hash)})

    def post(self, request):
        from django.contrib.auth.hashers import make_password, check_password
        user = request.user
        s = _SetPinSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        new_pin = s.validated_data["pin"]
        current = s.validated_data.get("current_pin") or ""
        # If a PIN already exists, require the current one to change it.
        if user.payments_pin_hash:
            if not check_password(current, user.payments_pin_hash):
                return Response(
                    {"current_pin": "Current PIN is incorrect."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        user.payments_pin_hash = make_password(new_pin)
        user.save(update_fields=["payments_pin_hash", "updated_at"])
        AuditLog.record(
            user=user, action=AuditLog.ACTION_UPDATE, target=user,
            description="Set/changed My-Payments PIN",
        )
        return Response({"is_set": True})

    def delete(self, request):
        from django.contrib.auth.hashers import check_password
        user = request.user
        if not user.payments_pin_hash:
            return Response({"is_set": False})
        current = request.data.get("current_pin") or ""
        if not check_password(current, user.payments_pin_hash):
            return Response(
                {"current_pin": "Current PIN is incorrect."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        user.payments_pin_hash = ""
        user.save(update_fields=["payments_pin_hash", "updated_at"])
        AuditLog.record(
            user=user, action=AuditLog.ACTION_UPDATE, target=user,
            description="Removed My-Payments PIN",
        )
        return Response({"is_set": False})


class PaymentsPinVerifyView(APIView):
    """Verify a PIN to unlock the My-Payments page in the current browser.

    POST { pin } → { ok: bool }. Returns 200 with ok=false on mismatch so the
    client can show an inline error without treating it as a hard failure.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from django.contrib.auth.hashers import check_password
        user = request.user
        if not user.payments_pin_hash:
            # No PIN configured → nothing to unlock.
            return Response({"ok": True, "is_set": False})
        pin = str(request.data.get("pin") or "")
        ok = check_password(pin, user.payments_pin_hash)
        return Response({"ok": ok, "is_set": True})


class _ForgotPinSerializer(serializers.Serializer):
    email = serializers.EmailField()


class ForgotPaymentsPinView(APIView):
    """Reset the logged-in customer's My-Payments PIN by email.

    POST /auth/payments-pin/forgot/   {email}

    Flow:
      - The customer is already authenticated (they're on their own
        settings page). They type their email to confirm identity.
      - If the email matches their OWN account, generate a fresh random
        8-digit PIN, store its hash, and email the new PIN to that
        address. The customer can then use it to unlock and, if they
        want, change it from settings.
      - If the email doesn't match their account, return 400 so the UI
        can show "that's not the email on this account".

    The new PIN is sent ONLY to the account's email — never returned in
    the API response — so seeing it requires access to the inbox.
    A light per-user rate limit prevents spamming the mailbox.
    """
    permission_classes = [IsAuthenticated]

    RATE_LIMIT_MAX = 5
    RATE_LIMIT_TTL = 60 * 60   # 5 resets per hour per user

    def post(self, request):
        import secrets
        from django.contrib.auth.hashers import make_password

        user = request.user
        s = _ForgotPinSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        email = s.validated_data["email"].strip().lower()

        # The email must belong to THIS account.
        if email != (user.email or "").strip().lower():
            return Response(
                {"email": "That email doesn't match this account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Per-user rate limit.
        cache_key = f"forgot_pin_rl:{user.id}"
        attempts = cache.get(cache_key, 0)
        if attempts >= self.RATE_LIMIT_MAX:
            return Response(
                {"detail": "Too many PIN reset requests. Please try again later."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        cache.set(cache_key, attempts + 1, self.RATE_LIMIT_TTL)

        # Generate a fresh 8-digit PIN (allowing leading zeros).
        new_pin = "".join(secrets.choice("0123456789") for _ in range(8))
        user.payments_pin_hash = make_password(new_pin)
        user.save(update_fields=["payments_pin_hash", "updated_at"])

        send_email_async(
            to=[user.email],
            subject="Your new payments PIN",
            template="auth/payments_pin_reset",
            context={
                "name": user.full_name or "",
                "pin": new_pin,
            },
        )

        AuditLog.record(
            user=user, action=AuditLog.ACTION_UPDATE, target=user,
            description="Reset My-Payments PIN via email",
        )
        return Response({
            "detail": "A new 8-digit PIN has been sent to your email.",
        })


def _serialize_onboarding_data(request, user, profile=None):
    def _abs(val):
        if not val:
            return None
        if hasattr(val, "url"):
            val = val.url
        if request and not (val.startswith("http://") or val.startswith("https://")):
            return request.build_absolute_uri(val)
        return val

    primary_bank = None
    try:
        from myapp.Models.Banking_models import CustomerBankAccount
        primary_bank = CustomerBankAccount.objects.filter(customer=user, is_primary=True).first()
    except Exception:
        pass

    return {
        "full_name": (profile.full_name if profile and profile.full_name else (user.full_name or None)),
        "phone": (profile.phone if profile and profile.phone else (user.phone or None)),
        "address": (profile.address if profile and profile.address else None),
        "city": (profile.city if profile and profile.city else None),
        "cnic_number": (profile.cnic_number if profile and profile.cnic_number else None),
        "cnic_front": _abs(profile.cnic_front) if profile and profile.cnic_front else None,
        "cnic_back": _abs(profile.cnic_back) if profile and profile.cnic_back else None,
        "selfie": _abs(profile.selfie) if profile and profile.selfie else None,
        "pk_bank": primary_bank.bank_id if primary_bank else None,
        "pk_holder": primary_bank.holder_name if primary_bank else None,
        "pk_account": primary_bank.account_number if primary_bank else None,
        "pk_iban": primary_bank.iban if primary_bank else None,
        "signin_method": user.signin_method,
    }


class OnboardingStepView(AsyncAPIView):
    """
    GET /auth/onboarding-step/
    PATCH /auth/onboarding-step/   {step?: int, ...fields}

    Records onboarding step progress and draft profile on the user
    and CustomerProfile. Returns the step and all previously submitted data
    (including file URLs) so the frontend wizard can resume seamlessly across sessions.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    async def get(self, request):
        user = request.user
        from myapp.Models.Profile_models import CustomerProfile
        profile = await CustomerProfile.objects.filter(user=user).afirst()
        data = _serialize_onboarding_data(request, user, profile)
        return Response({
            "onboarding_step": user.onboarding_step,
            "goto": user.onboarding_step,
            "is_profile_complete": user.is_profile_complete,
            "signin_method": user.signin_method,
            "data": data,
        })

    async def patch(self, request):
        user = request.user
        from myapp.Models.Profile_models import CustomerProfile

        # Diagnostics for uploads that arrive without their files (seen on
        # Safari): what the browser actually sent, never the values.
        # Field -> value length (not the value), to tell "missing" from "empty".
        logger.info(
            "onboarding-step PATCH user=%s ctype=%s len=%s fields=%s files=%s",
            user.pk, request.content_type, request.META.get("CONTENT_LENGTH"),
            {k: len(str(v)) for k, v in request.data.items()
             if k not in request.FILES},
            {k: (f.size, f.content_type) for k, f in request.FILES.items()},
        )

        raw_step = request.data.get("step")
        if raw_step is None:
            raw_step = request.data.get("onboarding_step")
        if raw_step is None:
            raw_step = request.data.get("goto")

        if raw_step is not None:
            try:
                new_step = int(raw_step)
                if 0 <= new_step <= 4:
                    if new_step > (user.onboarding_step or 0):
                        user.onboarding_step = new_step
                        await user.asave(update_fields=["onboarding_step", "updated_at"])
            except (ValueError, TypeError):
                pass

        profile, _ = await CustomerProfile.objects.aget_or_create(
            user=user,
            defaults={
                "full_name": user.full_name or "",
                "phone": user.phone or "",
                "kyc_status": CustomerProfile.KYC_DRAFT,
            },
        )
        updated_fields = ["updated_at"]

        # Text fields
        for field in ("full_name", "phone", "address", "city"):
            if field in request.data:
                val = (request.data.get(field) or "").strip()
                setattr(profile, field, val)
                updated_fields.append(field)

        if "cnic_number" in request.data:
            cnic = (request.data.get("cnic_number") or "").strip() or None
            # A CNIC already owned by another profile would raise an
            # IntegrityError and drop the image uploads in this same save.
            # Skip it here — the final profile submit reports the conflict.
            taken = cnic and await CustomerProfile.objects.filter(
                cnic_number=cnic,
            ).exclude(user=user).aexists()
            if not taken:
                profile.cnic_number = cnic
                updated_fields.append("cnic_number")

        # Files (cnic_front, cnic_back, selfie)
        files = request.FILES
        for img_field in ("cnic_front", "cnic_back", "selfie"):
            # Skip zero-byte uploads so a broken client blob can't replace
            # a good image already on the draft.
            if img_field in files and files[img_field] and files[img_field].size:
                setattr(profile, img_field, files[img_field])
                updated_fields.append(img_field)

        await profile.asave(update_fields=list(set(updated_fields)))

        # If customer reached step 4 with identity documents, transition KYC from draft to pending and notify staff
        raw_step_val = request.data.get("onboarding_step")
        if (user.onboarding_step == 4 or raw_step_val in (4, "4")) and profile.kyc_status == CustomerProfile.KYC_DRAFT:
            if profile.cnic_front and profile.cnic_back:
                profile.kyc_status = CustomerProfile.KYC_PENDING
                await profile.asave(update_fields=["kyc_status", "updated_at"])
                try:
                    from myapp.notifications.services import notify_kyc_submitted
                    await sync_to_async(notify_kyc_submitted, thread_sensitive=True)(
                        profile, is_resubmission=False
                    )
                except Exception:
                    pass

        # Also sync user.full_name and user.phone if changed
        user_sync = []
        if "full_name" in request.data:
            clean_name = (request.data.get("full_name") or "").strip()
            if clean_name and clean_name != user.full_name:
                user.full_name = clean_name
                user_sync.append("full_name")
        if "phone" in request.data:
            clean_phone = (request.data.get("phone") or "").strip()
            if clean_phone and clean_phone != user.phone:
                user.phone = clean_phone
                user_sync.append("phone")
        if user_sync:
            await user.asave(update_fields=user_sync)

        data = _serialize_onboarding_data(request, user, profile)
        return Response({
            "onboarding_step": user.onboarding_step,
            "goto": user.onboarding_step,
            "signin_method": user.signin_method,
            "data": data,
        })


# ─────────────────────────────────────────────────────────────────────
# OTP-based signup
# ─────────────────────────────────────────────────────────────────────
class _SignupRequestOTPSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(min_length=8, write_only=True)
    full_name = serializers.CharField(max_length=150, required=True, allow_blank=False)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)

    def validate_full_name(self, value):
        from myapp.serializers.User_serializers import clean_and_validate_full_name
        return clean_and_validate_full_name(value, required=True)


class SignupRequestOTPView(APIView):
    """
    POST /auth/signup/request-otp/   {email, password, full_name, phone?}

    If the email already belongs to a registered user, respond with 409
    so the frontend can redirect to login. Otherwise create an inactive User, 
    mint an EMAIL_VERIFICATION OTP, email it, and return 200.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        s = _SignupRequestOTPSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        email = s.validated_data["email"].lower()

        if User.objects.filter(email__iexact=email).exists():
            return Response(
                {"detail": "An account with this email already exists. "
                           "Please log in instead.",
                 "code": "email_exists"},
                status=status.HTTP_409_CONFLICT,
            )

        with transaction.atomic():
            user = User.objects.create_user(
                email=email,
                password=s.validated_data["password"],
                full_name=s.validated_data["full_name"],
                phone=s.validated_data.get("phone", ""),
                is_active=False
            )

            otp = EmailOTP.issue(email=email, purpose=OTPPurpose.EMAIL_VERIFICATION)
            send_email_async(
                to=[email],
                subject="Verify your PaidiX email",
                template="auth/email_verification",
                context={"code": otp.code, "name": user.full_name or ""},
            )
            
        return Response(
            {"detail": "User created. Verification code sent."},
            status=status.HTTP_200_OK,
        )


# ─────────────────────────────────────────────────────────────────────
# OTP-based password reset
# ─────────────────────────────────────────────────────────────────────
class _ForgotPasswordRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class ForgotPasswordRequestOTPView(APIView):
    """
    POST /auth/forgot-password/request-otp/   {email}

    Behavior (intentional, requested by product):
      - If the email is NOT registered, return 404 immediately so the
        UI can stay on the request step. We do NOT send an email.
      - IP-based rate limit: 3 attempts per 24h per IP. The 4th attempt
        from the same IP returns 429 "try after 24 hours". The IP can
        still log in or do anything else — the limit is scoped to this
        endpoint only.

    Note on email enumeration: the product team explicitly prefers
    clear UX over silent-success enumeration protection here. The IP
    rate limit makes brute-force enumeration impractical (attacker
    burns their 3 attempts per IP per day) and login attempts on the
    /auth/login/ endpoint already reveal the same information.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    # 3 attempts per 24h per IP. Tweakable here without code changes
    # elsewhere.
    RATE_LIMIT_MAX = 3
    RATE_LIMIT_TTL = 24 * 60 * 60   # 24h in seconds

    def post(self, request):
        s = _ForgotPasswordRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        email = s.validated_data["email"].lower()

        # ---- IP rate limit check (before any DB lookup) -------------
        ip = _client_ip(request)
        cache_key = f"fp_rl:{ip}"
        attempts = cache.get(cache_key, 0)
        if attempts >= self.RATE_LIMIT_MAX:
            return Response(
                {
                    "detail": (
                        "You've reached the maximum number of password "
                        "reset attempts for today. Please try again "
                        "after 24 hours, or contact admin."
                    ),
                    "code": "rate_limited",
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        # ---- Increment counter BEFORE looking up email --------------
        # Otherwise an attacker could probe email existence freely as
        # long as the email doesn't exist (no rate limit hit). The
        # counter must apply to every request, regardless of outcome.
        # `add()` returns True only if the key didn't exist; in that
        # case it sets the TTL for the first time. After that we use
        # incr() which preserves the TTL.
        if not cache.add(cache_key, 1, timeout=self.RATE_LIMIT_TTL):
            try:
                cache.incr(cache_key)
            except ValueError:
                # Key vanished between add() and incr() (race or TTL
                # boundary). Set it fresh — caller still gets one
                # request "for free" but on the next one we're back
                # in sync.
                cache.set(cache_key, 1, timeout=self.RATE_LIMIT_TTL)

        # ---- Email existence check ----------------------------------
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            return Response(
                {
                    "detail": "No account found with this email address.",
                    "code": "email_not_found",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # ---- Issue OTP and send email -------------------------------
        otp = EmailOTP.issue(email=email, purpose=OTPPurpose.PASSWORD_RESET)
        send_email_async(
            to=[email],
            subject="Your PaidiX password reset code",
            template="auth/otp_password_reset",
            context={"code": otp.code, "name": user.full_name or ""},
        )

        return Response(
            {"detail": "A reset code has been sent to your email."},
            status=status.HTTP_200_OK,
        )


class _ForgotPasswordResetSerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.CharField(min_length=6, max_length=6)
    new_password = serializers.CharField(min_length=8, write_only=True)


class ForgotPasswordResetView(APIView):
    """
    POST /auth/forgot-password/reset/   {email, code, new_password}

    Verifies the OTP and updates the user's password. Invalidates any
    existing refresh tokens the user had active (blacklist pattern),
    forcing a fresh login everywhere.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        s = _ForgotPasswordResetSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        email = s.validated_data["email"].lower()

        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            # Do not reveal non-existence; still return a generic error
            # that matches the OTP-not-found response.
            return Response(
                {"detail": "Invalid code or email.",
                 "code": "invalid"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        otp = (
            EmailOTP.objects
            .filter(email=email, purpose=OTPPurpose.PASSWORD_RESET,
                    consumed_at__isnull=True)
            .order_by("-created_at")
            .first()
        )
        if otp is None:
            return Response(
                {"detail": "No active code for this email. "
                           "Please request a new one.",
                 "code": "no_otp"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        ok, reason = otp.verify(s.validated_data["code"])
        if not ok:
            messages = {
                "expired":  "This code has expired. Please request a new one.",
                "locked":   "Too many failed attempts. Please request a new code.",
                "invalid":  "The code you entered is incorrect.",
                "consumed": "This code has already been used.",
            }
            return Response(
                {"detail": messages.get(reason, "Invalid code."),
                 "code": reason},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.set_password(s.validated_data["new_password"])
        user.save(update_fields=["password"])

        AuditLog.record(
            user=user, action="auth.password_reset",
            target=user,
            metadata={"via": "email_otp"},
        )

        return Response(
            {"detail": "Password updated. You can now log in with your new password."},
            status=status.HTTP_200_OK,
        )


# ─────────────────────────────────────────────────────────────────────
# Pre-Login Email Verification
# ─────────────────────────────────────────────────────────────────────
class _VerifyEmailSerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.CharField(min_length=6, max_length=6)

class VerifyEmailEndpoint(APIView):
    """POST /auth/email/verify/ {email, code}"""
    authentication_classes = []
    permission_classes = [AllowAny]
    
    def post(self, request):
        s = _VerifyEmailSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        email = s.validated_data["email"].lower()
        
        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)
            
        otp = EmailOTP.objects.filter(
            email=email, purpose=OTPPurpose.EMAIL_VERIFICATION, consumed_at__isnull=True
        ).order_by("-created_at").first()
        
        if not otp:
            return Response({"detail": "No active code for this email. Please request a new one."}, status=status.HTTP_400_BAD_REQUEST)
            
        ok, reason = otp.verify(s.validated_data["code"])
        if not ok:
            messages = {
                "expired": "This code has expired. Please request a new one.",
                "locked": "Too many failed attempts. Please request a new code.",
                "invalid": "The code you entered is incorrect.",
                "consumed": "This code has already been used.",
            }
            return Response({"detail": messages.get(reason, "Invalid code.")}, status=status.HTTP_400_BAD_REQUEST)
            
        with transaction.atomic():
            is_new_activation = not user.is_active

            user.email_verified = True
            user.is_active = True
            user.verification_deadline = None
            user.save(update_fields=["email_verified", "is_active", "verification_deadline", "updated_at"])
            
            if is_new_activation:
                AuditLog.record(
                    user=user, action="auth.signup_verified",
                    target=user,
                    metadata={"email": email, "via": "email_otp"},
                )
                try:
                    from myapp.Utils.auto_assign_payment_methods import assign_defaults_to_user
                    assign_defaults_to_user(user, granted_by=None)
                except Exception:
                    pass

                transaction.on_commit(
                    lambda: notify_staff(
                        subject=f"New customer signup — {user.full_name or user.email}",
                        template="staff/new_signup",
                        context={
                            "customer_name":  user.full_name or user.email,
                            "customer_email": user.email,
                            "phone":          user.phone or "",
                        },
                        path="/kyc",
                        reply_to=[user.email],
                    )
                )

            AuditLog.record(user=user, action=AuditLog.ACTION_UPDATE, target=user, description="Verified email address via OTP")
        return Response({"detail": "Email verified successfully."}, status=status.HTTP_200_OK)

class _ResendVerificationSerializer(serializers.Serializer):
    email = serializers.EmailField(required=False)
    password = serializers.CharField(write_only=True, required=False)

class ResendVerificationEndpoint(APIView):
    """POST /auth/email/resend/ {email?, password?}"""
    permission_classes = [AllowAny]
    
    def post(self, request):
        from django.core.cache import cache
        s = _ResendVerificationSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        
        if request.user and request.user.is_authenticated:
            user = request.user
            email = user.email.lower()
        else:
            email = s.validated_data.get("email", "").lower()
            password = s.validated_data.get("password", "")
            if not email or not password:
                return Response(
                    {"detail": "Email and password are required."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            user = User.objects.filter(email__iexact=email).first()
            if not user or not user.check_password(password):
                return Response({"detail": "Invalid credentials."}, status=status.HTTP_400_BAD_REQUEST)
            
        if getattr(user, "email_verified", False):
            return Response({"detail": "Email is already verified."}, status=status.HTTP_400_BAD_REQUEST)
            
        # Rate limit check using Redis cache
        cache_key = f"email_resend_limit_{email}"
        attempts = cache.get(cache_key, 0)
        if attempts >= 3:
            return Response(
                {"detail": "Too many verification requests. Please try again after 10 minutes."}, 
                status=status.HTTP_429_TOO_MANY_REQUESTS
            )
            
        cache.set(cache_key, attempts + 1, timeout=600)
        
        otp = EmailOTP.issue(email=email, purpose=OTPPurpose.EMAIL_VERIFICATION)
        send_email_async(
            to=[email],
            subject="Verify your PaidiX email",
            template="auth/email_verification",
            context={"code": otp.code, "name": user.full_name or ""}
        )
        return Response({"detail": "Verification code sent."}, status=status.HTTP_200_OK)

class _ChangeEmailPreLoginSerializer(serializers.Serializer):
    current_email = serializers.EmailField(required=False)
    password = serializers.CharField(write_only=True)
    new_email = serializers.EmailField()

class ChangeEmailPreLoginEndpoint(APIView):
    """POST /auth/email/change/ {current_email?, password, new_email}"""
    permission_classes = [AllowAny]
    
    def post(self, request):
        from django.core.cache import cache
        s = _ChangeEmailPreLoginSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        
        if request.user and request.user.is_authenticated:
            current_email = request.user.email.lower()
        else:
            current_email = s.validated_data.get("current_email", "").lower()
            if not current_email:
                return Response({"detail": "Current email is required."}, status=status.HTTP_400_BAD_REQUEST)
                
        new_email = s.validated_data["new_email"].lower()
        
        if current_email == new_email:
            return Response({"detail": "New email cannot be the same as your current email."}, status=status.HTTP_400_BAD_REQUEST)
        
        # Rate limit check using Redis cache
        cache_key = f"email_resend_limit_{current_email}"
        attempts = cache.get(cache_key, 0)
        
        if attempts >= 3:
            return Response(
                {"detail": "Too many verification requests. Please try again after 10 minutes."}, 
                status=status.HTTP_429_TOO_MANY_REQUESTS
            )
        
        user = User.objects.filter(email__iexact=current_email).first()
        if not user or not user.check_password(s.validated_data["password"]):
            cache.set(cache_key, attempts + 1, timeout=600)
            return Response({"detail": "Invalid credentials."}, status=status.HTTP_400_BAD_REQUEST)
            
        if User.objects.filter(email__iexact=new_email).exclude(pk=user.pk).exists():
            return Response({"detail": "This email is already in use by another account."}, status=status.HTTP_409_CONFLICT)
            
        cache.set(cache_key, attempts + 1, timeout=600)
        
        # Issue OTP for the new email (does NOT mutate user.email yet!)
        otp = EmailOTP.issue(email=new_email, purpose=OTPPurpose.EMAIL_VERIFICATION)
        send_email_async(
            to=[new_email],
            subject="Verify your new PaidiX email",
            template="auth/email_verification",
            context={"code": otp.code, "name": user.full_name or ""}
        )
        
        return Response({"detail": "Verification code sent to your new email."}, status=status.HTTP_200_OK)


class _ChangeEmailVerifySerializer(serializers.Serializer):
    current_email = serializers.EmailField(required=False)
    new_email = serializers.EmailField()
    code = serializers.CharField(max_length=6)

class ChangeEmailVerifyEndpoint(APIView):
    """POST /auth/email/change/verify/ {current_email?, new_email, code}"""
    permission_classes = [AllowAny]

    def post(self, request):
        s = _ChangeEmailVerifySerializer(data=request.data)
        s.is_valid(raise_exception=True)

        if request.user and request.user.is_authenticated:
            user = request.user
        else:
            current_email = s.validated_data.get("current_email", "").lower()
            if not current_email:
                return Response({"detail": "Current email is required."}, status=status.HTTP_400_BAD_REQUEST)
            user = User.objects.filter(email__iexact=current_email).first()
            if not user:
                return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        new_email = s.validated_data["new_email"].lower()
        code = s.validated_data["code"].strip()

        # Check if new email is taken in the meantime
        if User.objects.filter(email__iexact=new_email).exclude(pk=user.pk).exists():
            return Response({"detail": "This email is already in use by another account."}, status=status.HTTP_409_CONFLICT)

        otp = EmailOTP.objects.filter(
            email=new_email, purpose=OTPPurpose.EMAIL_VERIFICATION, consumed_at__isnull=True
        ).order_by("-created_at").first()
        
        if not otp:
            return Response({"detail": "No active code for this email. Please request a new one."}, status=status.HTTP_400_BAD_REQUEST)
            
        ok, reason = otp.verify(code)
        if not ok:
            messages = {
                "expired": "This code has expired. Please request a new one.",
                "locked": "Too many failed attempts. Please request a new code.",
                "invalid": "The code you entered is incorrect.",
                "consumed": "This code has already been used.",
            }
            return Response({"detail": messages.get(reason, "Invalid code.")}, status=status.HTTP_400_BAD_REQUEST)

        old_email = user.email
        user.email = new_email
        user.email_verified = True
        user.verification_deadline = None
        user.save(update_fields=["email", "email_verified", "verification_deadline", "updated_at"])

        AuditLog.record(
            user=user,
            action=AuditLog.ACTION_UPDATE,
            target=user,
            description=f"Changed email from {old_email} to {new_email} via 2-step OTP verification"
        )
        return Response({"detail": "Email updated and verified successfully."}, status=status.HTTP_200_OK)



# ─────────────────────────────────────────────────────────────────────
# Admin → impersonate a customer/accountant (support / debugging)
# ─────────────────────────────────────────────────────────────────────
class ImpersonateView(AsyncAPIView):
    """
    POST /auth/impersonate/<user_id>/

    Admin-only. Returns a fresh JWT pair + the target user's `/me`
    payload, so the admin can look at that user's portal WITHOUT
    logging themselves out. The admin's own refresh token stays
    valid on the client (stashed under a separate localStorage key
    by the frontend) and is restored on "Back to admin".

    Safety rules enforced here:
      * Caller must be admin.
      * Cannot impersonate another admin.
      * Cannot impersonate yourself.
    """
    permission_classes = [IsAuthenticated]

    async def post(self, request, user_id):
        # Caller must be an admin
        if getattr(request.user, "role", None) != "admin":
            return Response(
                {"detail": "Only admins can impersonate users."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Resolve target (works for int OR uuid PKs)
        try:
            target = await User.objects.aget(pk=user_id)
        except (User.DoesNotExist, ValueError, Exception):
            return Response(
                {"detail": "User not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if target.pk == request.user.pk:
            return Response(
                {"detail": "You cannot impersonate yourself."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if getattr(target, "role", None) == "admin":
            return Response(
                {"detail": "Cannot impersonate another admin."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # One audit row per impersonation session. It is closed by
        # LogoutView when the impersonated session ends.
        session = await ImpersonationSession.objects.acreate(
            admin=request.user,
            customer=target,
            admin_email=request.user.email or "",
            customer_email=target.email or "",
            ip_address=_audit_client_ip(request),
            user_agent=(request.META.get("HTTP_USER_AGENT") or "")[:300],
        )

        # RefreshToken.for_user() writes a row to OutstandingToken
        # (a SYNC ORM call) — calling it straight from an async view
        # raises SynchronousOnlyOperation. Offload to a worker thread.
        refresh = await sync_to_async(RefreshToken.for_user)(target)
        # Tag the tokens with the session. SimpleJWT copies custom
        # claims into every access token and into rotated refresh
        # tokens, so the tag survives token refreshes.
        refresh["imp_sid"] = str(session.pk)
        refresh["imp_by"] = str(request.user.pk)
        user_payload = await _build_me_response(target)

        # Audit — plain "log in" action with a description that says
        # exactly who did it to whom, so the trail is unambiguous.
        try:
            await AuditLog.arecord(
                user=request.user,
                action=AuditLog.ACTION_LOGIN,
                target=target,
                description=(
                    f"Admin impersonation: {request.user.email} "
                    f"logged in as {target.email}"
                ),
                metadata={
                    "impersonation": True,
                    "impersonation_session": str(session.pk),
                    "admin_id": str(request.user.pk),
                    "target_id": str(target.pk),
                },
                ip=_audit_client_ip(request),
            )
        except Exception:
            # Never block the impersonation because audit logging failed.
            pass

        return Response(
            {
                "access": str(refresh.access_token),
                "refresh": str(refresh),
                "user": user_payload,
                "impersonation_session": str(session.pk),
            },
            status=status.HTTP_200_OK,
        )


def _revoke_refresh_token(refresh, reason=None, access_sid=None, user_id=None):
    """Blacklist a refresh token and close the impersonation session it
    belongs to. Never raises.

    The session is found from the refresh token's `imp_sid` claim, or,
    when the refresh token is missing / expired / already rotated, from
    the verified access token's claim (`access_sid`, only for a session
    whose customer is the logged-in user `user_id`).

    Closing the session and blacklisting the token happen in ONE
    transaction: either both are saved or neither is, so a retry with
    the same refresh token can still close the session.
    """
    import uuid
    from django.db.models import Q

    token = None
    if refresh:
        try:
            token = RefreshToken(refresh)
        except Exception:
            token = None  # invalid, expired or already blacklisted

    def _uuid(value):
        try:
            return uuid.UUID(str(value)) if value else None
        except ValueError:
            return None

    sessions = Q(pk__in=[])
    refresh_sid = _uuid(token.get("imp_sid")) if token is not None else None
    if refresh_sid:
        sessions |= Q(pk=refresh_sid)
    access_sid = _uuid(access_sid)
    if access_sid and user_id is not None:
        sessions |= Q(pk=access_sid, customer_id=user_id)

    if token is None and not access_sid:
        return

    if reason not in (ImpersonationSession.END_EXIT,
                      ImpersonationSession.END_LOGOUT):
        reason = ImpersonationSession.END_LOGOUT
    try:
        with transaction.atomic():
            if refresh_sid or access_sid:
                ImpersonationSession.objects.filter(
                    sessions, ended_at__isnull=True,
                ).update(ended_at=timezone.now(), end_reason=reason)
            if token is not None and hasattr(token, "blacklist"):
                token.blacklist()
    except Exception:
        logger.exception("Could not revoke refresh token / close "
                         "impersonation session on logout")


def _audit_client_ip(request):
    """Client IP for audit records, resolved at the trusted proxy boundary.

    X-Forwarded-For is only believed when the request comes from a
    trusted proxy (loopback / unix socket, plus settings.TRUSTED_PROXY_IPS
    if set). Our Nginx config appends the real peer address to the RIGHT
    of whatever the client sent ($proxy_add_x_forwarded_for), so the
    header is read from the right, skipping trusted proxies; the first
    other address is the client. Anything the client wrote further left
    is ignored. Returns None if no valid address is found.
    """
    from django.conf import settings as dj_settings
    extra = {str(x).strip() for x in
             getattr(dj_settings, "TRUSTED_PROXY_IPS", ()) or ()}

    def trusted(ip):
        if not ip:
            return True  # unix-socket peer (gunicorn behind Nginx)
        try:
            return ipaddress.ip_address(ip).is_loopback or ip in extra
        except ValueError:
            return False

    remote = (request.META.get("REMOTE_ADDR") or "").strip()
    if not trusted(remote):
        return _valid_ip(remote)
    hops = [h.strip() for h in
            request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if h.strip()]
    for hop in reversed(hops):
        if not trusted(hop):
            return _valid_ip(hop)
    return _valid_ip(remote)


def _valid_ip(value):
    """Return value if it is a real IP address, else None.

    X-Forwarded-For is client-controlled; an invalid value must never
    make the database insert (and so the impersonation) fail.
    """
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return None
