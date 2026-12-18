# ============================================================
# apps/listings/views.py
# ============================================================

import logging
from django.utils.translation import gettext as _

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import (
    Case, Count, DateTimeField, F, ProtectedError, Q, When,
)
from django.shortcuts import get_object_or_404
from django.utils import timezone

from django_filters.rest_framework import DjangoFilterBackend

from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from apps.core.admin_2fa import IsAdminWith2FA
from rest_framework import filters, permissions, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import IsAuthenticated

from apps.core.mixins import SoftDeleteViewSetMixin
from apps.core.cache import InvalidateCacheOnWrite, cached_list
from apps.credits.services import consume_credit

from .models import (
    BusinessDetails,
    EquipmentDetails,
    LandDetails,
    Listing,
    ListingFee,
    ListingImage,
    PropertyDetails,
    VehicleDetails,
)

from .permissions import (
    IsOwnerOrAdmin,
    IsVerifiedUser,
)

from .serializers import (
    AdminPendingListingSerializer,
    BusinessDetailsSerializer,
    EquipmentDetailsSerializer,
    LandDetailsSerializer,
    ListingDetailSerializer,
    ListingFeePaymentSerializer,
    ListingFeeSerializer,
    ListingImageSerializer,
    ListingListSerializer,
    ListingRejectionSerializer,
    ListingWriteSerializer,
    PropertyDetailsSerializer,
    VehicleDetailsSerializer,
)

from .services.listing_fee import create_listing_fee

from .services.listing_moderation import (
    approve_listing,
    reject_listing,
    request_edit_listing,
    request_payment_listing,
    finalize_approval_listing,
    notify_admins_listing_submitted,
)

from .views_helpers import require_int_listing_id
from .filters import ListingFilter
from django.core.files.base import ContentFile
from apps.core.watermark import add_watermark
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt

from .ownership import get_owned_or_public_listing

logger = logging.getLogger(__name__)


def _anonymous_only(view, request):
    """
    Cache ni kwa wageni tu. Watumiaji walioingia wanaona pia matangazo yao
    wenyewe, na serializer inaonyesha seller_phone/email na taarifa za ada
    kwa mmiliki/staff — hivyo hawapaswi kushiriki cache.
    """
    return not request.user.is_authenticated

# ============================================================================
# CATEGORY SLUGS
# ============================================================================

CATEGORY_SLUGS = {
    "property": "nyumba-majengo",
    "land": "viwanja-mashamba",
    "vehicle": "magari",
    "business": "biashara-zinazouzwa",
    "equipment": "mashine-heavy-equipment",
}

# Hali ambazo tangazo linaweza kulipiwa ada (uamuzi wa mmiliki): web
# 'pending_payment' ni DRAFT au PENDING_PAYMENT kwenye backend.
# Lazima ilingane na _payable_states() kwenye services/listing_payment.py.
FEE_PAYABLE_STATUSES = (
    Listing.Status.APPROVED_PENDING_PAYMENT,
    Listing.Status.DRAFT,
    Listing.Status.PENDING_PAYMENT,
)

def review_status(listing):
    """Hali ya foleni ya admin: ada iliyolipwa haiombwi tena."""
    paid = ListingFee.objects.filter(
        listing=listing,
        payment_status=ListingFee.PaymentStatus.PAID,
    ).exists()
    return (
        Listing.Status.PAID_PENDING_APPROVAL
        if paid else Listing.Status.PENDING_APPROVAL
    )


def requeue_for_review(listing, user):
    """Mmiliki akibadilisha maudhui ya tangazo LIVE/PAUSED, lirudi kwa admin."""
    if user.is_staff:
        return
    new_status = review_status(listing)
    updated = Listing.objects.filter(
        pk=listing.pk,
        status__in=(Listing.Status.LIVE, Listing.Status.PAUSED),
    ).update(
        status=new_status,
        updated_at=timezone.now(),
    )
    if updated:
        listing.status = new_status
        notify_admins_listing_submitted(listing)


def _reserved_times_subquery():
    """
    Idadi ya reservations za listing (sawa na serializers._reserved_times)
    kama annotation moja — inaondoa query moja kwa kila listing kwenye list.
    """
    from django.db.models import IntegerField, OuterRef, Subquery
    from django.db.models.functions import Coalesce
    from apps.transactions.models import Reservation

    counted = (
        Reservation.objects
        .filter(transaction__listing_id=OuterRef("pk"))
        .filter(
            Q(payment_status__in=[
                Reservation.PaymentStatus.PAID,
                Reservation.PaymentStatus.REFUNDED,
            ])
            | Q(status__in=[
                Reservation.Status.ACTIVE,
                Reservation.Status.EXPIRED,
                Reservation.Status.COMPLETED,
            ])
        )
        .order_by()
        .values("transaction__listing_id")
        .annotate(c=Count("pk"))
        .values("c")[:1]
    )
    return Coalesce(
        Subquery(counted, output_field=IntegerField()), 0,
    )


# ============================================================================
# LISTING VIEWSET
# ============================================================================

@extend_schema_view(
    list=extend_schema(
        summary="Orodha ya matangazo",
        description="Huonyesha matangazo yanayopatikana.",
    ),
    retrieve=extend_schema(
        summary="Angalia tangazo",
        description="Huonyesha taarifa kamili za tangazo.",
    ),
    create=extend_schema(
        summary="Weka tangazo",
        description=(
            "Mtumiaji aliyethibitishwa anaweza kuunda tangazo. "
            "Muuzaji anawekwa moja kwa moja kutoka kwenye akaunti."
        ),
        examples=[
            OpenApiExample(
                "Mfano wa tangazo",
                value={
                    "category_id": 1,
                    "title": "Nyumba nzuri ya vyumba 4 Dar es Salaam",
                    "description": (
                        "Nyumba nzuri yenye vyumba vinne, "
                        "maegesho na huduma muhimu."
                    ),
                    "price": "350000000.00",
                    "location": "Mikocheni, Dar es Salaam",
                },
                request_only=True,
            )
        ],
    ),
    update=extend_schema(summary="Badilisha tangazo"),
    partial_update=extend_schema(summary="Badilisha sehemu ya tangazo"),
    destroy=extend_schema(
        summary="Futa/hifadhi tangazo",
        description=(
            "Tangazo huwekwa kwenye kikapu kwa siku 90. "
            "Muuzaji anaweza kulirejesha kabla ya muda kuisha. "
            "Admin anaweza kufuta kabisa kwa `?hard=true`."
        ),
    ),
)
@method_decorator(csrf_exempt, name="dispatch")

class ListingViewSet(
    InvalidateCacheOnWrite, SoftDeleteViewSetMixin, viewsets.ModelViewSet,
):
    owner_field = "seller"
    staff_can_restore_any = True
    # Mabadiliko yanayofanyika nje ya viewset hii (admin approve, Celery,
    # reservations, malipo) yanafidiwa na TTL ya sekunde 60.
    invalidate_prefixes = ("listings",)

    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]

    # `ids=1,2,3` (max 200) — inatumiwa na frontend kupakia listings
    # zilizotazamiwa/zilizohifadhiwa kwa request MOJA. Visibility bado
    # inadhibitiwa na get_queryset().
    filterset_class = ListingFilter

    search_fields = [
        "title",
        "description",
        "location",
    ]

    ordering_fields = [
        "created_at",
        "price",
        "views_count",
    ]

    # Leading inahesabiwa TU kama leading_until ni ya baadaye (angalia
    # get_queryset: `_leading_active`). Leading iliyoisha haipandishi tena.
    ordering = [F("_leading_active").desc(nulls_last=True), "-created_at"]

    queryset = Listing.objects.select_related(
        "seller",
        "seller__preferences",
        "category",
        "listing_fee",
    ).prefetch_related(
        "images",
        "property_details",
        "land_details",
        "vehicle_details",
        "business_details",
        "equipment_details",
    )

    def get_queryset(self):
        queryset = super().get_queryset().annotate(
            _leading_active=Case(
                When(leading_until__gt=timezone.now(), then=F("leading_until")),
                default=None,
                output_field=DateTimeField(),
            ),
        )
        if self.action == "list":
            queryset = queryset.annotate(
                reserved_times_annot=_reserved_times_subquery(),
            )
        user = self.request.user

        public_statuses = [
            Listing.Status.LIVE,
            Listing.Status.RESERVED,
            Listing.Status.SOLD,
        ]

        if not user.is_authenticated:
            return queryset.filter(status__in=public_statuses)

        if user.is_staff:
            return queryset

        return queryset.filter(
            Q(status__in=public_statuses) | Q(seller=user)
        ).distinct()

    def get_serializer_class(self):
        if self.action == "list":
            return ListingListSerializer

        if self.action == "retrieve":
            return ListingDetailSerializer

        return ListingWriteSerializer

    def get_permissions(self):
        # `permission_classes` za @action hazitumiki ukirudisha orodha hapa,
        # kwa hiyo kila action nyeti inawekwa wazi.
        if self.action in ["list", "retrieve", "similar"]:
            permission_classes = [permissions.AllowAny]
        elif self.action == "create":
            permission_classes = [IsVerifiedUser]
        elif self.action == "disapprove":
            permission_classes = [IsAdminWith2FA]
        elif self.action == "publish":
            permission_classes = [IsVerifiedUser, IsOwnerOrAdmin]
        else:
            permission_classes = [IsOwnerOrAdmin]

        return [permission() for permission in permission_classes]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        instance = serializer.instance
        instance.refresh_from_db()
        data = ListingDetailSerializer(
            instance, context={"request": request},
        ).data

        fee = getattr(instance, "listing_fee", None)
        if fee is not None:
            data["payment"] = {
                "required": True,
                "amount": str(fee.amount),
                "amount_display": f"TZS {fee.amount:,.0f}",
                "currency": "TZS",
                "status": fee.payment_status,
                "listing_id": instance.id,
                "pay_endpoint": f"/api/listings/{instance.id}/fee/pay/",
            }
        else:
            data["payment"] = {
                "required": False,
                "amount": None,
                "amount_display": None,
                "currency": "TZS",
                "status": "NOT_CONFIGURED",
                "listing_id": instance.id,
                "pay_endpoint": f"/api/listings/{instance.id}/fee/pay/",
            }

        return Response(data, status=status.HTTP_201_CREATED)

    def perform_create(self, serializer):
        listing = serializer.save(
            seller=self.request.user,
            status=Listing.Status.DRAFT,
        )

        try:
            from .services.listing_fee import (
                create_listing_fee,
                create_unconfigured_fee_placeholder,
                ListingFeeNotConfigured,
            )

            try:
                create_listing_fee(listing)
            except ListingFeeNotConfigured:
                # Seller aendelee; admin anakumbushwa kuweka ada ya kundi.
                create_unconfigured_fee_placeholder(listing)
            listing.status = Listing.Status.PENDING_PAYMENT
            listing.save(update_fields=["status", "updated_at"])

        except Exception as exc:
            logger.exception(
                "Auto-fee computation failed for listing %s: %s",
                listing.pk, exc,
            )

    # Mabadiliko ya maudhui haya kwenye tangazo LIVE/PAUSED yanarudisha tangazo
    # kwa admin kukaguliwa tena.
    REVIEW_FIELDS = (
        "title", "description", "price", "category", "attributes", "location",
    )

    def perform_update(self, serializer):
        instance = serializer.instance

        if self.request.user.is_staff:
            serializer.save()
            return

        if instance.status in (
            Listing.Status.RESERVED,
            Listing.Status.SOLD,
        ) and any(
            k in ("title", "price") and getattr(instance, k) != v
            for k, v in serializer.validated_data.items()
        ):
            raise ValidationError({
                "detail": (
                    "Huwezi kubadilisha bei au jina la tangazo lenye "
                    "reservation au lililouzwa."
                ),
                "code": "LISTING_LOCKED",
            })

        changed = any(
            k in self.REVIEW_FIELDS and getattr(instance, k, None) != v
            for k, v in serializer.validated_data.items()
        )
        obj = serializer.save(seller=instance.seller)

        if changed:
            requeue_for_review(obj, self.request.user)

    # Cache ya orodha kwa wageni tu (sekunde 60).
    @cached_list("listings", ttl=60, allow=_anonymous_only)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    # retrieve HAIJAWEKWA kwenye cache: inaongeza views_count na ina `payment`.
    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        user = request.user

        should_count = True
        if user.is_authenticated and (
            user.id == instance.seller_id or user.is_staff
        ):
            should_count = False

        if should_count:
            Listing.objects.filter(pk=instance.pk).update(
                views_count=F("views_count") + 1
            )
            instance.refresh_from_db(fields=["views_count"])

        data = self.get_serializer(instance).data

        fee = getattr(instance, "listing_fee", None)
        if not (
            user.is_authenticated
            and (user.id == instance.seller_id or user.is_staff)
        ):
            data["payment"] = None
        elif fee is not None:
            data["payment"] = {
                "required": True,
                "amount": str(fee.amount),
                "amount_display": f"TZS {fee.amount:,.0f}",
                "currency": "TZS",
                "status": fee.payment_status,
                "listing_id": instance.id,
                "pay_endpoint": f"/api/listings/{instance.id}/fee/pay/",
            }
        elif getattr(instance, "status", "") in (
            "DRAFT", "PENDING_PAYMENT", "REJECTED",
        ):
            data["payment"] = {
                "required": False,
                "amount": None,
                "amount_display": None,
                "currency": "TZS",
                "status": "NOT_CONFIGURED",
                "listing_id": instance.id,
                "pay_endpoint": f"/api/listings/{instance.id}/fee/pay/",
            }
        else:
            data["payment"] = None

        return Response(data)

    @action(
        detail=True,
        methods=["get"],
        url_path="similar",
        permission_classes=[permissions.AllowAny],
    )
    @cached_list("listings", ttl=300, allow=_anonymous_only)
    def similar(self, request, pk=None):
        listing = self.get_object()

        base = Listing.objects.filter(
            category=listing.category,
            status=Listing.Status.LIVE,
        ).exclude(
            pk=listing.pk,
        ).select_related(
            "seller", "category",
        ).prefetch_related(
            "images",
        )

        results = []

        qs = base
        if listing.location:
            location_keyword = listing.location.split(",")[0].strip()
            if location_keyword:
                qs = qs.filter(location__icontains=location_keyword)

        if listing.price:
            try:
                price = float(listing.price)
                qs = qs.filter(
                    price__gte=price * 0.7,
                    price__lte=price * 1.3,
                )
            except (TypeError, ValueError):
                pass

        results = list(qs.order_by("-is_featured", "-created_at")[:8])

        if not results and listing.price:
            try:
                price = float(listing.price)
                qs2 = base.filter(
                    price__gte=price * 0.7,
                    price__lte=price * 1.3,
                )
                results = list(
                    qs2.order_by("-is_featured", "-created_at")[:8]
                )
            except (TypeError, ValueError):
                pass

        if not results:
            results = list(
                base.order_by("-is_featured", "-created_at")[:8]
            )

        serializer = ListingListSerializer(
            results, many=True, context={"request": request},
        )
        return Response(serializer.data)

    
   # ═══════════════════════════════════════════════════════════════════
   # PUBLISH
   # ═══════════════════════════════════════════════════════════════════
    @action(
        detail=True,
        methods=["post"],
        url_path="publish",
        permission_classes=[IsVerifiedUser, IsOwnerOrAdmin],
    )
    def publish(self, request, pk=None):
        listing = self.get_object()
        self.check_object_permissions(request, listing)

        already_submitted = (
            Listing.Status.PENDING_APPROVAL,
            Listing.Status.PAID_PENDING_APPROVAL,
        )

        def _already(l):
            return Response(
                {
                    "detail": _("Tangazo tayari limewasilishwa kwa admin."),
                    "code": "ALREADY_SUBMITTED",
                    "listing_id": l.id,
                    "status": l.status,
                },
                status=status.HTTP_200_OK,
            )

        if listing.status in already_submitted:
            return _already(listing)

        if listing.status not in (
            Listing.Status.DRAFT,
            Listing.Status.PENDING_PAYMENT,
            Listing.Status.REJECTED,
            Listing.Status.NEEDS_EDIT,
        ):
            return Response(
                {
                    "detail": _("Tangazo haliwezi kuwasilishwa katika hali hii."),
                    "code": "INVALID_STATUS",
                    "status": listing.status,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            locked = Listing.objects.select_for_update().get(pk=listing.pk)
            if locked.status in already_submitted:  # double-click / mbio
                return _already(locked)
            locked.status = review_status(locked)
            locked.rejection_reason = ""
            locked.save(update_fields=["status", "rejection_reason", "updated_at"])
            notify_admins_listing_submitted(locked)

        return Response(
            {
                "detail": _(
                    "Tangazo limewasilishwa kwa admin kukagua. "
                    "Utapata taarifa kuhusu malipo baada ya kukaguliwa."
                ),
                "code": "SUBMITTED",
                "listing_id": locked.id,
                "status": locked.status,
            },
            status=status.HTTP_200_OK,
        )

    # ═══════════════════════════════════════════════════════════════════
    # DISAPPROVE (admin only)
    # ═══════════════════════════════════════════════════════════════════
    @extend_schema(
        request=ListingRejectionSerializer,
        responses={200: ListingDetailSerializer},
    )
    @action(
        detail=True, methods=["post"], url_path="disapprove",
        permission_classes=[IsAdminWith2FA],
    )
    def disapprove(self, request, pk=None):
        listing = self.get_object()

        if listing.status == Listing.Status.RESERVED:
            return Response(
                {
                    "detail": (
                        "Tangazo lina reservation. Shughulikia reservation "
                        "ya mnunuzi kwanza."
                    ),
                    "code": "LISTING_RESERVED",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if listing.status not in (
            Listing.Status.LIVE,
            Listing.Status.PENDING_APPROVAL,
            Listing.Status.PAID_PENDING_APPROVAL,
        ):
            return Response(
                {"detail": f"Tangazo halipo kwenye hali inayoweza kukataliwa. Hali: {listing.status}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = ListingRejectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        listing.status = Listing.Status.REJECTED
        listing.rejected_by = request.user
        listing.rejected_at = timezone.now()
        listing.rejection_reason = serializer.validated_data["rejection_reason"]
        listing.approved_by = None
        listing.approved_at = None
        listing.save(update_fields=[
            "status", "rejected_by", "rejected_at", "rejection_reason",
            "approved_by", "approved_at", "updated_at",
        ])

        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.disapproved",
                target="Listing",
                target_id=listing.id,
                params={
                    "name": listing.title,
                    "reason": listing.rejection_reason,
                },
            )
        except Exception:
            pass

        return Response(
            ListingDetailSerializer(listing, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )

    # ═══════════════════════════════════════════════════════════════════
    # PAUSE / UNPAUSE / MARK-SOLD
    # ═══════════════════════════════════════════════════════════════════
    @action(
        detail=True, methods=["post"], url_path="pause",
        permission_classes=[IsOwnerOrAdmin],
    )
    def pause(self, request, pk=None):
        listing = self.get_object()
        self.check_object_permissions(request, listing)

        if listing.status != Listing.Status.LIVE:
            return Response(
                {"detail": f"Hali ya sasa ni {listing.status}, si LIVE."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        listing.status = Listing.Status.PAUSED
        listing.save(update_fields=["status", "updated_at"])
        return Response(
            ListingDetailSerializer(listing, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )

    @action(
        detail=True, methods=["post"], url_path="unpause",
        permission_classes=[IsOwnerOrAdmin],
    )
    def unpause(self, request, pk=None):
        listing = self.get_object()
        self.check_object_permissions(request, listing)

        if listing.status != Listing.Status.PAUSED:
            return Response(
                {"detail": f"Hali ya sasa ni {listing.status}, si PAUSED."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        listing.status = Listing.Status.LIVE
        listing.save(update_fields=["status", "updated_at"])
        return Response(
            ListingDetailSerializer(listing, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )

    @action(
        detail=True, methods=["post"], url_path="mark-sold",
        permission_classes=[IsOwnerOrAdmin],
    )
    def mark_sold(self, request, pk=None):
        listing = self.get_object()
        self.check_object_permissions(request, listing)

        # Idempotent: ukaguzi wa SOLD lazima uwe KWANZA (awali ulikuwa baada
        # ya ukaguzi wa hali, hivyo tawi hili halikufikiwa kamwe na ombi la
        # pili lilipata 400).
        if listing.status == Listing.Status.SOLD:
            return Response(
                ListingDetailSerializer(
                    listing, context={"request": request},
                ).data,
                status=status.HTTP_200_OK,
            )

        if listing.status not in (
            Listing.Status.LIVE,
            Listing.Status.RESERVED,
            Listing.Status.PAUSED,
        ):
            return Response(
                {"detail": (
                    f"Hali ya sasa ni {listing.status}. "
                    "Inaweza kuwa SOLD tu kutoka LIVE, RESERVED, au PAUSED."
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )

        listing.status = Listing.Status.SOLD
        listing.save(update_fields=["status", "updated_at"])

        try:
            from apps.notifications.models import Notification
            from apps.notifications.services.notification import (
                create_notification_for_admins,
            )

            seller_name = (
                getattr(request.user, "name", "")
                or getattr(request.user, "email", "")
                or "Muuzaji"
            )

            create_notification_for_admins(
                notification_type=Notification.NotificationType.GENERAL,
                title=_("Mali Imemarkiwa kama Imepanda"),
                message=_(
                    '{seller} amemark tangazo "{title}" kama SOLD '
                    "(imeshauzwa)."
                ).format(seller=seller_name, title=listing.title),
                related_object_type="listings.Listing",
                related_object_id=listing.id,
                action_url=(
                    f"/smk-control-9x7k/users/{listing.seller_id}"
                    f"?tab=listings&filter=sold"
                ),
                priority=Notification.Priority.NORMAL,
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "Failed to notify admins about sold listing %s", listing.pk,
            )

        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.marked_sold",
                target="Listing",
                target_id=listing.id,
                params={"name": listing.title},
            )
        except Exception:
            pass

        return Response(
            ListingDetailSerializer(listing, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )

        # ========================================================================
    # DESTROY - soft delete (default) au hard delete (admin)
    # ========================================================================
    def destroy(self, request, *args, **kwargs):
        listing = self.get_object()

        is_hard = request.query_params.get(
            "hard", "false"
        ).lower() in ("true", "1", "yes")

        if (
            not request.user.is_staff
            and listing.status == Listing.Status.RESERVED
        ):
            return Response(
                {
                    "detail": (
                        "Tangazo lenye reservation haliwezi kufutwa."
                    ),
                    "code": "LISTING_RESERVED",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not (request.user.is_staff and is_hard):
            listing.delete(
                by=request.user,
                reason=request.data.get("reason", "") if isinstance(
                    request.data, dict
                ) else "",
            )
            return Response(
                {
                    "detail": (
                        "Tangazo limewekwa kwenye kikapu. "
                        "Litaondolewa kabisa baada ya siku 90."
                    )
                },
                status=status.HTTP_200_OK,
            )

        # ==================================================================
        # HARD DELETE
        # ==================================================================
        try:
            with transaction.atomic():
                # 1. ListingFee (PROTECT)
                ListingFee.objects.filter(listing=listing).delete()

                # 2. Leads
                try:
                    from apps.leads.models import Lead

                    lead_ids = list(
                        Lead._base_manager
                        .filter(listing=listing)
                        .values_list("pk", flat=True)
                    )

                    for lead_id in lead_ids:
                        lead = Lead._base_manager.get(pk=lead_id)
                        if hasattr(lead, "hard_delete"):
                            lead.hard_delete()
                        else:
                            Lead._base_manager.filter(pk=lead_id).delete()

                    remaining = Lead._base_manager.filter(
                        listing=listing
                    ).count()
                    if remaining:
                        raise RuntimeError(
                            f"Leads {remaining} zinarejelea tangazo hili bado."
                        )
                except ImportError:
                    logger.warning(
                        "[listings] leads app not available, skipping"
                    )

                # 3. Transaction chain
                try:
                    from apps.transactions.models import (
                        Transaction,
                        Reservation,
                        InspectionPeriod,
                    )

                    tx_ids = list(
                        Transaction._base_manager
                        .filter(listing=listing)
                        .values_list("id", flat=True)
                    )

                    if tx_ids:
                        InspectionPeriod._base_manager.filter(
                            transaction_id__in=tx_ids,
                        ).delete()

                        Reservation._base_manager.filter(
                            transaction_id__in=tx_ids,
                        ).delete()

                        Transaction._base_manager.filter(
                            listing=listing,
                        ).delete()
                except ImportError:
                    logger.warning(
                        "[listings] transactions app not available, skipping"
                    )

                # 4. DealRoom
                try:
                    from apps.deals.models import DealRoom

                    DealRoom._base_manager.filter(
                        listing=listing,
                    ).delete()
                except ImportError:
                    logger.warning(
                        "[listings] deals app not available, skipping"
                    )

                # 5. Related models
                related_fields = [
                    "images",
                    "boosts",
                    "waiting_list_entries",
                    "saved_by",
                    "search_matches",
                    "banner_ads",
                    "leading_purchases",
                ]

                for field_name in related_fields:
                    manager = getattr(listing, field_name, None)
                    if manager is None:
                        continue
                    try:
                        for obj in manager.all():
                            if hasattr(obj, "hard_delete"):
                                obj.hard_delete()
                            else:
                                obj.delete()
                    except Exception as exc:
                        logger.warning(
                            "[listings] delete %s for listing %s failed: %s",
                            field_name, listing.id, exc,
                        )
                        raise

                # 6. Details (one-to-one)
                detail_fields = [
                    "property_details",
                    "land_details",
                    "vehicle_details",
                    "business_details",
                    "equipment_details",
                ]
                for field_name in detail_fields:
                    try:
                        obj = getattr(listing, field_name)
                    except Exception:
                        obj = None
                    if obj is not None:
                        obj.delete()

                # 7. Hatimaye: hard delete listing
                listing.hard_delete()

        except ProtectedError as exc:
            protected = list(getattr(exc, "protected_objects", []))
            logger.error(
                "[listings] ProtectedError on hard_delete for %s: %s",
                listing.id, protected,
            )
            return Response(
                {
                    "detail": (
                        "Imeshindwa kufuta: kuna rekodi "
                        f"{len(protected)} zinazorejelea tangazo hili."
                    ),
                    "protected_objects": [str(o) for o in protected],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:
            logger.exception(
                "[listings] hard_delete failed for %s: %s",
                listing.id, exc,
            )
            return Response(
                {"detail": f"Imeshindwa kufuta: {exc}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {"detail": "Tangazo limefutwa kabisa."},
            status=status.HTTP_204_NO_CONTENT,
        )


# ============================================================================
# REUSABLE CATEGORY DETAILS VIEWSET
# ============================================================================

class CategoryDetailsViewSet(viewsets.ModelViewSet):

    lookup_url_kwarg = "listing_id"

    detail_model = None
    detail_serializer = None
    required_category_slug = None
    already_exists_message = "Maelezo tayari yapo."
    created_message = "Maelezo yameongezwa."
    deleted_message = "Maelezo yamefutwa."

    queryset = PropertyDetails.objects.none()

    def get_serializer_class(self):
        return self.detail_serializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            if self.detail_model is not None:
                return self.detail_model.objects.none()
            return PropertyDetails.objects.none()

        listing = self.get_listing()
        return self.detail_model.objects.filter(listing=listing)

    def get_permissions(self):
        if self.action == "retrieve":
            return [permissions.AllowAny()]
        return [IsVerifiedUser(), IsOwnerOrAdmin()]

    def get_listing(self):
        return get_object_or_404(
            Listing.objects.select_related("seller", "category"),
            pk=self.kwargs[self.lookup_url_kwarg],
        )

    def check_owner(self, listing):
        if self.request.user.is_staff:
            return True
        return listing.seller_id == self.request.user.id

    def validate_listing_category(self, listing):
        if listing.category.slug != self.required_category_slug:
            return Response(
                {"detail": (
                    f"Tangazo hili si la kundi {self.required_category_slug}."
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return None

    def create(self, request, *args, **kwargs):
        listing = self.get_listing()

        if not self.check_owner(listing):
            return Response(
                {"detail": (
                    "Huna ruhusa ya kubadilisha "
                    "taarifa za tangazo ambalo si lako."
                )},
                status=status.HTTP_403_FORBIDDEN,
            )

        category_error = self.validate_listing_category(listing)
        if category_error:
            return category_error

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                if self.detail_model.objects.filter(
                    listing=listing,
                ).exists():
                    raise IntegrityError("already_exists")
                serializer.save(listing=listing)
                requeue_for_review(listing, request.user)
        except IntegrityError:
            return Response(
                {"detail": self.already_exists_message},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED,
        )

    def retrieve(self, request, *args, **kwargs):
        listing = self.get_listing()

        if not request.user.is_authenticated:
            if listing.status not in [
                Listing.Status.LIVE,
                Listing.Status.RESERVED,
                Listing.Status.SOLD,
            ]:
                return Response(
                    {"detail": "Tangazo halipatikani."},
                    status=status.HTTP_404_NOT_FOUND,
                )
        elif not (
            request.user.is_staff
            or listing.seller_id == request.user.id
            or listing.status in [
                Listing.Status.LIVE,
                Listing.Status.RESERVED,
                Listing.Status.SOLD,
            ]
        ):
            return Response(
                {"detail": "Tangazo halipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )

        obj = get_object_or_404(self.detail_model, listing=listing)
        serializer = self.get_serializer(obj)
        return Response(serializer.data)

    def update(self, request, *args, **kwargs):
        return self._update_details(request, partial=False)

    def partial_update(self, request, *args, **kwargs):
        return self._update_details(request, partial=True)

    def _update_details(self, request, partial):
        listing = self.get_listing()

        if not self.check_owner(listing):
            return Response(
                {"detail": (
                    "Huna ruhusa ya kubadilisha "
                    "taarifa za tangazo ambalo si lako."
                )},
                status=status.HTTP_403_FORBIDDEN,
            )

        obj = get_object_or_404(self.detail_model, listing=listing)

        serializer = self.get_serializer(
            obj, data=request.data, partial=partial,
        )
        serializer.is_valid(raise_exception=True)
        changed = any(
            getattr(obj, k, None) != v
            for k, v in serializer.validated_data.items()
        )
        serializer.save()
        if changed:
            requeue_for_review(listing, request.user)

        return Response(serializer.data)

    def destroy(self, request, *args, **kwargs):
        listing = self.get_listing()

        if not self.check_owner(listing):
            return Response(
                {"detail": "Huna ruhusa ya kufuta taarifa hizi."},
                status=status.HTTP_403_FORBIDDEN,
            )

        obj = get_object_or_404(self.detail_model, listing=listing)
        obj.delete()
        requeue_for_review(listing, request.user)

        return Response(
            {"detail": self.deleted_message},
            status=status.HTTP_200_OK,
        )


# ============================================================================
# PROPERTY / LAND / VEHICLE / BUSINESS / EQUIPMENT
# ============================================================================

class PropertyDetailsViewSet(CategoryDetailsViewSet):
    detail_model = PropertyDetails
    detail_serializer = PropertyDetailsSerializer
    required_category_slug = CATEGORY_SLUGS["property"]
    queryset = PropertyDetails.objects.none()

    already_exists_message = (
        "Maelezo ya nyumba/jengo tayari yameongezwa kwenye tangazo hili."
    )
    deleted_message = "Maelezo ya nyumba/jengo yamefutwa."


class LandDetailsViewSet(CategoryDetailsViewSet):
    detail_model = LandDetails
    detail_serializer = LandDetailsSerializer
    required_category_slug = CATEGORY_SLUGS["land"]
    queryset = LandDetails.objects.none()

    already_exists_message = (
        "Maelezo ya ardhi tayari yameongezwa kwenye tangazo hili."
    )
    deleted_message = "Maelezo ya ardhi yamefutwa."


class VehicleDetailsViewSet(CategoryDetailsViewSet):
    detail_model = VehicleDetails
    detail_serializer = VehicleDetailsSerializer
    required_category_slug = CATEGORY_SLUGS["vehicle"]
    queryset = VehicleDetails.objects.none()

    already_exists_message = (
        "Maelezo ya gari tayari yameongezwa kwenye tangazo hili."
    )
    deleted_message = "Maelezo ya gari yamefutwa."


class BusinessDetailsViewSet(CategoryDetailsViewSet):
    detail_model = BusinessDetails
    detail_serializer = BusinessDetailsSerializer
    required_category_slug = CATEGORY_SLUGS["business"]
    queryset = BusinessDetails.objects.none()

    already_exists_message = (
        "Maelezo ya biashara tayari yameongezwa kwenye tangazo hili."
    )
    deleted_message = "Maelezo ya biashara yamefutwa."


class EquipmentDetailsViewSet(CategoryDetailsViewSet):
    detail_model = EquipmentDetails
    detail_serializer = EquipmentDetailsSerializer
    required_category_slug = CATEGORY_SLUGS["equipment"]
    queryset = EquipmentDetails.objects.none()

    already_exists_message = (
        "Maelezo ya mashine tayari yameongezwa kwenye tangazo hili."
    )
    deleted_message = "Maelezo ya mashine yamefutwa."


# ============================================================================
# LISTING IMAGE VIEWSET
# ============================================================================

@extend_schema_view(
    list=extend_schema(summary="Orodha ya picha za tangazo"),
    retrieve=extend_schema(summary="Angalia picha ya tangazo"),
    create=extend_schema(
        summary="Ongeza picha kwenye tangazo",
        request={"multipart/form-data": ListingImageSerializer},
    ),
    partial_update=extend_schema(summary="Badilisha taarifa za picha"),
    destroy=extend_schema(summary="Futa picha ya tangazo"),
)
class ListingImageViewSet(viewsets.ModelViewSet):

    serializer_class = ListingImageSerializer
    parser_classes = [MultiPartParser, FormParser]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    queryset = ListingImage.objects.none()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ListingImage.objects.none()

        listing_id, err = require_int_listing_id(self.kwargs.get("listing_id"))
        if err:
            return ListingImage.objects.none()
        listing = get_object_or_404(Listing, pk=listing_id)
        user = self.request.user

        if user.is_authenticated and user.is_staff:
            return ListingImage.objects.filter(listing=listing).order_by(
                "ordering", "created_at",
            )

        if user.is_authenticated and listing.seller_id == user.id:
            return ListingImage.objects.filter(listing=listing).order_by(
                "ordering", "created_at",
            )

        if listing.status in [
            Listing.Status.LIVE,
            Listing.Status.RESERVED,
            Listing.Status.SOLD,
        ]:
            return ListingImage.objects.filter(listing=listing).order_by(
                "ordering", "created_at",
            )

        return ListingImage.objects.none()

    def get_permissions(self):
        if self.action in ["list", "retrieve"]:
            permission_classes = [permissions.AllowAny]
        else:
            permission_classes = [IsVerifiedUser, IsOwnerOrAdmin]
        return [permission() for permission in permission_classes]

    def create(self, request, *args, **kwargs):
        listing_id, err = require_int_listing_id(kwargs.get("listing_id"))
        if err:
            return err
        listing = get_object_or_404(Listing, pk=listing_id)

        if (
            not request.user.is_staff
            and listing.seller_id != request.user.id
        ):
            return Response(
                {"detail": (
                    "Huna ruhusa ya kuongeza picha kwenye "
                    "tangazo ambalo si lako."
                )},
                status=status.HTTP_403_FORBIDDEN,
            )

        image = request.FILES.get("image")
        if not image:
            return Response(
                {"detail": "Picha inahitajika."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed_types = ["image/jpeg", "image/png", "image/webp"]
        if image.content_type not in allowed_types:
            return Response(
                {"detail": (
                    "Aina ya picha hairuhusiwi. "
                    "Tumia JPG, PNG au WEBP."
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )

        max_size = 5 * 1024 * 1024
        if image.size > max_size:
            return Response(
                {"detail": "Picha haiwezi kuzidi ukubwa wa 5 MB."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        is_primary = request.data.get("is_primary", False)
        if isinstance(is_primary, str):
            is_primary = is_primary.lower() in ["true", "1", "yes"]

        try:
            ordering = int(request.data.get("ordering", 0))
        except (TypeError, ValueError):
            return Response(
                {"detail": "Ordering lazima iwe namba."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if ordering < 0:
            return Response(
                {"detail": "Ordering haiwezi kuwa chini ya sifuri."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ✅ Watermark "SokoMkononi.co.tz" kabla ya kuhifadhi. thumb/card/detail/large
        # zinatengenezwa kutoka `image`, kwa hiyo zote zinabeba watermark.
        # Ikishindwa, picha asili inahifadhiwa (upload isizuiliwe).
        try:
            marked = add_watermark(image)
            image = ContentFile(marked.getvalue(), name=image.name)
        except Exception:
            logger.exception(
                "Watermark failed for listing %s; saving original", listing.id,
            )

        with transaction.atomic():
            has_images = ListingImage.objects.filter(
                listing=listing,
            ).exists()

            if not has_images:
                is_primary = True

            if is_primary:
                ListingImage.objects.filter(
                    listing=listing, is_primary=True,
                ).update(is_primary=False)

            image_object = ListingImage.objects.create(
                listing=listing,
                image=image,
                is_primary=is_primary,
                ordering=ordering,
            )

        requeue_for_review(listing, request.user)

        return Response(
            self.get_serializer(image_object).data,
            status=status.HTTP_201_CREATED,
        )

    def partial_update(self, request, *args, **kwargs):
        image_object = self.get_object()
        listing = image_object.listing

        if (
            not request.user.is_staff
            and listing.seller_id != request.user.id
        ):
            return Response(
                {"detail": "Huna ruhusa ya kubadilisha picha ambalo si lako."},
                status=status.HTTP_403_FORBIDDEN,
            )

        is_primary = request.data.get("is_primary", None)
        ordering = request.data.get("ordering", None)

        if ordering is not None:
            try:
                ordering = int(ordering)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "Ordering lazima iwe namba."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if ordering < 0:
                return Response(
                    {"detail": "Ordering haiwezi kuwa chini ya sifuri."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        with transaction.atomic():
            if is_primary is not None:
                if isinstance(is_primary, str):
                    is_primary = is_primary.lower() in ["true", "1", "yes"]

                if is_primary:
                    ListingImage.objects.filter(
                        listing=listing, is_primary=True,
                    ).exclude(pk=image_object.pk).update(is_primary=False)
                    image_object.is_primary = True
                else:
                    if image_object.is_primary:
                        return Response(
                            {"detail": (
                                "Tangazo lazima liwe na angalau picha "
                                "moja kuu. Weka picha nyingine kuwa kuu "
                                "kwanza."
                            )},
                            status=status.HTTP_400_BAD_REQUEST,
                        )

            if ordering is not None:
                image_object.ordering = ordering

            image_object.save()

        return Response(
            self.get_serializer(image_object).data,
            status=status.HTTP_200_OK,
        )

    def destroy(self, request, *args, **kwargs):
        image_object = self.get_object()
        listing = image_object.listing

        if (
            not request.user.is_staff
            and listing.seller_id != request.user.id
        ):
            return Response(
                {"detail": "Huna ruhusa ya kufuta picha ambalo si lako."},
                status=status.HTTP_403_FORBIDDEN,
            )

        was_primary = image_object.is_primary

        with transaction.atomic():
            image_object.delete()

            if was_primary:
                next_image = (
                    ListingImage.objects
                    .filter(listing=listing)
                    .order_by("ordering", "created_at")
                    .first()
                )
                if next_image:
                    ListingImage.objects.filter(
                        listing=listing,
                    ).update(is_primary=False)
                    next_image.is_primary = True
                    next_image.save(update_fields=["is_primary"])

        requeue_for_review(listing, request.user)

        return Response(
            {"detail": "Picha imefutwa."},
            status=status.HTTP_200_OK,
        )


# ============================================================================
# LISTING FEE API
# ============================================================================

class ListingFeeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, listing_id):
        listing_id, err = require_int_listing_id(listing_id)
        if err:
            return err
        listing = get_owned_or_public_listing(request.user, listing_id)
        if not listing:
            return Response(
                {"detail": (
                    "Tangazo halipatikani. Kama ni lako, "
                    "fungua Mali Zangu na ujaribu tena."
                )},
                status=status.HTTP_404_NOT_FOUND,
            )

        if (
            not request.user.is_staff
            and listing.seller_id != request.user.id
        ):
            return Response(
                {"detail": "Huna ruhusa ya kuona ada ya tangazo hili."},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            listing_fee = ListingFee.objects.get(listing=listing)
        except ListingFee.DoesNotExist:
            try:
                from .services.listing_fee import (
                    create_listing_fee,
                    create_unconfigured_fee_placeholder,
                    ListingFeeNotConfigured,
                )
                try:
                    listing_fee = create_listing_fee(listing)
                except ListingFeeNotConfigured:
                    listing_fee = create_unconfigured_fee_placeholder(listing)
            except Exception as exc:
                logger.exception(
                    "Could not compute fee for listing %s: %s",
                    listing.pk, exc,
                )
                return Response(
                    {"detail": (
                        "Imeshindwa kuhesabu ada ya tangazo. "
                        "Wasiliana na msimamizi."
                    )},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        return Response(
            ListingFeeSerializer(
                listing_fee, context={"request": request},
            ).data,
            status=status.HTTP_200_OK,
        )


# ============================================================================
# LISTING FEE PAYMENT API
# ============================================================================

class ListingFeePaymentView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, listing_id):
        listing_id, err = require_int_listing_id(listing_id)
        if err:
            return err
        listing = get_owned_or_public_listing(request.user, listing_id)
        if not listing:
            return Response(
                {"detail": (
                    "Tangazo halipatikani. Kama ni lako, "
                    "fungua Mali Zangu na ujaribu tena."
                )},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not request.user.is_staff and listing.seller_id != request.user.id:
            return Response(
                {"detail": "Huna ruhusa ya kulipia ada ya tangazo hili."},
                status=status.HTTP_403_FORBIDDEN,
            )

        existing_fee = getattr(listing, "listing_fee", None)
        if (
            existing_fee is not None
            and existing_fee.payment_status == ListingFee.PaymentStatus.PAID
        ):
            # Ada imelipwa lakini tangazo limebaki nyuma: lisogeze.
            if listing.status in FEE_PAYABLE_STATUSES:
                listing.status = Listing.Status.PAID_PENDING_APPROVAL
                listing.save(update_fields=["status", "updated_at"])
            return Response(
                {
                    "detail": "Ada ya tangazo hili tayari imelipwa.",
                    "listing": {
                        "id": listing.id,
                        "status": listing.status,
                    },
                    "fee": {
                        "amount": str(existing_fee.amount),
                        "payment_status": existing_fee.payment_status,
                    },
                },
                status=status.HTTP_200_OK,
            )

        # Malipo yanaruhusiwa kwa APPROVED_PENDING_PAYMENT (admin ameomba
        # malipo) na kwa DRAFT/PENDING_PAYMENT (mmiliki ameruhusu kulipa mapema).
        if (
            listing.status not in FEE_PAYABLE_STATUSES
            and not request.user.is_staff
        ):
            return Response(
                {
                    "detail": (
                        "Admin bado hajakagua tangazo hili. "
                        "Utaombwa kulipa ada baada ya kukaguliwa."
                    ),
                    "code": "AWAITING_ADMIN_REVIEW",
                    "status": listing.status,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if existing_fee is None:
            try:
                from .services.listing_fee import (
                    create_listing_fee,
                    create_unconfigured_fee_placeholder,
                    ListingFeeNotConfigured,
                )
                try:
                    existing_fee = create_listing_fee(listing)
                except ListingFeeNotConfigured:
                    existing_fee = create_unconfigured_fee_placeholder(listing)
            except Exception as exc:
                logger.exception(
                    "Could not create fee for listing %s: %s",
                    listing.id, exc,
                )
                return Response(
                    {"detail": (
                        "Ada ya tangazo haijatengenezwa. "
                        "Wasiliana na msimamizi."
                    )},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        payment_reference = (
            request.data.get("payment_reference") or ""
        ).strip().lower()

        # ============================================================
        # PATH 1 — FREE
        # ============================================================
        if payment_reference == "free":
            if existing_fee.amount > 0:
                return Response(
                    {"detail": (
                        "Ada ya tangazo hili si sifuri. "
                        "Tafadhali lipia kiasi halisi."
                    )},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            from django.db import transaction as db_tx
            from .services.listing_fee import is_listing_fee_enabled
            # Ada imewashwa lakini kundi halina kanuni (rule=None): usiiweke
            # PAID — admin akumbushwe kuweka ada kabla ya kuidhinisha.
            fee_unconfigured = (
                existing_fee.rule_id is None and is_listing_fee_enabled()
            )
            with db_tx.atomic():
                if not fee_unconfigured:
                    existing_fee.payment_status = ListingFee.PaymentStatus.PAID
                    existing_fee.payment_reference = f"free-{listing.id}"
                    existing_fee.paid_at = timezone.now()
                    existing_fee.save(update_fields=[
                        "payment_status", "payment_reference", "paid_at",
                        "updated_at",
                    ])

                listing.status = (
                    Listing.Status.PAID_PENDING_APPROVAL
                    if listing.status in FEE_PAYABLE_STATUSES
                    and not fee_unconfigured
                    else Listing.Status.PENDING_APPROVAL
                )
                listing.save(update_fields=["status", "updated_at"])

            try:
                from apps.notifications.models import Notification
                from apps.notifications.services.notification import (
                    create_notification_for_admins,
                )
                create_notification_for_admins(
                    notification_type=Notification.NotificationType.LISTING_CREATED,
                    title=_("Tangazo tayari kwa idhini (bure)"),
                    message=_(
                        '"{title}" imewasilishwa bila ada.'
                    ).format(title=listing.title),
                    related_object_type="listings.Listing",
                    related_object_id=listing.id,
                    action_url="/smk-control-9x7k/moderation",
                )
            except Exception:
                logger.exception("admin notification for free listing failed")

            return Response(
                {
                    "message": "Tangazo limewasilishwa kwa admin.",
                    "listing": {"id": listing.id, "status": listing.status},
                    "via": "free",
                },
                status=status.HTTP_200_OK,
            )

        # ============================================================
        # PATH 2 — CREDITS
        # ============================================================
        if payment_reference == "credits":
            import uuid as _uuid
            from django.db import transaction as db_tx
            from apps.credits.services import consume_credit

            with db_tx.atomic():
                # Funga rekodi ya ada: ombi la pili (double-click) lisikate
                # credit nyingine.
                existing_fee = ListingFee.objects.select_for_update().get(
                    pk=existing_fee.pk,
                )
                if existing_fee.payment_status == ListingFee.PaymentStatus.PAID:
                    return Response(
                        {"detail": "Ada ya tangazo hili tayari imelipwa."},
                        status=status.HTTP_200_OK,
                    )

                if not consume_credit(user=request.user, service_key="listing"):
                    return Response(
                        {"detail": "Hakuna listing credits za kutosha."},
                        status=status.HTTP_402_PAYMENT_REQUIRED,
                    )

                ref = f"credits-{existing_fee.pk}-{_uuid.uuid4().hex[:12]}"
                existing_fee.payment_status = ListingFee.PaymentStatus.PAID
                existing_fee.payment_reference = ref
                existing_fee.paid_at = timezone.now()
                existing_fee.save(update_fields=[
                    "payment_status", "payment_reference", "paid_at",
                    "updated_at",
                ])

                # Credits → PAID_PENDING_APPROVAL (Chaguo B)
                listing.status = Listing.Status.PAID_PENDING_APPROVAL
                listing.save(update_fields=["status", "updated_at"])

            try:
                from apps.notifications.models import Notification
                from apps.notifications.services.notification import (
                    create_notification_for_admins,
                )
                create_notification_for_admins(
                    notification_type=Notification.NotificationType.LISTING_CREATED,
                    title=_("Tangazo tayari kwa idhini ya mwisho (credits)"),
                    message=_(
                        '"{title}" imelipwa kwa credits.'
                    ).format(title=listing.title),
                    related_object_type="listings.Listing",
                    related_object_id=listing.id,
                    action_url="/smk-control-9x7k/moderation",
                )
            except Exception:
                logger.exception("admin notification for credits listing failed")

            return Response(
                {
                    "message": "Malipo yamekamilika kwa credits.",
                    "listing": {"id": listing.id, "status": listing.status},
                    "via": "credits",
                },
                status=status.HTTP_200_OK,
            )

        # ============================================================
        # PATH 3 — FIMIPAY (default)
        # ============================================================
        try:
            from .services.listing_payment import initiate_listing_fee_payment
            data = initiate_listing_fee_payment(
                listing=listing,
                user=request.user,
                payment_method=request.data.get("payment_method", "mobile"),
                phone=request.data.get("phone", ""),
            )
        except DjangoValidationError as exc:
            return Response(
                {"detail": getattr(exc, "messages", [str(exc)])},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except ValidationError as exc:
            return Response(
                exc.detail if isinstance(exc.detail, dict)
                else {"detail": exc.detail},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {
                "message": "Malipo yameanzishwa. Angalia simu yako kuidhinisha.",
                "fimipay": data,
            },
            status=status.HTTP_201_CREATED,
        )

    # ============================================================================
# ADMIN — PENDING LISTINGS
# ============================================================================

class AdminPendingListingsView(GenericAPIView):
    """
    GET /api/listings/admin/pending/

    Chaguo B: Inarudisha listings katika:
      • PENDING_APPROVAL      — mpya, haijalipwa, admin anakagua kwanza
      • PAID_PENDING_APPROVAL — imelipwa, admin anaidhinisha mwisho
    """
    permission_classes = [IsAdminWith2FA]
    serializer_class = AdminPendingListingSerializer

    def get(self, request):
        listings = (
            Listing.objects
            .filter(
                status__in=[
                    Listing.Status.PENDING_APPROVAL,
                    Listing.Status.PAID_PENDING_APPROVAL,
                ],
            )
            .select_related("seller", "category", "listing_fee")
            .prefetch_related("images")
            .order_by("-created_at")
        )

        page = self.paginate_queryset(listings)
        serializer = AdminPendingListingSerializer(
            page if page is not None else listings,
            many=True,
            context={"request": request},
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)

        return Response(
            {"count": listings.count(), "results": serializer.data},
            status=status.HTTP_200_OK,
        )


# ============================================================================
# ADMIN — STATUS COUNTS (kwa tabs za Moderation)
# ============================================================================

class AdminListingStatusCountsView(APIView):
    """
    GET /api/admin/listings/status-counts/

    Idadi ya listings kwa kila tab ya Moderation, kwa query MOJA ya DB.
    Funguo ni zilezile za tabs za frontend (lowercase). `pending_payment`
    ni DRAFT + PENDING_PAYMENT (tab ya "Rasimu"); `all` ni jumla ya tabs zote
    zinazoonyeshwa. Listings zilizofutwa (soft-delete) hazihesabiwi.
    """
    permission_classes = [IsAdminWith2FA]

    def get(self, request):
        S = Listing.Status
        rows = Listing.objects.values("status").annotate(n=Count("id"))
        raw = {r["status"]: r["n"] for r in rows}

        counts = {
            "pending_approval": raw.get(S.PENDING_APPROVAL, 0),
            "paid_pending_approval": raw.get(S.PAID_PENDING_APPROVAL, 0),
            "approved_pending_payment": raw.get(S.APPROVED_PENDING_PAYMENT, 0),
            "needs_edit": raw.get(S.NEEDS_EDIT, 0),
            "live": raw.get(S.LIVE, 0),
            "reserved": raw.get(S.RESERVED, 0),
            "sold": raw.get(S.SOLD, 0),
            "expired": raw.get(S.EXPIRED, 0),
            "pending_payment": raw.get(S.DRAFT, 0) + raw.get(S.PENDING_PAYMENT, 0),
            "rejected": raw.get(S.REJECTED, 0),
        }
        counts["all"] = sum(counts.values())
        return Response(counts, status=status.HTTP_200_OK)


# ============================================================================
# ADMIN — APPROVE
# ============================================================================

class AdminApproveListingView(APIView):
    permission_classes = [IsAdminWith2FA]

    def post(self, request, listing_id):
        try:
            listing = approve_listing(
                listing_id=listing_id,
                admin_user=request.user,
            )
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Tangazo halijapatikana."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ValidationError as exc:
            detail = getattr(exc, "detail", str(exc))
            return Response(
                {"detail": detail},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.approved",
                target="Listing",
                target_id=listing.id,
                params={"name": listing.title},
            )
        except Exception:
            pass

        serializer = ListingDetailSerializer(
            listing, context={"request": request},
        )

        return Response(
            {
                "detail": "Tangazo limeidhinishwa na sasa linapatikana.",
                "listing": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================================
# ADMIN — REJECT
# ============================================================================

class AdminRejectListingView(APIView):
    permission_classes = [IsAdminWith2FA]

    def post(self, request, listing_id):
        serializer = ListingRejectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            listing = reject_listing(
                listing_id=listing_id,
                admin_user=request.user,
                rejection_reason=serializer.validated_data[
                    "rejection_reason"
                ],
            )
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Tangazo halijapatikana."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ValidationError as exc:
            detail = getattr(exc, "detail", str(exc))
            return Response(
                {"detail": detail},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.rejected",
                target="Listing",
                target_id=listing.id,
                params={
                    "name": listing.title,
                    "reason": serializer.validated_data.get("rejection_reason", ""),
                },
            )
        except Exception:
            pass

        response_serializer = ListingDetailSerializer(
            listing, context={"request": request},
        )

        return Response(
            {
                "detail": "Tangazo limekataliwa.",
                "listing": response_serializer.data,
            },
            status=status.HTTP_200_OK,
        )

# ============================================================================
# ADMIN — REQUEST EDIT (Chaguo B)
# ============================================================================

class AdminRequestEditListingView(APIView):
    """
    POST /api/listings/{id}/request-edit/
    Body: { reason }

    Admin ameomba uhariri. Listing inaenda NEEDS_EDIT.
    Seller anaona notification, anarekebisha, anawasilisha tena.
    """
    permission_classes = [IsAdminWith2FA]

    def post(self, request, listing_id):
        reason = (request.data.get("reason") or "").strip()
        try:
            listing = request_edit_listing(
                listing_id=listing_id,
                admin_user=request.user,
                reason=reason,
            )
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Tangazo halijapatikana."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ValidationError as exc:
            return Response(
                {"detail": getattr(exc, "detail", str(exc))},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.request_edit",
                target="Listing",
                target_id=listing.id,
                params={"name": listing.title, "reason": reason},
            )
        except Exception:
            pass

        return Response(
            {
                "detail": "Ombi la uhariri limetumwa kwa muuzaji.",
                "listing": ListingDetailSerializer(
                    listing, context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================================
# ADMIN — REQUEST PAYMENT (Chaguo B)
# ============================================================================

class AdminRequestPaymentListingView(APIView):
    """
    POST /api/listings/{id}/request-payment/
    Body: { reason? }

    Admin ameona listing ni nzuri. Listing inaenda
    APPROVED_PENDING_PAYMENT. Seller analipa.
    """
    permission_classes = [IsAdminWith2FA]

    def post(self, request, listing_id):
        reason = (request.data.get("reason") or "").strip()
        try:
            listing = request_payment_listing(
                listing_id=listing_id,
                admin_user=request.user,
                reason=reason,
            )
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Tangazo halijapatikana."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ValidationError as exc:
            return Response(
                {"detail": getattr(exc, "detail", str(exc))},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.request_payment",
                target="Listing",
                target_id=listing.id,
                params={"name": listing.title},
            )
        except Exception:
            pass

        return Response(
            {
                "detail": "Ombi la malipo limetumwa kwa muuzaji.",
                "listing": ListingDetailSerializer(
                    listing, context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================================
# ADMIN — FINALIZE APPROVAL (Chaguo B)
# ============================================================================

class AdminFinalizeApprovalView(APIView):
    """
    POST /api/listings/{id}/finalize-approval/

    Admin analidhinisha mwisho baada ya fee kulipwa.
    Listing inaenda LIVE.
    """
    permission_classes = [IsAdminWith2FA]

    def post(self, request, listing_id):
        try:
            listing = finalize_approval_listing(
                listing_id=listing_id,
                admin_user=request.user,
            )
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Tangazo halijapatikana."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ValidationError as exc:
            return Response(
                {"detail": getattr(exc, "detail", str(exc))},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.finalize_approved",
                target="Listing",
                target_id=listing.id,
                params={"name": listing.title},
            )
        except Exception:
            pass

        return Response(
            {
                "detail": "Tangazo limeidhinishwa na sasa liko hewani.",
                "listing": ListingDetailSerializer(
                    listing, context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================================
# ADMIN — ABANDONED DRAFTS
# ============================================================================

class AdminDraftListingsView(GenericAPIView):
    permission_classes = [IsAdminWith2FA]
    serializer_class = AdminPendingListingSerializer

    def get(self, request):
        try:
            hours = int(request.query_params.get("older_than_hours", 24))
        except (TypeError, ValueError):
            hours = 24
        cutoff = timezone.now() - __import__("datetime").timedelta(hours=hours)

        listings = (
            Listing.objects
            .filter(
                status__in=[
                    Listing.Status.DRAFT,
                    Listing.Status.PENDING_PAYMENT,
                ],
                updated_at__lt=cutoff,
            )
            .select_related("seller", "category")
            .prefetch_related("images")
            .order_by("updated_at")
        )

        page = self.paginate_queryset(listings)
        serializer = AdminPendingListingSerializer(
            page if page is not None else listings,
            many=True,
            context={"request": request},
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response({"count": listings.count(), "results": serializer.data})


# ============================================================================
# ADMIN — BULK MODERATION
# ============================================================================

class AdminBulkApproveView(APIView):
    permission_classes = [IsAdminWith2FA]

    def post(self, request):
        ids = request.data.get("ids") or []
        succeeded, failed = [], []
        for pk in ids:
            try:
                approve_listing(listing_id=pk, admin_user=request.user)
                succeeded.append(pk)
            except Exception as exc:
                failed.append({"id": pk, "error": str(exc)})
        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.bulk_approved",
                target="Listing",
                target_id=None,
                params={
                    "count": len(succeeded),
                    "ids": str(succeeded[:20]),
                },
            )
        except Exception:
            pass
        return Response({"succeeded": succeeded, "failed": failed})


class AdminBulkRejectView(APIView):
    permission_classes = [IsAdminWith2FA]

    def post(self, request):
        ids = request.data.get("ids") or []
        reason = (request.data.get("reason") or "").strip() or "Bulk rejection"
        succeeded, failed = [], []
        for pk in ids:
            try:
                reject_listing(
                    listing_id=pk,
                    admin_user=request.user,
                    rejection_reason=reason,
                )
                succeeded.append(pk)
            except Exception as exc:
                failed.append({"id": pk, "error": str(exc)})
        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.bulk_rejected",
                target="Listing",
                target_id=None,
                params={
                    "count": len(succeeded),
                    "ids": str(succeeded[:20]),
                },
            )
        except Exception:
            pass
        return Response({"succeeded": succeeded, "failed": failed})


class AdminBulkDeleteView(APIView):
    permission_classes = [IsAdminWith2FA]

    def post(self, request):
        ids = request.data.get("ids") or []
        reason = (request.data.get("reason") or "").strip() or "Bulk delete"
        succeeded, failed = [], []
        for pk in ids:
            listing = Listing.objects.filter(pk=pk).first()
            if not listing:
                failed.append({"id": pk, "error": "Not found"})
                continue
            try:
                listing.delete(by=request.user, reason=reason)
                succeeded.append(pk)
            except Exception as exc:
                failed.append({"id": pk, "error": str(exc)})
        try:
            from apps.audit.services.audit import log_action
            # ✅ Tumia params
            log_action(
                request=request,
                action="listing.bulk_deleted",
                target="Listing",
                target_id=None,
                params={
                    "count": len(succeeded),
                    "ids": str(succeeded[:20]),
                },
            )
        except Exception:
            pass
        return Response({"succeeded": succeeded, "failed": failed})


# ============================================================================
# SELLER — UNPAID LISTINGS
# ============================================================================

class MyUnpaidListingsView(GenericAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = ListingListSerializer

    def get(self, request):
        listings = (
            Listing.objects
            .filter(
                seller=request.user,
                status__in=[
                    Listing.Status.DRAFT,
                    Listing.Status.PENDING_PAYMENT,
                    Listing.Status.APPROVED_PENDING_PAYMENT,
                ],
            )
            .select_related("seller", "category", "listing_fee")
            .prefetch_related("images")
            .order_by("-created_at")
        )

        page = self.paginate_queryset(listings)
        serializer = ListingListSerializer(
            page if page is not None else listings,
            many=True,
            context={"request": request},
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)

        return Response({
            "count": listings.count(),
            "results": serializer.data,
        })