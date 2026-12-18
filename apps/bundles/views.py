from apps.core.permissions import IsAdminOrReadOnly as IsAdminOrReadOnly2FA
from django.core.cache import cache
from django.db import transaction
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.admin_2fa import is_staff_with_2fa
from apps.core.cache import InvalidateCacheOnWrite, cached_list

from .models import Bundle, BundlePurchase
from .serializers import (
    BundlePurchaseCreateSerializer,
    BundlePurchaseSerializer,
    BundleSerializer,
)
from .services import create_purchase, initiate_purchase_payment
from .stats import aggregate_purchase_rows


# Staff/superuser + 2FA (angalia apps/core/admin_2fa.py)
IsAdminOrReadOnly = IsAdminOrReadOnly2FA


def _public_only(view, request):
    """Staff wenye 2FA wanapata takwimu za manunuzi, hivyo hawa-cache."""
    return not is_staff_with_2fa(request)


def _attach_purchase_stats(items):
    """
    Ongeza kwa kila bundle: purchasesCount, creditsIssued, creditsIssuedByService
    (manunuzi YALIYOLIPWA tu). Query MOJA kwa bundles zote kwenye ukurasa.
    """
    ids = [i.get("id") for i in items if i.get("id") is not None]
    rows = (
        BundlePurchase.objects
        .filter(bundle_id__in=ids, status=BundlePurchase.Status.PAID)
        .values_list("bundle_id", "credits_snapshot")
        .iterator()
    )
    stats = aggregate_purchase_rows(rows)
    for item in items:
        s = stats.get(item.get("id"))
        item["purchasesCount"] = s["purchases"] if s else 0
        item["creditsIssued"] = s["creditsTotal"] if s else 0
        item["creditsIssuedByService"] = s["creditsByService"] if s else {}
    return items


class BundleViewSet(InvalidateCacheOnWrite, viewsets.ModelViewSet):
    serializer_class = BundleSerializer
    permission_classes = [IsAdminOrReadOnly]
    # create / update / toggle / destroy zinafuta cache.
    invalidate_prefixes = ("bundles",)

    def get_queryset(self):
        qs = Bundle.objects.all()
        if is_staff_with_2fa(self.request):
            return qs
        return qs.filter(active=True)

    @cached_list("bundles", ttl=900, allow=_public_only)
    def list(self, request):
        qs = self.get_queryset()
        type_filter = request.query_params.get("type")
        if type_filter:
            qs = qs.filter(type=type_filter.upper())
        page = self.paginate_queryset(qs)
        data = list(
            BundleSerializer(page if page is not None else qs, many=True).data
        )
        # Takwimu za manunuzi ni za admin tu (zenye 2FA); watumiaji hawazioni.
        if is_staff_with_2fa(request):
            _attach_purchase_stats(data)
        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)

    # Majibu ya create/update/toggle yawe na takwimu pia (si 0 hadi hydrate ijayo).
    def create(self, request, *args, **kwargs):
        resp = super().create(request, *args, **kwargs)
        if is_staff_with_2fa(request):
            _attach_purchase_stats([resp.data])
        return resp

    def update(self, request, *args, **kwargs):  # inajumuisha partial_update
        resp = super().update(request, *args, **kwargs)
        if is_staff_with_2fa(request):
            _attach_purchase_stats([resp.data])
        return resp

    def destroy(self, request, *args, **kwargs):
        from django.db.models import ProtectedError
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response({"detail": "Kifurushi kinatumika."}, status=409)

    @action(detail=True, methods=["post"], url_path="toggle")
    def toggle(self, request, pk=None):
        obj = self.get_object()
        obj.active = not obj.active
        obj.save(update_fields=["active", "updated_at"])
        data = dict(BundleSerializer(obj).data)
        if is_staff_with_2fa(request):
            _attach_purchase_stats([data])
        return Response(data)


class BundlePurchaseViewSet(viewsets.GenericViewSet):
    serializer_class = BundlePurchaseSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = BundlePurchase.objects.select_related("bundle")
        if is_staff_with_2fa(self.request):
            return qs
        return qs.filter(user=self.request.user)

    def list(self, request):
        qs = self.get_queryset()
        page = self.paginate_queryset(qs)
        serializer = BundlePurchaseSerializer(
            page if page is not None else qs, many=True,
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    def retrieve(self, request, pk=None):
        return Response(BundlePurchaseSerializer(self.get_object()).data)

    def create(self, request):
        serializer = BundlePurchaseCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        purchase = create_purchase(
            user=request.user,
            bundle=serializer.validated_data["bundle"],
        )
        return Response(
            BundlePurchaseSerializer(purchase).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="pay")
    def pay(self, request, pk=None):
        purchase = self.get_object()
        if purchase.user_id != request.user.id and not is_staff_with_2fa(request):
            return Response({"detail": "Huna ruhusa."}, status=status.HTTP_403_FORBIDDEN)

        # Credits path — canonical contract across every pay endpoint.
        payment_reference = (request.data.get("payment_reference") or "").strip()
        if payment_reference == "credits":
            import uuid
            from apps.credits.services import consume_credit
            from .services import mark_purchase_paid

            with transaction.atomic():
                if not consume_credit(user=request.user, service_key="bundle"):
                    return Response(
                        {"detail": "Hakuna bundle credits za kutosha."},
                        status=status.HTTP_402_PAYMENT_REQUIRED,
                    )
                ref = f"credits-{purchase.pk}-{uuid.uuid4().hex[:12]}"
                purchase = mark_purchase_paid(
                    purchase=purchase, payment_reference=ref,
                )
            return Response({
                "purchase_id": purchase.id,
                "payment_status": "SUCCESS",
                "via": "credits",
                "fimipay": None,
                "purchase": BundlePurchaseSerializer(purchase).data,
            }, status=status.HTTP_200_OK)

        # Idempotency — same key -> same response, no double trigger.
        idem_key = request.META.get("HTTP_IDEMPOTENCY_KEY")
        idem_cache_key = (
            f"bundle_pay:{purchase.id}:{idem_key}" if idem_key else None
        )
        if idem_cache_key:
            cached = cache.get(idem_cache_key)
            if cached:
                return Response(cached, status=status.HTTP_200_OK)

        data = initiate_purchase_payment(
            purchase=purchase, user=request.user,
            payment_method=request.data.get("payment_method", "mobile"),
            phone=request.data.get("phone", ""),
        )
        payload = {
            "purchase_id": purchase.id,
            "payment_status": (data.get("payment_status") or "PENDING"),
            "fimipay": data,
        }
        if idem_cache_key:
            cache.set(idem_cache_key, payload, timeout=600)
        return Response(payload, status=status.HTTP_201_CREATED)
