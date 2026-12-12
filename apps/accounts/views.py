# ============================================================
# apps/accounts/views.py
# ============================================================

import logging

from drf_spectacular.utils import OpenApiResponse, extend_schema

from rest_framework import permissions, status
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken

from .reauth import ReauthError, require_reauth
from .session_tracking import drop_session, record_session

from .models import (
    NotificationPreference,
    User,
    UserPreferences,
)
from .serializers import (
    ChangePasswordSerializer,
    ForgotPasswordSerializer,
    LoginSerializer,
    NotificationPreferenceSerializer,
    PasswordResetSerializer,
    ProfileSerializer,
    RegisterSerializer,
    UserActivitySerializer,
    UserPreferencesSerializer,
    VerifyOTPSerializer,
    VerifyPasswordResetOTPSerializer,
)
from .services import (
    OTPThrottled,
    create_pending_registration,
    delete_user_account,
    reset_user_password,
    send_password_reset_otp,
    send_registration_otp,
    verify_password_reset_otp,
    verify_registration_otp,
)
from .tokens import (
    create_2fa_challenge_token,
    create_password_reset_token,
    decode_password_reset_token,
)

from .captcha import is_mobile_client, verify_captcha
from .login_guard import (
    WINDOW as LOGIN_LOCK_WINDOW,
    clear_failures,
    is_locked,
    register_failure,
)


logger = logging.getLogger(__name__)


# ============================================================
# REGISTER
# ============================================================

class RegisterView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_scope = "register"

    @extend_schema(
        request=RegisterSerializer,
        responses={
            201: OpenApiResponse(
                description="Usajili umeanzishwa na OTP imetumwa.",
            ),
        },
    )
    def post(self, request):
        verify_captcha(
            (request.data or {}).get("captcha_token"),
            BaseThrottle().get_ident(request),
            is_mobile_app=is_mobile_client(request),
        )

        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        pending = create_pending_registration(serializer.validated_data)

        otp_sent = True
        try:
            send_registration_otp(pending)
        except OTPThrottled as exc:
            return Response(
                getattr(exc, "detail", {"detail": str(exc)}),
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except ValidationError as exc:
            return Response(
                getattr(exc, "detail", {"detail": str(exc)}),
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception:
            otp_sent = False
            logger.exception(
                "Failed to send registration OTP for %s", pending.pk,
            )

        return Response(
            {
                "message": (
                    "Usajili umeanzishwa. OTP imetumwa."
                    if otp_sent
                    else (
                        "Usajili umeanzishwa, lakini OTP haikutumwa. "
                        "Tafadhali omba kutuma tena."
                    )
                ),
                "otp_sent": otp_sent,
            },
            status=status.HTTP_201_CREATED,
        )


# ============================================================
# VERIFY OTP (registration)
# ============================================================

class VerifyOTPView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_scope = "otp_verify"

    @extend_schema(
        request=VerifyOTPSerializer,
        responses={
            200: OpenApiResponse(
                description="OTP imethibitishwa na JWT zimetolewa.",
            ),
        },
    )
    def post(self, request):
        serializer = VerifyOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = verify_registration_otp(
            identifier=serializer.validated_data["identifier"],
            otp_code=serializer.validated_data["otp_code"],
        )

        refresh = RefreshToken.for_user(user)
        record_session(request, refresh, user)

        return Response(
            {
                "message": "Akaunti imethibitishwa kikamilifu.",
                "access": str(refresh.access_token),
                "refresh": str(refresh),
                "user": ProfileSerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# LOGIN
# ============================================================

class LoginView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_scope = "login"

    @extend_schema(
        request=LoginSerializer,
        responses={200: OpenApiResponse(description="Login imefanikiwa.")},
    )
    def post(self, request):
        data = request.data if hasattr(request.data, "get") else {}
        identifier = str(data.get("identifier", "")).strip()
        ip = BaseThrottle().get_ident(request)
        mobile = is_mobile_client(request)

        logger.info(
            "[login] attempt ip=%s has_cookie=%s has_auth_header=%s mobile=%s",
            ip,
            "access_token" in request.COOKIES,
            "HTTP_AUTHORIZATION" in request.META,
            mobile,
        )

        # 1) Akaunti/IP imezuiwa kwa kushindwa mara nyingi
        if is_locked(identifier, ip):
            raise Throttled(wait=LOGIN_LOCK_WINDOW)

        # 2) Captcha — App inapita, web inahitaji token
        verify_captcha(
            data.get("captcha_token"),
            ip,
            is_mobile_app=mobile,
        )

        # 3) Uthibitisho wa password; hesabu kushindwa
        serializer = LoginSerializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except ValidationError:
            register_failure(identifier, ip)
            raise

        user = serializer.validated_data["user"]
        clear_failures(identifier, ip)

        # 2FA: password ni sahihi lakini hatutoi token kamili bado.
        # Inatumika kwa watumiaji wote, admin/staff wakiwemo.
        totp = getattr(user, "totp", None)
        if totp is not None and totp.enabled:
            logger.info("[login] 2fa required user_id=%s", user.pk)
            return Response(
                {
                    "requires_2fa": True,
                    "code_token": create_2fa_challenge_token(user),
                    "message": "Weka nambari kutoka kwenye authenticator app.",
                },
                status=status.HTTP_200_OK,
            )

        logger.info("[login] success user_id=%s", user.pk)
        refresh = RefreshToken.for_user(user)
        record_session(request, refresh, user)

        return Response(
            {
                "message": "Umeingia kwenye akaunti kwa mafanikio.",
                "access": str(refresh.access_token),
                "refresh": str(refresh),
                "user": ProfileSerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# LOGOUT
# ============================================================

class LogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request={
            "application/json": {
                "type": "object",
                "properties": {"refresh": {"type": "string"}},
                "required": ["refresh"],
            },
        },
        responses={205: OpenApiResponse(description="Logout imefanikiwa.")},
    )
    def post(self, request):
        refresh_token = None
        if isinstance(request.data, dict):
            refresh_token = request.data.get("refresh")

        if refresh_token:
            try:
                token = RefreshToken(refresh_token)
                token.blacklist()
                drop_session(str(token["jti"]))
            except TokenError:
                pass

        return Response(
            {"message": "Umetoka kwenye akaunti."},
            status=status.HTTP_205_RESET_CONTENT,
        )


# ============================================================
# ME
# ============================================================

class MeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses=ProfileSerializer)
    def get(self, request):
        return Response(
            ProfileSerializer(request.user).data,
            status=status.HTTP_200_OK,
        )


# ============================================================
# PROFILE
# ============================================================

class ProfileView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses=ProfileSerializer)
    def get(self, request):
        return Response(
            ProfileSerializer(request.user).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=ProfileSerializer,
        responses={200: ProfileSerializer},
    )
    def patch(self, request):
        # 1. Sasisha User fields (name, phone)
        user_serializer = ProfileSerializer(
            request.user, data=request.data, partial=True,
        )
        user_serializer.is_valid(raise_exception=True)
        user_serializer.save()

        # 2. Sasisha UserPreferences (bio, location)
        prefs, _ = UserPreferences.objects.get_or_create(user=request.user)
        prefs_updates = []
        if "bio" in request.data:
            prefs.bio = (request.data.get("bio") or "").strip()
            prefs_updates.append("bio")
        if "location" in request.data:
            prefs.location = (request.data.get("location") or "").strip()
            prefs_updates.append("location")
        if prefs_updates:
            prefs_updates.append("updated_at")
            prefs.save(update_fields=prefs_updates)

        # 3. Rudisha profile mpya
        return Response(
            {
                "message": "Wasifu umefanikiwa kusasishwa.",
                "profile": ProfileSerializer(request.user).data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# CHANGE PASSWORD
# ============================================================

class ChangePasswordView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=ChangePasswordSerializer,
        responses={200: OpenApiResponse(description="Nenosiri limebadilishwa.")},
    )
    def post(self, request):
        # Waliojisajili kwa Google/Apple hawana nenosiri la sasa la kuthibitisha.
        if not request.user.has_usable_password():
            return Response(
                {
                    "detail": (
                        "Akaunti yako haina nenosiri (uliingia kwa Google/Apple). "
                        "Tumia \"Umesahau nenosiri\" kuweka nenosiri."
                    ),
                    "code": "no_password",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = ChangePasswordSerializer(
            data=request.data, context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        request.user.set_password(serializer.validated_data["new_password"])
        request.user.save(update_fields=["password", "updated_at"])

        try:
            from rest_framework_simplejwt.token_blacklist.models import (
                BlacklistedToken,
                OutstandingToken,
            )
            outstanding = OutstandingToken.objects.filter(user=request.user)
            BlacklistedToken.objects.bulk_create(
                [BlacklistedToken(token=t) for t in outstanding],
                ignore_conflicts=True,
            )
        except ImportError:
            pass

        return Response(
            {"message": "Nenosiri limebadilishwa kwa mafanikio."},
            status=status.HTTP_200_OK,
        )


# ============================================================
# DELETE ACCOUNT
# ============================================================

class DeleteAccountView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request={
            "application/json": {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
            },
        },
        responses={
            200: OpenApiResponse(
                description="Akaunti imewekwa kwenye kikapu kwa siku 90.",
            ),
        },
    )
    def post(self, request):
        if request.user.is_staff or request.user.is_superuser:
            raise ReauthError(
                "Akaunti za Admin haziwezi kufutwa kupitia UI.",
                "admin_not_allowed",
                status.HTTP_403_FORBIDDEN,
            )

        # Nenosiri (au OTP ya barua pepe kwa Google/Apple) + 2FA kama imewashwa.
        require_reauth(request.user, request.data)

        delete_user_account(
            user=request.user,
            actor=request.user,
            reason=request.data.get("reason", ""),
        )

        return Response(
            {
                "detail": (
                    "Akaunti yako imewekwa kwenye kikapu. "
                    "Itaondolewa kabisa baada ya siku 90."
                ),
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# FORGOT PASSWORD — step 1
# ============================================================

class ForgotPasswordView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_scope = "password_reset"

    @extend_schema(
        request=ForgotPasswordSerializer,
        responses={
            200: OpenApiResponse(
                description="OTP imetumwa kama akaunti ipo.",
            ),
        },
    )
    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["identifier"]

        generic_response = {
            "message": (
                "Kama akaunti ipo, OTP imetumwa. "
                "Angalia barua pepe yako."
            ),
        }

        user = User.objects.filter(email__iexact=email).first()

        if not user:
            return Response(generic_response, status=status.HTTP_200_OK)

        try:
            send_password_reset_otp(user)
        except OTPThrottled as exc:
            return Response(
                getattr(exc, "detail", {"detail": str(exc)}),
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except Exception:
            logger.exception(
                "Failed to send password reset OTP for user %s", user.pk,
            )
            return Response(
                {
                    "detail": (
                        "Imeshindwa kutuma OTP kwa sasa. "
                        "Tafadhali jaribu tena baada ya muda mfupi."
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(generic_response, status=status.HTTP_200_OK)


# ============================================================
# FORGOT PASSWORD — step 2
# ============================================================

class VerifyPasswordResetOTPView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_scope = "password_reset"

    @extend_schema(
        request=VerifyPasswordResetOTPSerializer,
        responses={
            200: OpenApiResponse(
                description="OTP imethibitishwa. Tumia reset_token.",
            ),
        },
    )
    def post(self, request):
        serializer = VerifyPasswordResetOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = verify_password_reset_otp(
            identifier=serializer.validated_data["identifier"],
            otp_code=serializer.validated_data["otp_code"],
        )

        reset_token = create_password_reset_token(user)

        return Response(
            {
                "message": (
                    "OTP imethibitishwa. Tumia reset_token "
                    "kubadilisha nenosiri lako."
                ),
                "reset_token": reset_token,
                "token": reset_token,
                "expires_in_minutes": 15,
                "data": {"reset_token": reset_token},
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# FORGOT PASSWORD — step 3
# ============================================================

class PasswordResetView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_scope = "password_reset"

    @extend_schema(
        request=PasswordResetSerializer,
        responses={200: OpenApiResponse(description="Nenosiri limebadilishwa.")},
    )
    def post(self, request):
        serializer = PasswordResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user_id = decode_password_reset_token(
            serializer.validated_data["reset_token"]
        )

        try:
            user = User.objects.get(pk=user_id)
        except User.DoesNotExist:
            raise ValidationError({"reset_token": "Mtumiaji haipatikani."})

        reset_user_password(user, serializer.validated_data["new_password"])

        return Response(
            {
                "message": (
                    "Nenosiri limebadilishwa kwa mafanikio. "
                    "Tafadhali ingia upya kwa nenosiri jipya."
                ),
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# AVATAR UPLOAD / REMOVE
# ============================================================

class AvatarUploadView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        f = request.FILES.get("avatar")
        if not f:
            return Response(
                {"detail": "Picha inahitajika."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from apps.core.image_utils import validate_image, MAX_AVATAR_BYTES
        ok, err = validate_image(f, max_bytes=MAX_AVATAR_BYTES, field="avatar")
        if not ok:
            return Response(
                {"detail": err},
                status=status.HTTP_400_BAD_REQUEST,
            )

        request.user.avatar = f
        request.user.save(update_fields=["avatar", "updated_at"])

        url = None
        if request.user.avatar:
            url = request.build_absolute_uri(request.user.avatar.url)

        return Response(
            {"detail": "Picha imepakiwa.", "avatar": url},
            status=status.HTTP_200_OK,
        )

    def delete(self, request):
        if request.user.avatar:
            request.user.avatar.delete(save=False)
            request.user.avatar = None
            request.user.save(update_fields=["avatar", "updated_at"])
        return Response(
            {"detail": "Picha imeondolewa."},
            status=status.HTTP_200_OK,
        )


# ============================================================
# RESEND OTP (registration)
# ============================================================

class ResendOTPView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_scope = "otp_send"

    @extend_schema(
        request=ForgotPasswordSerializer,
        responses={200: OpenApiResponse(description="OTP resent if pending.")},
    )
    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["identifier"]

        from .models import PendingRegistration
        pending = PendingRegistration.objects.filter(
            email__iexact=email,
        ).first()

        if pending:
            try:
                send_registration_otp(pending)
            except OTPThrottled as exc:
                return Response(
                    getattr(exc, "detail", {"detail": str(exc)}),
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
            except Exception:
                logger.exception("Resend OTP failed for %s", email)

        return Response({
            "message": (
                "Kama kuna usajili unaosubiri kwa barua pepe hii, "
                "OTP mpya imetumwa."
            ),
        }, status=status.HTTP_200_OK)


# ============================================================
# USER PREFERENCES — GET / PATCH
# ============================================================

class MePreferencesView(APIView):
    """
    GET   /api/auth/me/preferences/
    PATCH /api/auth/me/preferences/
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = UserPreferencesSerializer

    def _get_object(self, user):
        obj, _ = UserPreferences.objects.get_or_create(user=user)
        return obj

    @extend_schema(responses=UserPreferencesSerializer)
    def get(self, request):
        obj = self._get_object(request.user)
        return Response(UserPreferencesSerializer(obj).data)

    @extend_schema(
        request=UserPreferencesSerializer,
        responses=UserPreferencesSerializer,
    )
    def patch(self, request):
        obj = self._get_object(request.user)
        serializer = UserPreferencesSerializer(
            obj, data=request.data, partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


# ============================================================
# NOTIFICATION PREFERENCES — GET / PATCH
# ============================================================

class MeNotificationPreferencesView(APIView):
    """
    GET   /api/auth/me/notification-preferences/
    PATCH /api/auth/me/notification-preferences/
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = NotificationPreferenceSerializer

    def _get_object(self, user):
        obj, _ = NotificationPreference.objects.get_or_create(user=user)
        return obj

    @extend_schema(responses=NotificationPreferenceSerializer)
    def get(self, request):
        obj = self._get_object(request.user)
        return Response(NotificationPreferenceSerializer(obj).data)

    @extend_schema(
        request=NotificationPreferenceSerializer,
        responses=NotificationPreferenceSerializer,
    )
    def patch(self, request):
        obj = self._get_object(request.user)
        serializer = NotificationPreferenceSerializer(
            obj, data=request.data, partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


# ============================================================
# USER ACTIVITIES — GET
# ============================================================

class MeActivitiesView(APIView):
    """
    GET /api/auth/me/activities/?limit=10
    """
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses=UserActivitySerializer(many=True))
    def get(self, request):
        user = request.user
        try:
            limit = min(int(request.query_params.get("limit", 10)), 50)
        except (ValueError, TypeError):
            limit = 10

        activities = []

        # ── Listings za seller (recent) ─────────────────────
        try:
            from apps.listings.models import Listing
            recent_listings = (
                Listing.objects
                .filter(seller=user)
                .order_by("-created_at")[:5]
            )
            for lst in recent_listings:
                activities.append({
                    "id": f"listing-{lst.pk}",
                    "type": "seller",
                    "title": {
                        "sw": f"Umeongeza tangazo: {lst.title}",
                        "en": f"You added a listing: {lst.title}",
                    },
                    "description": {
                        "sw": f"Hali: {lst.status}",
                        "en": f"Status: {lst.status}",
                    },
                    "created_at": lst.created_at,
                })
        except Exception:
            logger.exception("MeActivitiesView: listings failed")

        # ── Deals (buyer + seller) ───────────────────────────
        try:
            from apps.deals.models import DealRoom
            from django.db.models import Q
            recent_deals = (
                DealRoom.objects
                .filter(Q(buyer=user) | Q(seller=user))
                .select_related("listing", "buyer", "seller")
                .order_by("-updated_at")[:5]
            )
            for d in recent_deals:
                is_buyer = d.buyer_id == user.id
                counterparty = d.seller if is_buyer else d.buyer
                activities.append({
                    "id": f"deal-{d.pk}",
                    "type": "buyer" if is_buyer else "seller",
                    "title": {
                        "sw": f"Deal na {counterparty.name}",
                        "en": f"Deal with {counterparty.name}",
                    },
                    "description": {
                        "sw": f"{d.listing.title} — {d.status}",
                        "en": f"{d.listing.title} — {d.status}",
                    },
                    "created_at": d.updated_at,
                })
        except Exception:
            logger.exception("MeActivitiesView: deals failed")

        # ── Saved items (buyer) ──────────────────────────────
        try:
            from apps.saved.models import SavedListing
            recent_saved = (
                SavedListing.objects
                .filter(user=user)
                .select_related("listing")
                .order_by("-saved_at")[:3]
            )
            for s in recent_saved:
                activities.append({
                    "id": f"saved-{s.pk}",
                    "type": "buyer",
                    "title": {
                        "sw": f"Umehifadhi: {s.listing.title}",
                        "en": f"You saved: {s.listing.title}",
                    },
                    "description": {
                        "sw": "Kwenye orodha yako ya kuhifadhi",
                        "en": "In your saved list",
                    },
                    "created_at": getattr(s, "saved_at", None) or getattr(s, "created_at", None),
                })
        except Exception:
            logger.exception("MeActivitiesView: saved failed")

        activities.sort(
            key=lambda a: a["created_at"],
            reverse=True,
        )
        activities = activities[:limit]

        serializer = UserActivitySerializer(activities, many=True)
        return Response(serializer.data)


# ============================================================
# PUBLIC STATS — GET
# ============================================================
class PublicStatsView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        from apps.listings.models import Listing
        from django.db.models import Avg

        # 1. Watumiaji
        users_count = User.all_objects.filter(is_active=True).count()

        # 2. Mali (Properties) — Hesabu zote ambazo hazijafutwa
        properties_count = Listing.objects.filter(
            is_deleted=False
        ).count()

        # 3. Rating
        try:
            from apps.reviews.models import Review
            avg_rating = Review.objects.aggregate(avg=Avg('rating'))['avg']
            rating = round(avg_rating, 1) if avg_rating else 4.7
        except Exception:
            rating = 4.7

        return Response({
            "users": users_count,
            "properties": properties_count,
            "rating": rating,
        }, status=status.HTTP_200_OK)