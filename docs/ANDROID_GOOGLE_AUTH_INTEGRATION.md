# PaidiX Android Integration Guide: Google Sign-In & Onboarding APIs

This document provides specifications and code examples for Android developers integrating Google Sign-In and the Onboarding flow with the PaidiX backend.

---

## 1. Authentication Architecture Overview

PaidiX uses the **OpenID Connect (OIDC) ID Token flow**. The Android client uses Google Credential Manager (or Google Play Services) to obtain an ID token, which is then verified by the backend.

```mermaid
sequenceDiagram
    autonumber
    actor User as User
    participant Android as Android App
    participant Google as Google Identity SDK
    participant API as PaidiX Backend (/api/v1)

    User->>Android: Tap "Continue with Google"
    Android->>Google: Request Google ID Token (using Web Client ID)
    Google->>User: Consent / Account picker dialog
    User->>Google: Select account & approve
    Google-->>Android: Return Google ID Token (JWT)
    Android->>API: POST /api/v1/auth/google/ { token: idToken }
    API->>API: Verify Google signature, issuer, and audience
    alt Existing Google Account
        API-->>Android: 200 OK + JWT Tokens + User Profile
    else New Account (Google Signup)
        API->>API: Create Customer account (is_profile_complete=false)
        API-->>Android: 200 OK + JWT Tokens + User Profile
    else Email/Password Conflict
        API-->>Android: 409 Conflict (EMAIL_ALREADY_EXISTS)
    end
    Android->>Android: Store JWT tokens securely (EncryptedSharedPreferences)
    alt is_profile_complete == false
        Android->>API: GET /api/v1/auth/onboarding-step/
        API-->>Android: 200 OK with full_name pre-filled & signin_method="google"
        Android->>User: Route to Onboarding Flow
    else is_profile_complete == true
        Android->>User: Route to Main App Dashboard
    end
```

---

## 2. API Endpoints

**Base URL:**
- Production: `https://api.paidix.com`
- Staging / Local: `http://<server-ip>:8000`

All endpoints are prefixed with `/api/v1/`.

---

### 2.1. Continue with Google Authentication

Authenticate an existing user or sign up a new user using a Google OAuth ID token.

- **Method:** `POST`
- **Path:** `/api/v1/auth/google/`
- **Authentication:** None (Public)
- **Rate Limit:** 10 requests / minute per IP

#### Request Headers
```http
Content-Type: application/json
Accept: application/json
```

#### Request Body
```json
{
  "token": "eyJhbGciOiJSUzI1NiIsImtpZCI6...",
  "totp_code": null
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `token` | `string` | **Yes** | The Google ID Token (JWT) returned by Google Credential Manager / Play Services. |
| `totp_code` | `string \| null` | No | Optional 2FA code (pass `null` or omit). |

---

#### Success Response (`200 OK`)

Returned when authentication or account creation succeeds.

```json
{
  "access": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "refresh": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "Bearer",
  "signin_method": "google",
  "user": {
    "id": "c3e1e247-f584-4861-bb27-6f67d4f3b069",
    "email": "customer@example.com",
    "full_name": "Ahmad Khan",
    "role": "customer",
    "phone": "",
    "is_profile_complete": false,
    "onboarding_step": 0,
    "email_verified": true,
    "verification_deadline": null,
    "signin_method": "google",
    "kyc_status": null,
    "kyc_objection_count": 0,
    "is_vendor": false,
    "vendor": null,
    "features": {
      "payments": true,
      "kyc": true
    }
  }
}
```

> [!IMPORTANT]
> - Store `access` (or `access_token`) and `refresh` (or `refresh_token`) securely using Android's `EncryptedSharedPreferences` or Android Keystore.
> - Check `user.is_profile_complete`:
>   - If `false`, navigate the user to the **Onboarding Wizard** (`onboarding_step` tells you where they left off).
>   - If `true`, navigate the user to the **Home / Dashboard**.

---

#### Error Responses

##### 1. Conflict with Existing Password Account (`409 Conflict`)
Occurs when an account with this email was originally created via email + password:
```json
{
  "detail": "An account with this email was registered using email and password. Please log in with your password.",
  "code": "EMAIL_ALREADY_EXISTS"
}
```
*Action for Android App:* Show an alert informing the user to log in with their email and password instead.

##### 2. Invalid or Expired Google Token (`401 Unauthorized`)
Occurs if the token signature is invalid, expired, or audience does not match:
```json
{
  "detail": "Invalid or expired Google token",
  "code": "GOOGLE_TOKEN_INVALID"
}
```
*Action for Android App:* Re-prompt the user to select an account or check that the Google Client ID configured in the app matches backend `GOOGLE_CLIENT_ID`.

##### 3. Account Disabled (`403 Forbidden`)
Occurs if the customer's account was deactivated by an administrator:
```json
{
  "detail": "This account is disabled",
  "code": "ACCOUNT_INACTIVE"
}
```
*Action for Android App:* Show message that the account is suspended/deactivated and to contact customer support.

##### 4. Missing Email Scope (`400 Bad Request`)
```json
{
  "detail": "Google account email not found (missing scope: email)",
  "code": "VALIDATION_ERROR"
}
```

---

### 2.2. Get Onboarding Progress & Prefill Data

Fetches the saved onboarding step and all previously submitted profile data. For Google users, `full_name` is automatically pre-filled from their Google account.

- **Method:** `GET`
- **Path:** `/api/v1/auth/onboarding-step/`
- **Authentication:** `Bearer <access_token>`

#### Response (`200 OK`)
```json
{
  "onboarding_step": 0,
  "goto": 0,
  "is_profile_complete": false,
  "signin_method": "google",
  "data": {
    "full_name": "Ahmad Khan",
    "phone": null,
    "address": null,
    "city": null,
    "cnic_number": null,
    "cnic_front": null,
    "cnic_back": null,
    "selfie": null,
    "pk_bank": null,
    "pk_holder": null,
    "pk_account": null,
    "pk_iban": null,
    "signin_method": "google"
  }
}
```

> [!TIP]
> Use `data.full_name` to pre-populate the **Full Name** input field on Step 0 (Personal Information) of the onboarding wizard. The user only needs to supply their **Phone Number** (and optional address/city).

---

### 2.3. Save Onboarding Progress (Step-by-Step)

Updates draft profile data and moves the user to the next step.

- **Method:** `PATCH`
- **Path:** `/api/v1/auth/onboarding-step/`
- **Authentication:** `Bearer <access_token>`
- **Content-Type:** `multipart/form-data` or `application/json`

#### Step 0 (Personal Info) Payload
```json
{
  "step": 1,
  "full_name": "Ahmad Khan",
  "phone": "+923001234567",
  "address": "House 12, Street 4",
  "city": "Lahore"
}
```

#### Step 1 (CNIC / Identity) Payload (`multipart/form-data`)
```http
--boundary
Content-Disposition: form-data; name="step"
2
--boundary
Content-Disposition: form-data; name="cnic_number"
35201-1234567-1
--boundary
Content-Disposition: form-data; name="cnic_front"; filename="cnic_front.jpg"
Content-Type: image/jpeg
<binary>
--boundary
Content-Disposition: form-data; name="cnic_back"; filename="cnic_back.jpg"
Content-Type: image/jpeg
<binary>
--boundary--
```

#### Step 2 (Photo / Selfie) Payload (`multipart/form-data`)
```http
--boundary
Content-Disposition: form-data; name="step"
3
--boundary
Content-Disposition: form-data; name="selfie"; filename="selfie.jpg"
Content-Type: image/jpeg
<binary>
--boundary--
```

---

### 2.4. Refresh Access Token

When the `access` token expires (default 60 minutes), exchange the `refresh` token for a new access token without logging the user out.

- **Method:** `POST`
- **Path:** `/api/v1/auth/refresh/`
- **Authentication:** None

#### Request Body
```json
{
  "refresh": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."
}
```

#### Response (`200 OK`)
```json
{
  "access": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."
}
```

---

## 3. Android Kotlin Implementation Guide

### 3.1. Google Credential Manager Setup

Ensure your `build.gradle.kts` has the Google Credentials library:
```kotlin
implementation("androidx.credentials:credentials:1.3.0")
implementation("androidx.credentials:credentials-play-services-auth:1.3.0")
implementation("com.google.android.libraries.identity.googleid:googleid:1.1.1")
```

Trigger Google Sign-In using the **Web Client ID** (which matches `GOOGLE_CLIENT_ID` in the backend):

```kotlin
import android.content.Context
import androidx.credentials.CredentialManager
import androidx.credentials.GetCredentialRequest
import androidx.credentials.CustomCredential
import com.google.android.libraries.identity.googleid.GetGoogleIdOption
import com.google.android.libraries.identity.googleid.GoogleIdTokenCredential

suspend fun signInWithGoogle(context: Context, webClientId: String): String? {
    val credentialManager = CredentialManager.create(context)

    val googleIdOption = GetGoogleIdOption.Builder()
        .setFilterByAuthorizedAccounts(false)
        .setServerClientId(webClientId) // Must match backend GOOGLE_CLIENT_ID
        .setAutoSelectEnabled(false)
        .build()

    val request = GetCredentialRequest.Builder()
        .addCredentialOption(googleIdOption)
        .build()

    return try {
        val result = credentialManager.getCredential(context = context, request = request)
        val credential = result.credential
        if (credential is CustomCredential && credential.type == GoogleIdTokenCredential.TYPE_GOOGLE_ID_TOKEN_CREDENTIAL) {
            val googleIdTokenCredential = GoogleIdTokenCredential.createFrom(credential.data)
            googleIdTokenCredential.idToken // Send this token to PaidiX API
        } else {
            null
        }
    } catch (e: Exception) {
        e.printStackTrace()
        null
    }
}
```

---

### 3.2. Retrofit Data Models & Service Interface

```kotlin
import com.google.gson.annotations.SerializedName
import okhttp3.MultipartBody
import okhttp3.RequestBody
import retrofit2.Response
import retrofit2.http.*

// ── Models ─────────────────────────────────────────────────────────

data class GoogleAuthRequest(
    @SerializedName("token") val token: String,
    @SerializedName("totp_code") val totpCode: String? = null
)

data class AuthResponse(
    @SerializedName("access") val access: String,
    @SerializedName("refresh") val refresh: String,
    @SerializedName("signin_method") val signinMethod: String,
    @SerializedName("user") val user: UserDto
)

data class UserDto(
    @SerializedName("id") val id: String,
    @SerializedName("email") val email: String,
    @SerializedName("full_name") val fullName: String?,
    @SerializedName("role") val role: String,
    @SerializedName("phone") val phone: String?,
    @SerializedName("is_profile_complete") val isProfileComplete: Boolean,
    @SerializedName("onboarding_step") val onboardingStep: Int,
    @SerializedName("email_verified") val emailVerified: Boolean,
    @SerializedName("signin_method") val signinMethod: String,
    @SerializedName("kyc_status") val kycStatus: String?
)

data class OnboardingStepResponse(
    @SerializedName("onboarding_step") val onboardingStep: Int,
    @SerializedName("goto") val gotoStep: Int,
    @SerializedName("is_profile_complete") val isProfileComplete: Boolean,
    @SerializedName("signin_method") val signinMethod: String,
    @SerializedName("data") val data: OnboardingDraftData
)

data class OnboardingDraftData(
    @SerializedName("full_name") val fullName: String?,
    @SerializedName("phone") val phone: String?,
    @SerializedName("address") val address: String?,
    @SerializedName("city") val city: String?,
    @SerializedName("cnic_number") val cnicNumber: String?,
    @SerializedName("signin_method") val signinMethod: String?
)

data class ApiErrorResponse(
    @SerializedName("detail") val detail: String?,
    @SerializedName("code") val code: String?
)

// ── Retrofit Service ───────────────────────────────────────────────

interface PaidiXAuthApi {
    @POST("api/v1/auth/google/")
    suspend fun googleAuth(
        @Body payload: GoogleAuthRequest
    ): Response<AuthResponse>

    @POST("api/v1/auth/refresh/")
    suspend fun refreshToken(
        @Body payload: Map<String, String>
    ): Response<Map<String, String>>

    @GET("api/v1/auth/onboarding-step/")
    suspend fun getOnboardingStep(
        @Header("Authorization") bearerToken: String
    ): Response<OnboardingStepResponse>

    @PATCH("api/v1/auth/onboarding-step/")
    suspend fun saveOnboardingPersonal(
        @Header("Authorization") bearerToken: String,
        @Body payload: Map<String, Any>
    ): Response<OnboardingStepResponse>
}
```

---

### 3.3. Handling Navigation Logic

```kotlin
fun handleAuthSuccess(response: AuthResponse) {
    // 1. Save tokens securely
    TokenStorage.saveTokens(response.access, response.refresh)

    // 2. Check if user needs onboarding
    if (!response.user.isProfileComplete) {
        // Navigate to Onboarding screen, resuming from response.user.onboardingStep
        navigateToOnboarding(step = response.user.onboardingStep)
    } else {
        // Navigate to Dashboard
        navigateToHome()
    }
}
```
