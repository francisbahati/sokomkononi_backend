from apps.core.admin_2fa import IsAdminWith2FA
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.mixins import SoftDeleteViewSetMixin

from django.core.cache import cache

from .unread_cache import (
    UNREAD_TTL,
    InvalidateUnreadOnWrite,
    unread_key,
)

from .models import Notification
from .side_rules import filter_by_side
from .serializers import (
    NotificationCreateSerializer,
    NotificationSerializer,
)
from .services.notification import (
    get_unread_notification_count,
    mark_all_notifications_as_read,
    mark_notification_as_read,
)


def _audience_param(request):
    """?audience=user|admin -> 'user' | 'admin' | None"""
    a = (request.query_params.get("audience") or "").strip().lower()
    return a if a in ("user", "admin") else None


def _side_param(request):
    """?side=buyer|seller -> 'buyer' | 'seller' | None"""
    v = (request.query_params.get("side") or "").strip().lower()
    return v if v in ("buyer", "seller") else None


class NotificationViewSet(
    InvalidateUnreadOnWrite,
    SoftDeleteViewSetMixin,
    viewsets.GenericViewSet,
):
    """
    API ya arifa za mtumiaji.

    Supports:
        list / retrieve
        POST   <pk>/read/           mark one as read
        POST   read-all/            mark all as read
        GET    unread-count/        count unread
        GET    unread/              list unread
        GET    priority/<X>/        filter by priority
        DELETE <pk>/                hard delete (permanent)
        DELETE clear-all/           hard delete all (permanent)
        GET    trash/               staff only (soft-deleted archive)
    """

    serializer_class = NotificationSerializer

    permission_classes = [
        permissions.IsAuthenticated,
    ]

    http_method_names = [
        "get",
        "post",
        "delete",
        "head",
        "options",
    ]

    owner_field = "recipient"

    queryset = (
        Notification.objects
        .select_related("recipient")
    )

    def get_queryset(self):
        user = self.request.user

        # Notifications are private. Even staff only see their own here.
        # Admins needing global views must use Django admin or a dedicated
        # audit endpoint.
        return self.queryset.filter(recipient=user)

    def create(self, request, *args, **kwargs):
        """
        POST /api/notifications/

        Create a notification for the CALLING user. Used by the frontend
        for admin-deletion alerts, price-drop alerts, and search alerts.

        Security:
          - `recipient` is forced to `request.user`.
          - `audience="admin"` is downgraded to "user" for non-staff.
        """
        serializer = NotificationCreateSerializer(
            data=request.data, context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data

        obj = Notification.objects.create(
            recipient=request.user,
            notification_type=d["notification_type"],
            title=d["title"],
            message=d["message"],
            priority=d["priority"],
            audience=d["audience"],
            related_object_type=d.get("related_object_type", ""),
            related_object_id=d.get("related_object_id"),
            action_url=d.get("action_url", ""),
        )
        return Response(
            NotificationSerializer(obj).data,
            status=status.HTTP_201_CREATED,
        )

    def list(self, request, *args, **kwargs):
        notifications = self.get_queryset()

        # ?audience=admin|user  -> filter by audience
        audience = request.query_params.get("audience")
        if audience:
            notifications = notifications.filter(audience=audience.lower())

        # ?side=buyer|seller -> arifa za side hiyo + "both"
        notifications = filter_by_side(notifications, _side_param(request))

        # ?unread=true -> only unread
        unread = request.query_params.get("unread")
        if unread and unread.lower() in ("1", "true", "yes"):
            notifications = notifications.filter(is_read=False)

        page = self.paginate_queryset(notifications)

        if page is not None:
            serializer = NotificationSerializer(
                page,
                many=True,
            )
            return self.get_paginated_response(serializer.data)

        serializer = NotificationSerializer(
            notifications,
            many=True,
        )

        return Response(serializer.data)

    def retrieve(self, request, *args, **kwargs):
        notification = self.get_object()

        serializer = NotificationSerializer(
            notification,
        )

        return Response(serializer.data)

    def destroy(self, request, *args, **kwargs):
        """
        Futa notification PERMANENTLY.

        User anafuta kabisa — record inaondolewa kwenye DB,
        hairudishwi kwenye trash.
        """
        notification = self.get_object()

        # Hard delete — ondoa kabisa DB.
        # `hard_delete()` ni instance method (SoftDeleteModel), inaita
        # super().delete() — hivyo inafuta kabisa, sio soft.
        notification.hard_delete()

        return Response(
            {"detail": "Arifa imefutwa kabisa."},
            status=status.HTTP_200_OK,
        )

    @action(
        detail=True,
        methods=["post"],
        url_path="read",
    )
    def mark_read(self, request, pk=None):
        notification = self.get_object()

        mark_notification_as_read(
            notification=notification,
            user=request.user,
        )

        serializer = NotificationSerializer(
            notification,
        )

        return Response(
            serializer.data,
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["post"],
        url_path="read-all",
    )
    def mark_all_read(self, request):
        updated_count = mark_all_notifications_as_read(
            user=request.user,
            audience=_audience_param(request),
        )

        return Response(
            {
                "ok": True,
                "detail": "Arifa zote zimesomwa.",
                "updated_count": updated_count,
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["delete"],
        url_path="clear-all",
    )
    def clear_all(self, request):
        qs = self.get_queryset()
        audience = request.query_params.get("audience")
        if audience:
            qs = qs.filter(audience=audience.lower())
        ids = list(qs.values_list("pk", flat=True))
        count = len(ids)
        if ids:
            Notification.objects.filter(pk__in=ids).hard_delete()
        return Response(
            {"ok": True, "detail": f"Arifa {count} zimefutwa kabisa.",
             "deleted_count": count},
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["get"],
        url_path="admin-feed",
        permission_classes=[IsAdminWith2FA],
    )
    def admin_feed(self, request):
        """GET /api/notifications/admin-feed/ — all admin-audience items."""
        qs = (
            Notification.objects
            .filter(
                recipient=request.user,
                audience=Notification.Audience.ADMIN,
            )
            .order_by("-created_at")
        )
        page = self.paginate_queryset(qs)
        serializer = NotificationSerializer(
            page if page is not None else qs, many=True,
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @action(
        detail=False,
        methods=["get"],
        url_path="trash",
    )
    def trash(self, request):
        """
        Archive ya notifications zilizo soft-deleted.

        NOTE: Kwa sasa destroy() inafanya hard delete, hivyo trash
        itakuwa tupu kwa kawaida. Hii inabaki kwa mabadiliko ya baadaye
        kama tutarudisha soft delete kwa baadhi ya notifications.
        """
        # Only the owner's deleted notifications, unless the caller is
        # an admin who explicitly wants the global view (?scope=all).
        if request.user.is_staff and request.query_params.get("scope") == "all":
            qs = Notification.all_objects.filter(is_deleted=True)
        else:
            qs = Notification.all_objects.filter(
                recipient=request.user, is_deleted=True,
            )
        page = self.paginate_queryset(qs)
        serializer = NotificationSerializer(
            page if page is not None else qs, many=True,
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @action(
        detail=False,
        methods=["get"],
        url_path="unread-count",
    )
    def unread_count(self, request):
        # Cache PER-USER (key ina user id). Inafutwa kila mtumiaji anaposoma/
        # kufuta/kuunda arifa na na signals (apps/notifications/signals.py);
        # arifa zinazoundwa kwa bulk zinasubiri UNREAD_TTL.
        audience = _audience_param(request)
        side = _side_param(request)
        key = unread_key(request.user.id, audience, side)
        count = cache.get(key)
        if count is None:
            count = get_unread_notification_count(
                user=request.user,
                audience=audience,
                side=side,
            )
            cache.set(key, count, UNREAD_TTL)

        return Response(
            {
                "unread_count": count,
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["get"],
        url_path="unread",
    )
    def unread(self, request):
        notifications = (
            self.get_queryset()
            .filter(is_read=False)
            .order_by("-created_at")
        )
        audience = _audience_param(request)
        if audience:
            notifications = notifications.filter(audience=audience)
        notifications = filter_by_side(notifications, _side_param(request))

        page = self.paginate_queryset(notifications)

        if page is not None:
            serializer = NotificationSerializer(
                page,
                many=True,
            )
            return self.get_paginated_response(serializer.data)

        serializer = NotificationSerializer(
            notifications,
            many=True,
        )

        return Response(serializer.data)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"priority/(?P<priority>[^/.]+)",
    )
    def by_priority(self, request, priority=None):
        valid_priorities = {
            choice[0]
            for choice in Notification.Priority.choices
        }

        priority = priority.upper()

        if priority not in valid_priorities:
            return Response(
                {
                    "detail": "Kipaumbele cha arifa si sahihi."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        notifications = (
            self.get_queryset()
            .filter(priority=priority)
            .order_by("-created_at")
        )

        page = self.paginate_queryset(notifications)

        if page is not None:
            serializer = NotificationSerializer(
                page,
                many=True,
            )
            return self.get_paginated_response(serializer.data)

        serializer = NotificationSerializer(
            notifications,
            many=True,
        )

        return Response(serializer.data)