# apps/listings/services/listing_payment.py
"""
FimiPay initiation + webhook handling for listing fees.

Chaguo B flow:
  • Seller analipa (FimiPay au credits) → fee PAID
  • Listing status inaenda PAID_PENDING_APPROVAL (sio PENDING_APPROVAL)
  • Admin analidhinisha mwisho → LIVE

Kwa credits/free paths, listing inaenda PENDING_APPROVAL moja kwa moja
kwa sababu admin hahitaji kuona malipo (fee ni 0 au credits tayari).
"""
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework.exceptions import ValidationError

from apps.payments.order_ids import make_order_id
from apps.payments.fimipay import (
    create_order,
    get_order_status,
    is_paid,
    normalize_payment_method as _fp_normalize_method,
)

from ..models import Listing, ListingFee


def _payable_states():
    """
    Hali ambazo tangazo linaweza kulipiwa ada na ambazo webhook inaweza
    kuzisogeza kwenda PAID_PENDING_APPROVAL. 'pending_payment' ya web ni
    DRAFT au PENDING_PAYMENT kwenye backend.
    Lazima ilingane na FEE_PAYABLE_STATUSES kwenye views.py.
    """
    return (
        Listing.Status.APPROVED_PENDING_PAYMENT,
        Listing.Status.DRAFT,
        Listing.Status.PENDING_PAYMENT,
    )


def _reprice_window_hours():
    return getattr(settings, "LISTING_FEE_REPRICE_AFTER_HOURS", 24)


def maybe_reprice_stale_fee(listing_fee, *, listing=None):
    """
    If the fee is PENDING and older than LISTING_FEE_REPRICE_AFTER_HOURS,
    recompute it from the current rule so admin changes take effect on
    abandoned drafts.
    """
    if listing_fee.payment_status != ListingFee.PaymentStatus.PENDING:
        return listing_fee

    age_hours = (
        timezone.now() - listing_fee.created_at
    ).total_seconds() / 3600

    if age_hours < _reprice_window_hours():
        return listing_fee

    listing = listing or listing_fee.listing

    try:
        from .listing_fee import create_listing_fee
        return create_listing_fee(listing, force_recompute=True)
    except Exception:
        # If re-pricing fails, keep the old amount. Logged by caller.
        return listing_fee


@transaction.atomic
def initiate_listing_fee_payment(*, listing, user, payment_method='mobile', phone=''):
    listing = (
        Listing.objects
        .select_for_update(of=("self",))
        .select_related("seller", "category")
        .get(pk=listing.pk)
    )
    if listing.seller_id != user.id:
        raise ValidationError("Huruhusiwi kulipia ada ya tangazo hili.")

    # Chaguo B: seller anaweza kulipa kama:
    #   • DRAFT / PENDING_PAYMENT — mmiliki ameamua tangazo hili liweze
    #     kulipiwa (web: 'pending_payment')
    #   • APPROVED_PENDING_PAYMENT — admin ameomba malipo
    #   • PAID_PENDING_APPROVAL — fee haijasasishwa (webhook ilikosa)
    allowed_states = _payable_states() + (
        Listing.Status.PAID_PENDING_APPROVAL,
    )
    if listing.status not in allowed_states:
        raise ValidationError(
            "Admin bado hajakagua tangazo hili. "
            "Utaombwa kulipa ada baada ya kukaguliwa."
        )

    try:
        listing_fee = ListingFee.objects.select_for_update().get(listing=listing)
    except ListingFee.DoesNotExist:
        raise ValidationError("Ada ya tangazo haijatengenezwa bado.")

    if listing_fee.payment_status == ListingFee.PaymentStatus.PAID:
        raise ValidationError("Ada ya tangazo hili tayari imelipwa.")

    # Re-price if stale (abandoned draft)
    listing_fee = maybe_reprice_stale_fee(listing_fee, listing=listing)

    # Baada ya refund: fungua rekodi upya na uachane na order ya zamani.
    # `paid_at` inabaki makusudi: PENDING yenye `paid_at` = imefunguliwa upya,
    # na webhook inalazimika kuihakiki FimiPay.
    if listing_fee.payment_status == ListingFee.PaymentStatus.REFUNDED:
        listing_fee.payment_status = ListingFee.PaymentStatus.PENDING
        listing_fee.payment_reference = None
        listing_fee.save(update_fields=[
            "payment_status", "payment_reference", "updated_at",
        ])

    # ---- Reuse an existing FimiPay order if we already created one ----
    existing_ref = (listing_fee.payment_reference or "").strip()
    if existing_ref:
        try:
            status_data = get_order_status(existing_ref)
            ps = (status_data.get("payment_status") or "").upper()
            if ps in ("PENDING", "INPROGRESS"):
                return status_data
            if is_paid(ps):
                # Tayari imelipwa FimiPay — itumie sasa, usirudishe SUCCESS
                # bila kuiwezesha listing (webhook inaweza kuwa imekosa).
                mark_listing_fee_as_paid_from_webhook(
                    ref_id=listing.id,
                    payment_reference=(
                        status_data.get("transid") or existing_ref
                    ),
                )
                return status_data
        except Exception:
            pass

    order_id = make_order_id("LSF", listing.id)
    data = create_order(
        order_id=order_id,
        amount=listing_fee.amount,
        buyer_phone=phone or user.phone or "",
        buyer_email=user.email or "",
        buyer_name=user.name or "",
        payment_method=_fp_normalize_method(payment_method),
    )

    listing_fee.payment_reference = data.get("order_id") or order_id
    listing_fee.save(update_fields=["payment_reference", "updated_at"])
    return data


@transaction.atomic
def mark_listing_fee_as_paid_from_webhook(*, ref_id, payment_reference):
    """
    Webhook handler: FimiPay inatuma hii baada ya malipo kufanikiwa.

    Chaguo B: listing inaenda PAID_PENDING_APPROVAL (sio PENDING_APPROVAL)
    kwa sababu admin bado anahitaji kuidhinisha mwisho.
    """
    try:
        listing_fee = (
            ListingFee.objects
            .select_for_update()
            .select_related("listing")
            .get(listing_id=ref_id)
        )
    except ListingFee.DoesNotExist:
        return None

    if listing_fee.payment_status == ListingFee.PaymentStatus.PAID:
        return listing_fee

    # Replay ya webhook ya zamani ISIFUFUE malipo yaliyorudishwa.
    if listing_fee.payment_status == ListingFee.PaymentStatus.REFUNDED:
        return listing_fee

    # Rekodi iliyofunguliwa baada ya refund: webhook ya zamani inaweza
    # kurudiwa, kwa hiyo thibitisha kwamba order MPYA imelipwa. FimiPay
    # isipopatikana, kosa linapanda juu ili webhook ijaribiwe tena.
    if listing_fee.paid_at is not None:
        current_order = (listing_fee.payment_reference or "").strip()
        if not current_order:
            return None
        data = get_order_status(current_order)
        if not is_paid(data.get("payment_status")):
            return None

    ref = (payment_reference or listing_fee.payment_reference or "").strip()
    if ref and ListingFee.objects.filter(
        payment_reference=ref,
    ).exclude(pk=listing_fee.pk).exists():
        # Duplicate transid — suffix so the unique column holds
        ref = f"{ref}-{uuid.uuid4().hex[:8]}"

    listing_fee.payment_status = ListingFee.PaymentStatus.PAID
    listing_fee.payment_reference = ref
    listing_fee.paid_at = timezone.now()
    listing_fee.save(update_fields=[
        "payment_status", "payment_reference", "paid_at", "updated_at",
    ])

    listing_for_notification = Listing.objects.get(pk=ref_id)

    # Advance the listing to PAID_PENDING_APPROVAL (Chaguo B)
    # — admin bado anahitaji kuidhinisha mwisho.
    # Usifufue tangazo lililokataliwa/kufutwa wakati malipo yalikuwa yanasubiri
    updated = Listing.objects.filter(
        pk=ref_id, status__in=_payable_states(),
    ).update(
        status=Listing.Status.PAID_PENDING_APPROVAL,
        updated_at=timezone.now(),
    )

    # 🛠️ FIX: Arifu admin kama malipo yamefika kwenye listing isiyo kwenye hali ya kulipiwa
    if not updated:
        try:
            from apps.notifications.models import Notification
            from apps.notifications.services.notification import (
                create_notification_for_admins,
            )
            create_notification_for_admins(
                notification_type=Notification.NotificationType.LISTING_FEE_PAID,
                title=_("Malipo yamefika kwenye tangazo lisilo sahihi"),
                message=_(
                    '"{title}" — malipo yamefika lakini tangazo '
                    "lilikuwa {status}. Amua kama kurudisha refund."
                ).format(
                    title=listing_for_notification.title,
                    status=listing_for_notification.status,
                ),
                related_object_type="listings.Listing",
                related_object_id=ref_id,
                action_url="/smk-control-9x7k/refunds",
                priority=Notification.Priority.URGENT,
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "Failed to notify admins about payment on rejected listing"
            )
    else:
        # Notify admins — fee imelipwa, listing inasubiri idhini ya mwisho
        try:
            from apps.notifications.models import Notification
            from apps.notifications.services.notification import (
                create_notification_for_admins,
            )
            create_notification_for_admins(
                notification_type=Notification.NotificationType.LISTING_FEE_PAID,
                title=_("Ada ya tangazo imelipwa"),
                message=_(
                    '"{title}" — tayari kwa idhini ya mwisho.'
                ).format(title=listing_for_notification.title),
                related_object_type="listings.Listing",
                related_object_id=ref_id,
                action_url="/smk-control-9x7k/moderation",
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "Failed to notify admins about paid listing fee"
            )

    return listing_fee


@transaction.atomic
def mark_listing_fee_as_refunded(*, ref_id, reason="", order_id=""):
    try:
        fee = (
            ListingFee.objects
            .select_for_update()
            .select_related("listing")
            .get(listing_id=ref_id)
        )
    except ListingFee.DoesNotExist:
        return None
    if fee.payment_status == ListingFee.PaymentStatus.REFUNDED:
        return fee
    # Imefunguliwa upya baada ya refund na bado haijalipwa: hii ni marudio.
    if (
        fee.payment_status == ListingFee.PaymentStatus.PENDING
        and fee.paid_at is not None
    ):
        return fee
    # Refund ya order nyingine isiguse malipo ya sasa. Tunapuuza tu pale
    # FimiPay inapothibitisha kwamba transid ni tofauti.
    if order_id and fee.payment_status == ListingFee.PaymentStatus.PAID:
        ref = (fee.payment_reference or "").strip()
        transid = str(get_order_status(order_id).get("transid") or "")
        if transid and not (
            ref in (order_id, transid) or ref.startswith(f"{transid}-")
        ):
            import logging
            logging.getLogger(__name__).warning(
                "Refund ignored: order %s does not match the current payment "
                "of listing %s", order_id, ref_id,
            )
            return fee
    fee.payment_status = ListingFee.PaymentStatus.REFUNDED
    fee.save(update_fields=["payment_status", "updated_at"])

    # 🛠️ FIX: Rudisha listing kwa DRAFT kama ilikuwa PAID_PENDING_APPROVAL au LIVE
    listing = fee.listing
    if listing.status in (
        Listing.Status.PAID_PENDING_APPROVAL,
        Listing.Status.LIVE,
        Listing.Status.PAUSED,
    ):
        listing.status = Listing.Status.DRAFT
        listing.rejection_reason = reason or ""
        listing.save(update_fields=["status", "rejection_reason", "updated_at"])

    return fee