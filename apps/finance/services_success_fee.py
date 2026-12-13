# apps/finance/services_success_fee.py
"""
Success fee payment logic (transactions report download).

Flow:
  1. POST /success-fee/  -> create_success_fee_payment() + initiate_...()
  2. FimiPay webhook (prefix "SFE") -> mark_success_fee_paid_from_webhook()
  3. GET  /success-fee/download/ -> has_valid_success_fee_payment()

The amount is always computed here on the server; the client never
chooses what it pays.

SASISHO:
  - mark_success_fee_paid() HAIBADILISHI `payment_reference`.
    Inaiacha kama order_id (SFE-...) ili get_order_status() ifanye kazi.
"""
import logging
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.payments.fimipay import (
    create_order,
    get_order_status,
    is_paid,
    normalize_payment_method,
)
from apps.payments.order_ids import make_order_id

from .models import SuccessFeePayment

logger = logging.getLogger(__name__)

ORDER_PREFIX = "SFE"
DEFAULT_PURPOSE = "download"

# A paid fee unlocks downloads (any format) for this long.
DOWNLOAD_VALID_HOURS = 24

# Credit ya "success" inaweza kutumika badala ya kulipa ada. Inakatwa na
# SEVA baada ya faili kutengenezwa (angalia SuccessFeeDownloadView).
CREDIT_SERVICE_KEY = "success"
CREDIT_REFERENCE = "transactions_report"


def compute_download_fee(config):
    """
    Fee shown by /success-fee/status/ is config.min_fee, so that is what
    is charged.
    """
    fee = Decimal(str(config.min_fee))
    if fee <= Decimal("0"):
        raise ValidationError({"detail": "Ada ya mafanikio haijasanidiwa."})
    return fee


def create_success_fee_payment(*, user, purpose, amount):
    return SuccessFeePayment.objects.create(
        user=user,
        purpose=(purpose or DEFAULT_PURPOSE)[:50],
        amount=amount,
        payment_status=SuccessFeePayment.PaymentStatus.PENDING,
    )


def initiate_success_fee_payment(*, payment, user, payment_method="mobile", phone=""):
    if payment.user_id != user.id:
        raise ValidationError({"detail": "Huruhusiwi kulipia ada hii."})
    if payment.payment_status == SuccessFeePayment.PaymentStatus.PAID:
        raise ValidationError({"detail": "Ada hii tayari imelipiwa."})

    # Unique per attempt ("SFE-<pk>-<hex>"), parsed by the webhook.
    order_id = make_order_id(ORDER_PREFIX, payment.pk)

    # Network call is deliberately outside any transaction/row lock.
    data = create_order(
        order_id=order_id,
        amount=payment.amount,
        buyer_phone=phone or user.phone or "",
        buyer_email=user.email or "",
        buyer_name=user.name or "",
        payment_method=normalize_payment_method(payment_method),
    )

    payment.payment_reference = data.get("order_id") or order_id
    payment.save(update_fields=["payment_reference", "updated_at"])
    return data


@transaction.atomic
def mark_success_fee_paid(*, payment_id, payment_reference):
    """
    Mark payment as PAID.

    ✅ HAIBADILISHI `payment_reference` — inaiacha kama order_id (SFE-...)
    ili `get_order_status()` ifanye kazi baadaye (sync/receipt).
    """
    payment = SuccessFeePayment.objects.select_for_update().get(pk=payment_id)

    # Idempotent: webhook retries and the status-check fallback can race.
    if payment.payment_status == SuccessFeePayment.PaymentStatus.PAID:
        return payment

    # Replay ya webhook ya zamani ISIFUFUE malipo yaliyorudishwa.
    if payment.payment_status == SuccessFeePayment.PaymentStatus.REFUNDED:
        return payment

    # ✅ payment_reference inabaki kama ilivyo (order_id yetu: SFE-...)
    # transid inaachwa kama metadata tu (haijahifadhiwa kwenye DB)
    payment.payment_status = SuccessFeePayment.PaymentStatus.PAID
    payment.paid_at = timezone.now()
    payment.save(update_fields=[
        "payment_status", "paid_at", "updated_at",
    ])

    logger.info(
        f"[success_fee] Payment #{payment.pk} marked PAID "
        f"(ref={payment.payment_reference}, transid={payment_reference})"
    )
    return payment


def mark_success_fee_paid_from_webhook(*, ref_id, payment_reference):
    return mark_success_fee_paid(
        payment_id=ref_id, payment_reference=payment_reference,
    )


def has_valid_success_fee_payment(user):
    """True if the user has paid the success fee recently."""
    since = timezone.now() - timedelta(hours=DOWNLOAD_VALID_HOURS)

    if SuccessFeePayment.objects.filter(
        user=user,
        payment_status=SuccessFeePayment.PaymentStatus.PAID,
        paid_at__gte=since,
    ).exists():
        return True

    # The webhook may not have arrived yet. Ask FimiPay directly.
    pending = (
        SuccessFeePayment.objects
        .filter(
            user=user,
            payment_status=SuccessFeePayment.PaymentStatus.PENDING,
            created_at__gte=since,
        )
        .exclude(payment_reference__isnull=True)
        .exclude(payment_reference="")
        .order_by("-created_at")[:3]
    )
    for payment in pending:
        try:
            data = get_order_status(payment.payment_reference)
        except ValidationError:
            continue
        if is_paid(data.get("payment_status")):
            mark_success_fee_paid(
                payment_id=payment.pk,
                payment_reference=data.get("transid") or payment.payment_reference,
            )
            return True

    return False

def has_recent_credit_unlock(user):
    """
    True kama mtumiaji alitumia credit ya "success" kupakua ripoti ndani ya
    saa DOWNLOAD_VALID_HOURS. Credit moja inafungua downloads (format yoyote,
    na Re-download) kwa muda huo huo kama ada iliyolipwa, bila kukata mara ya pili.
    """
    from apps.credits.models import CreditUsage

    since = timezone.now() - timedelta(hours=DOWNLOAD_VALID_HOURS)
    return CreditUsage.objects.filter(
        user=user,
        service_key=CREDIT_SERVICE_KEY,
        reference=CREDIT_REFERENCE,
        created_at__gte=since,
    ).exists()


@transaction.atomic
def mark_success_fee_as_refunded(*, ref_id, reason=""):
    payment = SuccessFeePayment.objects.select_for_update().get(pk=ref_id)
    if payment.payment_status == "REFUNDED":
        return payment
    payment.payment_status = "REFUNDED"
    payment.save(update_fields=["payment_status", "updated_at"])
    return payment