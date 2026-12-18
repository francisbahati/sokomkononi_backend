# apps/banners/views.py
from apps.core.permissions import IsAdminOrReadOnly as IsAdminOrReadOnly2FA
from apps.core.admin_2fa import IsAdminWith2FA, is_staff_with_2fa
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.cache import InvalidateCacheOnWrite, cached_list
from apps.credits.services import consume_credit

from .models import BannerAd, Campaign
from .serializers import (
    BannerAdCreateSerializer,
    BannerAdSerializer,
    CampaignSerializer,
)


IsAdminOrReadOnly = IsAdminOrReadOnly2FA


def _anonymous_only(view, request):
    """
    Cache ni kwa wageni tu: watumiaji walioingia wanaona pia banners zao
    wenyewe (Q(seller=user)), na staff wanaona zote.
    """
    return not request.user.is_authenticated


class BannerAdViewSet(InvalidateCacheOnWrite, viewsets.ModelViewSet):
    queryset = BannerAd.objects.select_related("listing", "seller", "package")
    serializer_class = BannerAdSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    # create / pay / cancel / update zinafuta cache. Malipo yanayothibitishwa
    # na webhook/Celery (nje ya viewset hii) yanasubiri TTL ya sekunde 60.
    invalidate_prefixes = ("banner_ads",)

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return BannerAd.objects.none()

        user = self.request.user
        qs = BannerAd.objects.select_related("listing", "seller", "package")

        # Public filter: active, haijapausiwa, haijaisha.
        public_filter = Q(
            active=True,
            paused_by_admin=False,
            expires_at__gt=timezone.now(),
        )

        if not user or not user.is_authenticated:
            return qs.filter(public_filter)

        # Admin anaona ZOTE (paused, cancelled, expired) — admin panel
        # inahitaji kuona paused ili ku-resume.
        if user.is_staff:
            return qs

        if self.action in ("destroy", "partial_update", "update"):
            return qs.filter(seller=user)

        return qs.filter(Q(seller=user) | public_filter).distinct()

    @cached_list("banner_ads", ttl=60, allow=_anonymous_only)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        serializer = BannerAdCreateSerializer(
            data=request.data, context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        from .services import create_banner_ad

        banner = create_banner_ad(
            listing_id=serializer.validated_data["listing"],
            seller=request.user,
            package=serializer.validated_data.get("package"),
        )

        return Response(
            BannerAdSerializer(banner, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(
        detail=False,
        methods=["get"],
        url_path=r"status/(?P<listing_id>\d+)",
        permission_classes=[permissions.IsAuthenticated],
    )
    def listing_status(self, request, listing_id=None):
        from apps.listings.models import Listing

        listing = Listing.objects.filter(pk=listing_id).first()
        if not listing:
            return Response(
                {"detail": "Tangazo halipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if request.user.id != listing.seller_id and not request.user.is_staff:
            return Response(
                {"detail": "Huna ruhusa."},
                status=status.HTTP_403_FORBIDDEN,
            )

        ads = (
            BannerAd.objects
            .filter(listing=listing)
            .select_related("package")
            .order_by("-created_at")
        )
        active = ads.filter(
            active=True,
            paused_by_admin=False,
            expires_at__gt=timezone.now(),
        ).first()
        pending = ads.filter(payment_status="PENDING").first()

        return Response({
            "listing_id": listing.id,
            "has_active": bool(active),
            "active": BannerAdSerializer(active).data if active else None,
            "has_pending": bool(pending),
            "pending": BannerAdSerializer(pending).data if pending else None,
            "can_create_new": not active and not pending,
        })

    @action(
        detail=True,
        methods=["post"],
        url_path="cancel",
        permission_classes=[permissions.IsAuthenticated],
    )
    def cancel(self, request, pk=None):
        banner = BannerAd.objects.filter(pk=pk).first()
        if not banner:
            return Response(
                {"detail": "Haipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if banner.seller_id != request.user.id and not request.user.is_staff:
            return Response(
                {"detail": "Huna ruhusa."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if banner.payment_status != "PENDING":
            return Response(
                {"detail": f"Haiwezi kufutwa. Status: {banner.payment_status}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        banner.payment_status = "CANCELLED"
        banner.active = False
        banner.save(update_fields=["payment_status", "active"])

        return Response({
            "detail": "Banner imefutwa.",
            "banner": BannerAdSerializer(banner, context={"request": request}).data,
        })

    @action(detail=True, methods=["post"], url_path="pay")
    def pay(self, request, pk=None):
        banner = BannerAd.objects.filter(pk=pk).first()
        if not banner:
            return Response(
                {"detail": "Haipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if banner.seller_id != request.user.id:
            return Response(
                {"detail": "Huna ruhusa."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if banner.payment_status == "PAID":
            return Response({
                "payment_status": "SUCCESS",
                "via": "already_paid",
                "banner": BannerAdSerializer(
                    banner, context={"request": request}
                ).data,
            }, status=status.HTTP_200_OK)

        payment_reference = (request.data.get("payment_reference") or "").strip()

        # FREE
        if payment_reference == "free":
            try:
                from apps.advertisement_fees.models import AdvertisementFeeConfig
                cfg = AdvertisementFeeConfig.get_solo()
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "Advertisement fee lookup failed — refusing free"
                )
                return Response(
                    {"detail": "Imeshindwa kuthibitisha ada. Jaribu tena."},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

            if cfg is None or cfg.is_enabled:
                return Response(
                    {"detail": "Advertisement fee bado inatumika. Tumia malipo."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            import uuid

            hours = banner.package.duration_hours if banner.package else 168
            banner.payment_status = "PAID"
            banner.payment_reference = (
                f"free-{banner.pk}-{uuid.uuid4().hex[:12]}"
            )
            banner.paid_at = timezone.now()
            banner.active = True
            banner.expires_at = timezone.now() + timedelta(hours=hours)
            banner.save(update_fields=[
                "payment_status", "payment_reference",
                "paid_at", "active", "expires_at",
            ])

            return Response(
                {
                    "payment_status": "SUCCESS",
                    "via": "free",
                    "banner": BannerAdSerializer(
                        banner, context={"request": request}
                    ).data,
                },
                status=status.HTTP_200_OK,
            )

        # CREDITS
        if payment_reference == "credits":
            import uuid
            from django.db import transaction

            with transaction.atomic():
                if not consume_credit(user=request.user, service_key="ads"):
                    return Response(
                        {"detail": "Hakuna ads credits za kutosha."},
                        status=status.HTTP_402_PAYMENT_REQUIRED,
                    )
                hours = banner.package.duration_hours if banner.package else 168
                banner.payment_status = "PAID"
                banner.payment_reference = (
                    f"credits-{banner.pk}-{uuid.uuid4().hex[:12]}"
                )
                banner.paid_at = timezone.now()
                banner.active = True
                banner.expires_at = timezone.now() + timedelta(hours=hours)
                banner.save(update_fields=[
                    "payment_status", "payment_reference",
                    "paid_at", "active", "expires_at",
                ])
            return Response(
                {
                    "payment_status": "SUCCESS",
                    "via": "credits",
                    "banner": BannerAdSerializer(
                        banner, context={"request": request}
                    ).data,
                },
                status=status.HTTP_200_OK,
            )

        # FimiPay
        from .services import initiate_banner_payment
        data = initiate_banner_payment(
            banner=banner, user=request.user,
            payment_method=request.data.get("payment_method", "mobile"),
            phone=request.data.get("phone", ""),
        )
        return Response({
            "banner_id": banner.id,
            "payment_status": (data.get("payment_status") or "PENDING"),
            "fimipay": data,
        }, status=status.HTTP_201_CREATED)


class CampaignViewSet(viewsets.ModelViewSet):
    serializer_class = CampaignSerializer
    permission_classes = [IsAdminOrReadOnly]
    queryset = Campaign.objects.all()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Campaign.objects.none()
        # IsAdminOrReadOnly inaruhusu wote kusoma: wasio staff (2FA) wanaona
        # campaigns zinazotumika tu. Staff wanaona zote (ili waweze kuwasha
        # tena kupitia toggle).
        if is_staff_with_2fa(self.request):
            return Campaign.objects.all()
        return Campaign.objects.filter(active=True)

    @action(detail=True, methods=["post"], url_path="toggle")
    def toggle(self, request, pk=None):
        campaign = self.get_object()
        campaign.active = not campaign.active
        campaign.save(update_fields=["active", "updated_at"])
        return Response({"active": campaign.active})


class PromotionsAnalyticsView(viewsets.ViewSet):
    permission_classes = [IsAdminWith2FA]

    def list(self, request):
        now = timezone.now()
        results = {
            "boostedListings": [],
            "leadingListings": [],
            "advertisedListings": [],
            "reservedListings": [],
            "successFeeDeals": [],
            "listingFeeTransactions": [],
            "counts": {
                "boosted": 0,
                "leading": 0,
                "advertised": 0,
                "reserved": 0,
                "successFee": 0,
                "listingFee": 0,
                "campaigns": 0,
                "totalActive": 0,
            },
            "topPromotedSellers": [],
            "source": "api",
        }

        # Boosted
        try:
            from apps.boosting.models import ListingBoost
            boosts = (
                ListingBoost.objects
                .filter(
                    status=ListingBoost.BoostStatus.ACTIVE,
                    expires_at__gt=now,
                )
                .select_related("listing", "seller", "package")
                .order_by("-created_at")[:100]
            )
            results["boostedListings"] = [
                {
                    "id": b.listing_id,
                    "promotionId": b.id,
                    "listingId": b.listing_id,
                    "title": b.listing.title if b.listing else "",
                    "category": getattr(b.listing.category, "slug", "") if b.listing else "",
                    "seller_name": b.seller.name if b.seller else "",
                    "amount": float(b.amount or 0),
                    "daysRemaining": max(0, (b.expires_at - now).days) if b.expires_at else 0,
                    "date": b.created_at.isoformat() if b.created_at else None,
                    "paused_by_admin": bool(getattr(b, "paused_by_admin", False)),
                    "promotionType": "boost",
                }
                for b in boosts
            ]
            results["counts"]["boosted"] = len(results["boostedListings"])
        except Exception:
            pass

        # Leading
        try:
            from apps.leading_fees.models import ListingLeading
            leadings = (
                ListingLeading.objects
                .filter(
                    status=ListingLeading.Status.ACTIVE,
                    expires_at__gt=now,
                )
                .select_related("listing", "seller", "package")
                .order_by("-created_at")[:100]
            )
            results["leadingListings"] = [
                {
                    "id": l.listing_id,
                    "promotionId": l.id,
                    "listingId": l.listing_id,
                    "title": l.listing.title if l.listing else "",
                    "category": getattr(l.listing.category, "slug", "") if l.listing else "",
                    "seller_name": l.seller.name if l.seller else "",
                    "amount": float(l.price or 0),
                    "daysRemaining": max(0, (l.expires_at - now).days) if l.expires_at else 0,
                    "date": l.created_at.isoformat() if l.created_at else None,
                    "paused_by_admin": bool(getattr(l, "paused_by_admin", False)),
                    "promotionType": "leading",
                }
                for l in leadings
            ]
            results["counts"]["leading"] = len(results["leadingListings"])
        except Exception:
            pass

        # Advertised — active=True zote (paused pia) ili admin aweze ku-resume
        try:
            banners = (
                BannerAd.objects
                .filter(active=True, expires_at__gt=now)
                .select_related("listing", "seller", "package")
                .order_by("-created_at")[:100]
            )
            results["advertisedListings"] = [
                {
                    "id": b.listing_id,
                    "promotionId": b.id,
                    "listingId": b.listing_id,
                    "title": b.listing_title or "",
                    "category": b.category or "",
                    "seller_name": b.seller_name or "",
                    "amount": float(b.amount or 0),
                    "daysRemaining": max(0, (b.expires_at - now).days) if b.expires_at else 0,
                    "date": b.created_at.isoformat() if b.created_at else None,
                    "expiresAt": b.expires_at.isoformat() if b.expires_at else None,
                    "paused_by_admin": bool(getattr(b, "paused_by_admin", False)),
                    "promotionType": "advertise",
                }
                for b in banners
            ]
            results["counts"]["advertised"] = len(results["advertisedListings"])
        except Exception:
            pass

        # Success Fee
        try:
            from apps.finance.models import SuccessFeePayment
            fees = (
                SuccessFeePayment.objects
                .filter(payment_status="PAID")
                .select_related("user")
                .order_by("-created_at")[:100]
            )
            results["successFeeDeals"] = [
                {
                    "id": s.id,
                    "title": f"Report download — {s.user.name if s.user else ''}",
                    "seller_name": s.user.name if s.user else "",
                    "amount": float(s.amount or 0),
                    "date": s.created_at.isoformat() if s.created_at else None,
                }
                for s in fees
            ]
            results["counts"]["successFee"] = len(results["successFeeDeals"])
        except Exception:
            pass

        # Listing Fee
        try:
            from apps.listings.models import ListingFee
            listing_fees = (
                ListingFee.objects
                .filter(payment_status="PAID")
                .select_related("listing", "seller")
                .order_by("-created_at")[:100]
            )
            results["listingFeeTransactions"] = [
                {
                    "id": lf.id,
                    "title": lf.listing.title if lf.listing else "",
                    "seller_name": lf.seller.name if lf.seller else "",
                    "amount": float(lf.amount or 0),
                    "date": lf.paid_at.isoformat() if lf.paid_at else lf.created_at.isoformat(),
                }
                for lf in listing_fees
            ]
            results["counts"]["listingFee"] = len(results["listingFeeTransactions"])
        except Exception:
            pass

        # Campaigns
        try:
            results["counts"]["campaigns"] = Campaign.objects.filter(
                active=True,
            ).count()
        except Exception:
            pass

        results["counts"]["totalActive"] = (
            results["counts"]["boosted"]
            + results["counts"]["leading"]
            + results["counts"]["advertised"]
        )

        return Response(results)