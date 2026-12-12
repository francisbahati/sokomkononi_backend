from django.db.models import ProtectedError
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.response import Response

from .admin_2fa import is_staff_with_2fa, require_admin_2fa


class InUseConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "Haiwezi kufutwa — inatumika mahali pengine."
    default_code = "protected"


class SoftDeleteViewSetMixin:
    staff_can_restore_any = True

    def perform_destroy(self, instance):
        reason = ""
        if hasattr(self.request, "data") and isinstance(self.request.data, dict):
            reason = self.request.data.get("reason", "")
        try:
            instance.delete(by=self.request.user, reason=reason)
        except ProtectedError:
            # Inatokea tu kwa model zenye soft_delete_enabled = False
            # (hard delete) ambazo zina watoto wa PROTECT.
            raise InUseConflict()

    def _can_restore(self, instance):
        user = self.request.user
        if is_staff_with_2fa(self.request) and self.staff_can_restore_any:
            return True
        owner_field = getattr(self, "owner_field", "seller")
        owner_id = getattr(instance, f"{owner_field}_id", None)
        return owner_id == user.id

    @action(detail=True, methods=["post"], url_path="restore")
    def restore(self, request, pk=None):
        instance = get_object_or_404(
            self.get_queryset_with_deleted(), pk=pk,
        )

        if not self._can_restore(instance):
            raise PermissionDenied(
                "Huna ruhusa ya kurejesha kitu hiki."
            )

        instance.restore()
        return Response(
            self.get_serializer(instance).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["get"], url_path="trash")
    def trash(self, request):
        if not request.user.is_staff:
            raise PermissionDenied(
                "Ni wasimamizi pekee wanaoweza kuona kikapu."
            )
        require_admin_2fa(request)

        qs = self.get_queryset_with_deleted().filter(is_deleted=True)
        page = self.paginate_queryset(qs)
        serializer = self.get_serializer(
            page if page is not None else qs, many=True,
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    def get_queryset_with_deleted(self):
        model = getattr(self, "model", None)
        if model is None:
            model = self.queryset.model
        return model.all_objects.all()
