# apps/push/views.py
"""
Endpoints za push.

Web (Service Worker):
  POST /api/push/subscribe/         — sajili browser
  POST /api/push/unsubscribe/       — ondoa browser

Mobile (Android / iOS, FCM):
  POST /api/push/device/register/   — sajili FCM token
  POST /api/push/device/unregister/ — ondoa FCM token (logout)
"""
import logging

from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import DeviceToken, PushSubscription

logger = logging.getLogger(__name__)


class PushSubscribeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        endpoint = (request.data.get("endpoint") or "").strip()
        keys = request.data.get("keys") or {}
        p256dh = (keys.get("p256dh") or "").strip()
        auth = (keys.get("auth") or "").strip()

        if not (endpoint and p256dh and auth):
            return Response(
                {"detail": "endpoint + keys.p256dh + keys.auth zinahitajika."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # upsert: kama endpoint ipo tayari (kifaa kilekile), sasisha user
        obj, created = PushSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults={
                "user": request.user,
                "p256dh": p256dh,
                "auth": auth,
                "user_agent": request.META.get("HTTP_USER_AGENT", "")[:255],
            },
        )

        return Response(
            {
                "ok": True,
                "created": created,
                "subscription_id": obj.id,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PushUnsubscribeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        endpoint = (request.data.get("endpoint") or "").strip()
        if not endpoint:
            return Response(
                {"detail": "endpoint inahitajika."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        deleted, _ = (
            PushSubscription.objects
            .filter(user=request.user, endpoint=endpoint)
            .delete()
        )

        return Response(
            {"ok": True, "deleted": deleted},
            status=status.HTTP_200_OK,
        )


# ============================================================
# MOBILE (FCM)
# ============================================================

class DeviceRegisterView(APIView):
    """
    Sajili FCM token ya simu kwa mtumiaji aliyeingia.

    Body: { "token": "...", "platform": "android" | "ios", "app_version": "1.0.3" }

    Upsert kwa `token`: kama token ipo tayari (mtu mwingine aliingia
    kwenye simu ile ile), inahamia kwa mtumiaji wa sasa na inawashwa tena.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        token = (request.data.get("token") or "").strip()
        platform = (request.data.get("platform") or "").strip().lower()
        app_version = (request.data.get("app_version") or "")[:30]

        if not token or len(token) > 512:
            return Response(
                {"detail": "token inahitajika (si zaidi ya herufi 512)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if platform not in DeviceToken.Platform.values:
            return Response(
                {"detail": "platform lazima iwe 'android' au 'ios'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        obj, created = DeviceToken.objects.update_or_create(
            token=token,
            defaults={
                "user": request.user,
                "platform": platform,
                "app_version": app_version,
                "is_active": True,
            },
        )

        return Response(
            {"ok": True, "created": created, "device_id": obj.id},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class DeviceUnregisterView(APIView):
    """
    Ondoa FCM token (itwe wakati wa logout, KABLA ya kufuta JWT).

    Body: { "token": "..." }
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        token = (request.data.get("token") or "").strip()
        if not token:
            return Response(
                {"detail": "token inahitajika."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        deleted, _ = (
            DeviceToken.objects
            .filter(user=request.user, token=token)
            .delete()
        )

        return Response(
            {"ok": True, "deleted": deleted},
            status=status.HTTP_200_OK,
        )
