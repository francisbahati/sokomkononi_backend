# apps/core/admin_promotions/views.py
"""
Admin actions kwa promotions: pause, resume, cancel.
Inatumika kwa boost, leading, advertise, reservation.
"""
import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import IsAdminUser


# ============================================================
# MODEL MAP — kila promotion type ina model yake
# ============================================================
def _get_model(type_key):
    """Rudisha model class kwa type."""
    if type_key == "boost":
        from apps.boosting.models import ListingBoost
        return ListingBoost
    if type_key == "leading":
        from apps.leading_fees.models import ListingLeading
        return ListingLeading
    if type_key == "advertise":
        from apps.banners.models import BannerAd
        return BannerAd
    if type_key == "reservation":
        try:
            from apps.transactions.models import Reservation
            return Reservation
        except ImportError:
            return None
    if type_key == "extension":
        try:
            from apps.transactions.models import ReservationExtension
            return ReservationExtension
        except ImportError:
            return None
    return None


# ============================================================
# KUTAFUTA PROMOTION
# ============================================================
# Web na mobile zinatuma id ya LISTING kwa boost, leading na advertise
# (kadi za Promotions zinatokana na listings). Kwa aina hizo tatu {id}
# ni listing id. Kwa reservation na extension {id} ni pk ya promotion.
LISTING_KEYED_TYPES = {"boost", "leading", "advertise"}

_DEAD_STATUSES = {
    "CANCELLED", "CANCELED", "EXPIRED",
    "cancelled", "canceled", "expired",
}


def _find_promotion(Model, type_key, ident):
    """
    Rudisha promotion husika au None.

    boost/leading: purchase ya karibuni ya listing hiyo yenye status ACTIVE
    na ambayo haijaisha muda. Iliyosimamishwa na admin inabaki ACTIVE
    (paused_by_admin=True), kwa hiyo Resume inaipata. PENDING (haijalipwa),
    EXPIRED na CANCELLED hazichukuliwi.

    advertise (BannerAd): haina status. Hai = active=True na haijaisha
    muda. Pause inatumia paused_by_admin (active inabaki True), kwa hiyo
    active=False inamaanisha imefutwa au imeisha.
    """
    if type_key not in LISTING_KEYED_TYPES:
        return Model.objects.filter(pk=ident).first()

    qs = Model.objects.filter(listing_id=ident)

    if type_key in ("boost", "leading"):
        qs = qs.filter(status="ACTIVE").filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
        )
    else:
        qs = qs.filter(active=True).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
        )

    return qs.order_by("-pk").first()


def _save(obj, *names):
    """save(update_fields=...) kwa fields zilizopo tu (BannerAd haina updated_at)."""
    existing = {f.name for f in obj._meta.concrete_fields}
    obj.save(update_fields=[n for n in names if n in existing])


def _clear_listing_promotion(obj, type_key):
    """
    Cancel inafuta alama za promotion kwenye listing yenyewe, kwa sababu
    kadi, Homepage na mobile zinasoma is_boosted/boosted_until na
    leading_until kutoka listing, si kutoka ListingBoost/ListingLeading.
    (Boost na Leading ACTIVE ni moja tu kwa listing.)
    """
    lid = getattr(obj, "listing_id", None)
    if not lid:
        return
    from apps.listings.models import Listing
    if type_key == "boost":
        Listing.objects.filter(pk=lid).update(
            is_boosted=False, boosted_until=None,
        )
    elif type_key == "leading":
        Listing.objects.filter(pk=lid).update(leading_until=None)


def _log(request, action, target, target_id, details):
    try:
        from apps.audit.services.audit import log_action
        log_action(
            request=request,
            action=action,
            target=target,
            target_id=target_id,
            details=details,
        )
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "Failed to write audit log: %s", action,
        )


class AdminPromotionActionView(APIView):
    """
    POST /api/admin/promotions/{type}/{id}/pause/
    POST /api/admin/promotions/{type}/{id}/resume/
    POST /api/admin/promotions/{type}/{id}/cancel/
    
    type: "boost" | "leading" | "advertise" | "reservation" | "extension"

    "extension" (ada ya kuongeza muda): cancel + refund pekee. Pause/resume
    hazikubaliki kwa sababu status yake ni ya malipo (PENDING_PAYMENT/PAID...).
    """
    permission_classes = [IsAdminUser]

    def post(self, request, type, id, action):
        Model = _get_model(type)
        if not Model:
            return Response(
                {"detail": f"Promotion type '{type}' haipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if type == "extension" and action in ("pause", "resume"):
            return Response(
                {"detail": "Extension haiwezi kusimamishwa wala kuwashwa."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        obj = _find_promotion(Model, type, id)
        if not obj:
            return Response(
                {"detail": "Hakuna promotion hai kwa listing hii."
                 if type in LISTING_KEYED_TYPES
                 else "Promotion haipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if action == "pause":
            return self._pause(request, obj, type)
        elif action == "resume":
            return self._resume(request, obj, type)
        elif action == "cancel":
            return self._cancel(request, obj, type)
        else:
            return Response(
                {"detail": f"Action '{action}' haijulikani."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    def _pause(self, request, obj, type):
        """Simamisha promotion — inaondolewa kwenye rotation."""
        reason = (request.data.get("reason") or "").strip()

        if hasattr(obj, "paused_by_admin"):
            obj.paused_by_admin = True
            obj.admin_note = reason
            _save(obj, "paused_by_admin", "admin_note", "updated_at")
        else:
            if hasattr(obj, "active"):
                obj.active = False
                obj.save(update_fields=["active"])
            elif hasattr(obj, "status"):
                obj.status = "PAUSED"
                obj.save(update_fields=["status"])

        _log(
            request,
            action=f"promotion.{type}.paused",
            target=type.capitalize(),
            target_id=obj.pk,
            details={
                "sw": f"{type.capitalize()} #{obj.pk} imesimamishwa. Sababu: {reason or '—'}",
                "en": f"Paused {type} #{obj.pk}. Reason: {reason or '—'}",
            },
        )

        return Response({
            "detail": f"{type.capitalize()} imesimamishwa.",
            "type": type,
            "id": obj.pk,
            "listing_id": getattr(obj, "listing_id", None),
        })

    def _resume(self, request, obj, type):
        """Washa promotion tena — inarudi kwenye rotation."""
        note = (request.data.get("note") or "").strip()

        if hasattr(obj, "paused_by_admin"):
            obj.paused_by_admin = False
            obj.admin_note = note
            _save(obj, "paused_by_admin", "admin_note", "updated_at")
        else:
            if hasattr(obj, "active"):
                obj.active = True
                obj.save(update_fields=["active"])
            elif hasattr(obj, "status"):
                obj.status = "ACTIVE"
                obj.save(update_fields=["status"])

        _log(
            request,
            action=f"promotion.{type}.resumed",
            target=type.capitalize(),
            target_id=obj.pk,
            details={
                "sw": f"{type.capitalize()} #{obj.pk} imewashwa tena. Maelezo: {note or '—'}",
                "en": f"Resumed {type} #{obj.pk}. Note: {note or '—'}",
            },
        )

        return Response({
            "detail": f"{type.capitalize()} imewashwa.",
            "type": type,
            "id": obj.pk,
            "listing_id": getattr(obj, "listing_id", None),
        })

    def _cancel(self, request, obj, type):
        """
        Futa promotion, na refund kama imeombwa.

        Cancel na refund vinafanyika pamoja (atomic): refund ikikataliwa
        (mfano muuzaji hapatikani), cancel inarudishwa nyuma na admin
        anapata kosa 400. Kiasi cha 0 (credit au bure) si kosa: promotion
        inafutwa bila refund, na jibu linasema sababu.
        """
        reason = (request.data.get("reason") or "").strip()
        want_refund = bool(request.data.get("refund", False))
        refund_obj = None
        refund_note = None

        try:
            with transaction.atomic():
                if hasattr(obj, "active"):
                    obj.active = False
                if hasattr(obj, "status"):
                    obj.status = "CANCELLED"
                if hasattr(obj, "cancelled_at"):
                    obj.cancelled_at = timezone.now()
                if hasattr(obj, "admin_note"):
                    obj.admin_note = reason
                obj.save()
                _clear_listing_promotion(obj, type)

                if want_refund:
                    from apps.payments.refunds import refund_promotion
                    refund_obj = refund_promotion(obj, type, reason)
                    if refund_obj is None:
                        refund_note = "NO_AMOUNT_PAID"
        except ValidationError as exc:
            return Response(
                {
                    "detail": "Refund haikuundwa; promotion haikufutwa.",
                    "refund_error": exc.detail,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        refund_id = refund_obj.pk if refund_obj else None

        _log(
            request,
            action=f"promotion.{type}.cancelled",
            target=type.capitalize(),
            target_id=obj.pk,
            details={
                "sw": (
                    f"{type.capitalize()} #{obj.pk} imefutwa. "
                    f"Marejesho: {('#' + str(refund_id)) if refund_id else 'hapana'}. "
                    f"Sababu: {reason or '—'}"
                ),
                "en": (
                    f"Cancelled {type} #{obj.pk}. "
                    f"Refund: {('#' + str(refund_id)) if refund_id else 'no'}. "
                    f"Reason: {reason or '—'}"
                ),
            },
        )

        return Response({
            "detail": f"{type.capitalize()} imefutwa.",
            "type": type,
            "id": obj.pk,
            "listing_id": getattr(obj, "listing_id", None),
            # Kweli tu kama Refund record imeundwa kweli.
            "refunded": refund_obj is not None,
            "refund_id": refund_id,
            # None, au "NO_AMOUNT_PAID" (hakuna kiasi cha kurejesha).
            "refund_note": refund_note,
        })
