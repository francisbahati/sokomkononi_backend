from django.shortcuts import get_object_or_404

from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response


from apps.core.cache import InvalidateCacheOnWrite, cached_list
from apps.core.permissions import IsAdminUser  # noqa: E402
from apps.accounts.models import User
from .models import AppStoreLinks, PlatformPolicy, Webhook, ContactInfo
from .serializers import (
    AppStoreLinksSerializer,
    PlatformPolicySerializer,
    WebhookSerializer,
    ContactInfoSerializer,
)


class WebhookViewSet(viewsets.GenericViewSet):
    serializer_class = WebhookSerializer
    permission_classes = [IsAdminUser]

    def get_queryset(self):
        return Webhook.objects.all()

    def list(self, request):
        return Response(WebhookSerializer(self.get_queryset(), many=True).data)

    def create(self, request):
        serializer = WebhookSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="toggle")
    def toggle(self, request, pk=None):
        obj = self.get_object()
        obj.active = not obj.active
        obj.save(update_fields=["active"])
        return Response(WebhookSerializer(obj).data)

    def destroy(self, request, pk=None):
        obj = self.get_object()
        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="webhook.deleted",
                target="Webhook",
                target_id=obj.id,
                params={"name": f"event={obj.event} url={obj.url}"},
            )
        except Exception:
            pass
        obj.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AppStoreLinksView(InvalidateCacheOnWrite, viewsets.ViewSet):
    serializer_class = AppStoreLinksSerializer
    invalidate_prefixes = ("system_settings",)

    def get_permissions(self):
        if self.action == "list":
            return [permissions.AllowAny()]
        return [IsAdminUser()]

    @cached_list("system_settings", ttl=300)
    def list(self, request):
        obj, _ = AppStoreLinks.objects.get_or_create(pk=1)
        return Response(AppStoreLinksSerializer(obj).data)

    def create(self, request):
        obj, _ = AppStoreLinks.objects.get_or_create(pk=1)
        serializer = AppStoreLinksSerializer(
            obj, data=request.data, partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(AppStoreLinksSerializer(obj).data)


class PlatformPolicyView(InvalidateCacheOnWrite, viewsets.ViewSet):
    serializer_class = PlatformPolicySerializer
    invalidate_prefixes = ("system_settings",)

    def get_permissions(self):
        if self.action == "list":
            return [permissions.AllowAny()]
        return [IsAdminUser()]

    @cached_list("system_settings", ttl=300)
    def list(self, request):
        obj, _ = PlatformPolicy.objects.get_or_create(pk=1)
        return Response(PlatformPolicySerializer(obj).data)

    def create(self, request):
        obj, _ = PlatformPolicy.objects.get_or_create(pk=1)
        serializer = PlatformPolicySerializer(
            obj, data=request.data, partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class ContactInfoView(InvalidateCacheOnWrite, viewsets.ViewSet):
    serializer_class = ContactInfoSerializer
    invalidate_prefixes = ("system_settings",)

    def get_permissions(self):
        if self.action == "list":
            return [permissions.AllowAny()]
        return [IsAdminUser()]

    @cached_list("system_settings", ttl=300)
    def list(self, request):
        obj, _ = ContactInfo.objects.get_or_create(pk=1)
        return Response(ContactInfoSerializer(obj).data)

    def create(self, request):
        obj, _ = ContactInfo.objects.get_or_create(pk=1)
        serializer = ContactInfoSerializer(
            obj, data=request.data, partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(ContactInfoSerializer(obj).data)