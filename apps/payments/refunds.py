# apps/payments/refunds.py
"""
Refund service kwa promotions zilizosimamishwa/kufutwa.

Inatumika na admin_promotions/views.py wakati wa cancel.
"""
import logging
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _, override
from rest_framework.exceptions import ValidationError

from .models import Refund
from ._lang import user_lang

logger = logging.getLogger(__name__)


# ============================================================
# PROMOTION TYPE → USER + AMOUNT
# ============================================================
def _get_promotion_info(obj, type_key):
    """
    Rudisha dict { user, amount_paid, payment_reference, listing_id }.
    """
    user = None
    listing_id = getattr(obj, "listing_id", None)
    amount_paid = Decimal("0.00")
    payment_reference = ""

    # ── Boost ──────────────────────────────────────────────
    if type_key == "boost":
        user = getattr(obj, "seller", None)
        amount_paid = Decimal(str(getattr(obj, "amount", 0) or 0))
        payment_reference = getattr(obj, "payment_reference", "") or ""

    # ── Leading ────────────────────────────────────────────
    elif type_key == "leading":
        user = getattr(obj, "seller", None)
        amount_paid = Decimal(str(getattr(obj, "price", 0) or 0))
        payment_reference = getattr(obj, "payment_reference", "") or ""

    # ── Advertise (BannerAd) ───────────────────────────────
    elif type_key == "advertise":
        user = getattr(obj, "seller", None)
        amount_paid = Decimal(str(getattr(obj, "amount", 0) or 0))
        payment_reference = getattr(obj, "payment_reference", "") or ""

    # ── Reservation ────────────────────────────────────────
    elif type_key == "reservation":
        txn = getattr(obj, "transaction", None)
        user = getattr(txn, "buyer", None) if txn else None
        listing_id = getattr(txn, "listing_id", None) if txn else None
        amount_paid = Decimal(
            str(getattr(obj, "deposit_amount", 0) or 0)
        )
        payment_reference = getattr(obj, "payment_reference", "") or ""

    # ── Reservation extension (ada ya kuongeza muda) ───────
    elif type_key == "extension":
        reservation = getattr(obj, "reservation", None)
        txn = getattr(reservation, "transaction", None) if reservation else None
        user = getattr(txn, "buyer", None) if txn else None
        listing_id = getattr(txn, "listing_id", None) if txn else None
        amount_paid = Decimal(str(getattr(obj, "fee", 0) or 0))
        payment_reference = getattr(obj, "payment_reference", "") or ""

    # ── Ada ya tangazo (ListingFee) ────────────────────────
    elif type_key == "listing_fee":
        user = getattr(obj, "seller", None)
        amount_paid = Decimal(str(getattr(obj, "amount", 0) or 0))
        payment_reference = getattr(obj, "payment_reference", "") or ""

    # Refund ya pesa halisi tu: promotion lazima iwe imelipwa (PAID).
    # PENDING/FAILED hazina pesa ya kurejesha.
    if type_key in ("boost", "leading", "advertise", "listing_fee"):
        pay_status = getattr(obj, "payment_status", None)
        if pay_status is not None and str(pay_status).upper() != "PAID":
            amount_paid = Decimal("0.00")
        # Zilizolipwa kwa credits au bure hazina pesa ya kurejesha
        # (boost inaweka payment_reference "credits_..." / "free-...").
        ref = str(getattr(obj, "payment_reference", "") or "").lower()
        if ref.startswith(("credits", "free")):
            amount_paid = Decimal("0.00")

    return {
        "user": user,
        "amount_paid": amount_paid,
        "payment_reference": payment_reference,
        "listing_id": listing_id,
    }


# ============================================================
# REFUND PROMOTION
# ============================================================
@transaction.atomic
def refund_promotion(obj, type_key, reason=""):
    """
    Unda refund record kwa promotion iliyofutwa.

    Args:
        obj: promotion instance (ListingBoost, ListingLeading, BannerAd, Reservation)
        type_key: "boost" | "leading" | "advertise" | "reservation"
        reason: sababu ya refund

    Returns:
        Refund instance
    """
    if not obj:
        raise ValidationError("Promotion haipo.")

    info = _get_promotion_info(obj, type_key)

    if not info["user"]:
        raise ValidationError("Mtumiaji wa promotion haipatikani.")

    if info["amount_paid"] <= 0:
        logger.info(
            "refund_promotion: amount_paid = 0 for %s #%s — skipping refund",
            type_key, obj.pk,
        )
        return None

    # ── Angalia kama refund tayari ipo ────────────────────
    # Rekodi ya ada hutumika tena baada ya kulipwa upya, kwa hiyo refund ya
    # malipo ya zamani isizuie refund ya malipo mapya.
    same_payment = (
        {"payment_reference": info["payment_reference"]}
        if type_key == "listing_fee" else {}
    )
    existing = Refund.objects.filter(
        promotion_type=type_key.upper(),
        promotion_id=obj.pk,
        **same_payment,
        status__in=[
            Refund.Status.PENDING,
            Refund.Status.PROCESSING,
            Refund.Status.COMPLETED,
        ],
    ).first()

    if existing:
        logger.info(
            "refund_promotion: refund tayari ipo kwa %s #%s — Refund #%s",
            type_key, obj.pk, existing.pk,
        )
        return existing

    # ── Tengeneza refund ──────────────────────────────────
    refund = Refund.objects.create(
        promotion_type=type_key.upper(),
        promotion_id=obj.pk,
        listing_id=info["listing_id"],
        user=info["user"],
        # Snapshot ya mawasiliano: admin anaihitaji ili kumlipa mteja.
        user_phone=str(getattr(info["user"], "phone", "") or "")[:20],
        user_email=getattr(info["user"], "email", "") or "",
        amount_paid=info["amount_paid"],
        amount_refunded=Decimal("0.00"),
        status=Refund.Status.PENDING,
        method=Refund.Method.MANUAL,
        reason=reason or "",
        payment_reference=info["payment_reference"],
    )

    logger.info(
        "refund_promotion: Refund #%s imeundwa kwa %s #%s (TZS %s)",
        refund.pk, type_key, obj.pk, info["amount_paid"],
    )

    # ── Tuma notification kwa mtumiaji ────────────────────
    _notify_user_refund_pending(refund, obj, type_key)

    return refund


# ============================================================
# MARK REFUND AS COMPLETED
# ============================================================
@transaction.atomic
def mark_refund_completed(refund, processed_by=None, admin_note="", method=None):
    """
    Weka refund kama COMPLETED.
    """
    if not refund:
        raise ValidationError("Refund haipo.")

    if refund.status == Refund.Status.COMPLETED:
        return refund

    refund.status = Refund.Status.COMPLETED
    refund.amount_refunded = refund.amount_paid
    refund.processed_at = timezone.now()
    refund.completed_at = timezone.now()
    refund.processed_by = processed_by
    if admin_note:
        refund.admin_note = admin_note
    if method:
        refund.method = method

    if not refund.refund_reference:
        refund.refund_reference = (
            f"REF-{refund.pk}-{timezone.now().strftime('%Y%m%d%H%M%S')}"
        )

    refund.save(update_fields=[
        "status", "amount_refunded", "processed_at", "completed_at",
        "processed_by", "admin_note", "method", "refund_reference",
    ])

    logger.info(
        "mark_refund_completed: Refund #%s imekamilika (TZS %s)",
        refund.pk, refund.amount_refunded,
    )

    _sync_source_after_refund(refund)

    _notify_user_refund_completed(refund)

    return refund


def _promotion_model(promotion_type):
    if promotion_type == "BOOST":
        from apps.boosting.models import ListingBoost
        return ListingBoost
    if promotion_type == "LEADING":
        from apps.leading_fees.models import ListingLeading
        return ListingLeading
    if promotion_type == "ADVERTISE":
        from apps.banners.models import BannerAd
        return BannerAd
    return None


def _sync_source_after_refund(refund):
    """
    Refund ya RESERVATION/EXTENSION ikikamilika, weka chanzo chake kuwa
    REFUNDED ili Deal Room na ripoti zionyeshe hali sahihi.
    """
    try:
        now = timezone.now()
        if refund.promotion_type == Refund.PromotionType.RESERVATION:
            from apps.transactions.models import Reservation

            Reservation.objects.filter(
                pk=refund.promotion_id,
                payment_status=Reservation.PaymentStatus.PAID,
            ).update(
                payment_status=Reservation.PaymentStatus.REFUNDED,
                refund_reference=refund.refund_reference,
                refunded_at=now,
                updated_at=now,
            )
        elif refund.promotion_type == Refund.PromotionType.EXTENSION:
            from apps.transactions.models import ReservationExtension

            ReservationExtension.objects.filter(
                pk=refund.promotion_id,
                status=ReservationExtension.Status.PAID,
            ).update(
                status=ReservationExtension.Status.REFUNDED,
                refund_reference=refund.refund_reference,
                refunded_at=now,
                updated_at=now,
            )
        elif refund.promotion_type == Refund.PromotionType.LISTING_FEE:
            from apps.listings.models import ListingFee
            from apps.listings.services.listing_payment import (
                mark_listing_fee_as_refunded,
            )

            # Malipo yaleyale tu: refund ya zamani isiguse malipo mapya.
            fee = ListingFee.objects.filter(
                pk=refund.promotion_id,
                payment_reference=refund.payment_reference,
            ).first()
            if fee is not None:
                mark_listing_fee_as_refunded(
                    ref_id=fee.listing_id, reason=refund.reason,
                )
        elif refund.promotion_type in (
            Refund.PromotionType.BOOST,
            Refund.PromotionType.LEADING,
            Refund.PromotionType.ADVERTISE,
        ):
            Model = _promotion_model(refund.promotion_type)
            if Model is not None:
                Model.objects.filter(
                    pk=refund.promotion_id, payment_status="PAID",
                ).update(payment_status="REFUNDED")
    except Exception:
        logger.exception(
            "Failed to sync source after refund #%s", refund.pk,
        )


# ============================================================
# MARK REFUND AS FAILED
# ============================================================
@transaction.atomic
def mark_refund_failed(refund, admin_note=""):
    """Weka refund kama FAILED."""
    if not refund:
        raise ValidationError("Refund haipo.")

    refund.status = Refund.Status.FAILED
    refund.processed_at = timezone.now()
    if admin_note:
        refund.admin_note = admin_note
    refund.save(update_fields=["status", "processed_at", "admin_note"])

    logger.warning(
        "mark_refund_failed: Refund #%s imeshindwa — %s",
        refund.pk, admin_note,
    )

    return refund


# ============================================================
# NOTIFICATIONS
# ============================================================
def _notify_user_refund_pending(refund, obj, type_key):
    """Tuma notification kwa mtumiaji kuwa refund inasubiri."""
    try:
        from apps.notifications.models import Notification
        from apps.notifications.services.notification import (
            create_notification,
        )

        lang = user_lang(refund.user)
        with override(lang):
            create_notification(
                recipient=refund.user,
                notification_type=Notification.NotificationType.GENERAL,
                title=_("Refund Inasubiri"),
                message=_(
                    "Refund ya TZS {amount} kwa {type} yako inasubiri "
                    "kushughulikiwa. Tutawasiliana nawe hivi karibuni."
                ).format(
                    amount=f"{refund.amount_paid:,.0f}",
                    type=(
                        _("ada ya tangazo")
                        if type_key == "listing_fee" else type_key
                    ),
                ),
                related_object_type="refunds.Refund",
                related_object_id=refund.pk,
                action_url="/dashboard/transactions",
                priority=Notification.Priority.NORMAL,
            )
    except Exception:
        logger.exception(
            "Failed to notify user about refund #%s", refund.pk,
        )


def _notify_user_refund_completed(refund):
    """Tuma notification kwa mtumiaji kuwa refund imekamilika."""
    try:
        from apps.notifications.models import Notification
        from apps.notifications.services.notification import (
            create_notification,
        )

        lang = user_lang(refund.user)
        with override(lang):
            create_notification(
                recipient=refund.user,
                notification_type=Notification.NotificationType.GENERAL,
                title=_("Refund Imekamilika"),
                message=_(
                    "Refund ya TZS {amount} imekamilika. "
                    "Kumbukumbu: {ref}"
                ).format(
                    amount=f"{refund.amount_refunded:,.0f}",
                    ref=refund.refund_reference or "—",
                ),
                related_object_type="refunds.Refund",
                related_object_id=refund.pk,
                action_url="/dashboard/transactions",
                priority=Notification.Priority.HIGH,
            )
    except Exception:
        logger.exception(
            "Failed to notify user about completed refund #%s", refund.pk,
        )


# ============================================================
# MARK REFUND FROM WEBHOOK
# ============================================================
def mark_refund_completed_from_webhook(ref_id, payment_reference="", reason=""):
    """
    Inaitwa na FimiPay webhook kama refund imekamilika.
    """
    try:
        refund = Refund.objects.get(pk=ref_id)
    except Refund.DoesNotExist:
        logger.exception(
            "mark_refund_completed_from_webhook: Refund #%s haipo", ref_id,
        )
        return None

    if refund.status == Refund.Status.COMPLETED:
        return refund

    # Refund iliyowekwa FAILED kwa makusudi na admin isifufuliwe na webhook
    # ya zamani. Admin anaweza kuifanya manually akitaka.
    if refund.status == Refund.Status.FAILED:
        logger.warning(
            "mark_refund_completed_from_webhook: Refund #%s ni FAILED — "
            "webhook imepuuzwa. Admin aamue.",
            refund.pk,
        )
        return refund

    return mark_refund_completed(
        refund,
        method=Refund.Method.FIMIPAY,
        admin_note=f"Auto-completed via FimiPay webhook. Ref: {payment_reference}",
    )