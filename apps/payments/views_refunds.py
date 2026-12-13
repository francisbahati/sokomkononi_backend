# apps/payments/views_refunds.py
"""
RefundViewSet — admin anaweza kuona na kushughulikia refunds.
"""
from django.db import transaction
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.admin_2fa import IsAdminWith2FA
from apps.core.permissions import IsAdminUser

from .models import Refund
from .serializers import RefundSerializer
from .refunds import (
    mark_refund_completed,
    mark_refund_failed,
    refund_promotion,
)


class RefundViewSet(viewsets.ReadOnlyModelViewSet):
    """
    GET    /api/payments/refunds/              → list (admin)
    GET    /api/payments/refunds/{id}/         → detail
    POST   /api/payments/refunds/{id}/complete/ → mark COMPLETED
    POST   /api/payments/refunds/{id}/fail/    → mark FAILED
    POST   /api/payments/refunds/listing-fee/   → unda refund ya ada
           Body: { listing_id, reason }
    """
    serializer_class = RefundSerializer
    permission_classes = [IsAdminUser]
    queryset = Refund.objects.select_related("user", "processed_by")

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter.upper())

        promotion_type = self.request.query_params.get("promotion_type")
        if promotion_type:
            qs = qs.filter(promotion_type=promotion_type.upper())

        user_id = self.request.query_params.get("user")
        if user_id:
            qs = qs.filter(user_id=user_id)

        return qs

    def list(self, request):
        qs = self.get_queryset()
        page = self.paginate_queryset(qs)
        serializer = RefundSerializer(
            page if page is not None else qs, many=True,
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    def retrieve(self, request, pk=None):
        refund = self.get_object()
        return Response(RefundSerializer(refund).data)

    @action(
        detail=False, methods=["post"], url_path="listing-fee",
        permission_classes=[IsAdminWith2FA],
    )
    def listing_fee(self, request):
        from apps.listings.models import ListingFee

        try:
            listing_id = int(request.data.get("listing_id"))
        except (TypeError, ValueError):
            return Response(
                {"detail": "listing_id inahitajika."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        reason = (request.data.get("reason") or "").strip()
        if len(reason) < 5:
            return Response(
                {"detail": "Sababu inahitajika (herufi 5+)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            # Kufunga rekodi ya ada kunazuia refund mbili kwa mbio.
            fee = (
                ListingFee.objects
                .select_for_update()
                .filter(listing_id=listing_id)
                .first()
            )
            if fee is None:
                return Response(
                    {"detail": "Tangazo hili halina ada."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            refund = refund_promotion(fee, "listing_fee", reason=reason)

        if refund is None:
            return Response(
                {"detail": (
                    "Hakuna pesa ya kurudisha: ada haijalipwa, imesharudishwa, "
                    "au ililipwa kwa credits/bure."
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            RefundSerializer(refund).data, status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="complete")
    def complete(self, request, pk=None):
        refund = self.get_object()
        admin_note = (request.data.get("admin_note") or "").strip()
        method = request.data.get("method")

        refund = mark_refund_completed(
            refund,
            processed_by=request.user,
            admin_note=admin_note,
            method=method,
        )

        return Response(RefundSerializer(refund).data)

    @action(detail=True, methods=["post"], url_path="fail")
    def fail(self, request, pk=None):
        refund = self.get_object()
        if refund.status == Refund.Status.COMPLETED:
            return Response(
                {"detail": "Refund imekwisha kulipwa; haiwezi kuwekwa Imeshindwa."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        admin_note = (request.data.get("admin_note") or "").strip()

        refund = mark_refund_failed(refund, admin_note=admin_note)

        return Response(RefundSerializer(refund).data)