"""
Bundle purchase flow:
    1. Buyer calls create_purchase(user, bundle)
    2. A BundlePurchase row is created in PENDING
    3. After payment confirmation, mark_purchase_paid() is called
    4. Credits + services are added to the user via apps.credits
"""
import logging
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import Bundle, BundlePurchase

logger = logging.getLogger(__name__)


@transaction.atomic
def create_purchase(*, user, bundle):
    """
    USALAMA: payment_reference HAIKUBALIWI kutoka nje. Ikiwa client angeweza
    kuiweka, angeambatanisha order iliyolipwa ya huduma ndogo kwenye bundle
    ghali. Reference inawekwa na server pekee (initiate_purchase_payment).
    """
    if not user or not user.is_authenticated:
        raise ValidationError("Lazima uwe umeingia kwenye akaunti.")
    if not bundle.active:
        raise ValidationError("Kifurushi hiki hakipo active.")

    existing_pending = BundlePurchase.objects.filter(
        user=user,
        bundle=bundle,
        status=BundlePurchase.Status.PENDING,
    ).first()
    if existing_pending:
        return existing_pending

    try:
        # Savepoint: IntegrityError isiharibu transaction ya nje.
        with transaction.atomic():
            return BundlePurchase.objects.create(
                user=user,
                bundle=bundle,
                amount=bundle.price,
                credits_snapshot=bundle.credits,
                services_snapshot=bundle.services,
                status=BundlePurchase.Status.PENDING,
                payment_reference=None,
            )
    except IntegrityError:
        # Concurrent create — chukua aliyeshinda.
        return BundlePurchase.objects.get(
            user=user,
            bundle=bundle,
            status=BundlePurchase.Status.PENDING,
        )


@transaction.atomic
def mark_purchase_paid(*, purchase, payment_reference=""):
    purchase = (
        BundlePurchase.objects
        .select_for_update()
        .select_related("bundle")
        .get(pk=purchase.pk)
    )

    if (purchase.status == BundlePurchase.Status.PAID
            and purchase.payment_reference == (payment_reference or "").strip()):
        return purchase

    if purchase.status == BundlePurchase.Status.PAID:
        raise ValidationError("Purchase hii tayari imelipiwa.")

    if purchase.status in (
        BundlePurchase.Status.FAILED,
        BundlePurchase.Status.REFUNDED,
    ):
        raise ValidationError("Purchase hii haiwezi kulipiwa.")

    now = timezone.now()
    expires_at = now + timedelta(days=purchase.bundle.validity_days)

    ref = (payment_reference or "").strip()
    if ref and BundlePurchase.objects.filter(
        payment_reference=ref,
    ).exclude(pk=purchase.pk).exists():
        raise ValidationError(
            "Payment reference hii tayari imetumika."
        )
    if ref:
        purchase.payment_reference = ref
    purchase.status = BundlePurchase.Status.PAID
    purchase.paid_at = now
    purchase.expires_at = expires_at
    purchase.save(update_fields=[
        "status", "payment_reference", "paid_at", "expires_at",
    ])

    from apps.credits.services import grant_bundle_credits
    grant_bundle_credits(
        user=purchase.user,
        credits=purchase.credits_snapshot or {},
        services=purchase.services_snapshot or [],
        expires_at=expires_at,
        bundle_code=purchase.bundle.code,
        bundle_name=purchase.bundle.name_sw,
    )

    return purchase


# ============================================================================
# FIMIPAY INTEGRATION
# ============================================================================
from decimal import Decimal

from apps.payments.fimipay import (
    create_order as _fp_create_order,
    is_paid,
    normalize_payment_method as _fp_normalize_method,
)
from apps.payments.errors import PermanentPaymentRejection
from apps.payments.order_ids import make_order_id, parse_order_id


def _ref_belongs_to(purchase, ref):
    """Order ref lazima iwe ya purchase HII (prefix BND + pk inayolingana)."""
    try:
        prefix, pk = parse_order_id(ref)
    except (ValueError, TypeError):
        return False
    return prefix == "BND" and pk is not None and pk == purchase.pk


def _amount_matches(purchase, sd):
    """Kiasi cha FimiPay kilingane na purchase.amount (au haikuripotiwa)."""
    reported = sd.get("amount")
    if reported is None:
        return True
    try:
        reported = Decimal(str(reported)).quantize(Decimal("0.01"))
        expected = Decimal(str(purchase.amount)).quantize(Decimal("0.01"))
        charged = Decimal(int(expected)).quantize(Decimal("0.01"))
    except Exception:
        return False
    return reported in (expected, charged)


# Haina @transaction.atomic kwa makusudi: simu za HTTP za FimiPay zisishikilie
# connection ya DB. Kila hatua ya DB ina atomicity yake (mark_purchase_paid_from_webhook).
def initiate_purchase_payment(*, purchase, user, payment_method='mobile', phone=''):
    if purchase.user_id != user.id:
        raise ValidationError("Huruhusiwi kulipia ununuzi huu.")
    if purchase.status == BundlePurchase.Status.PAID:
        raise ValidationError("Ununuzi huu tayari umelipiwa.")
    from apps.payments.fimipay import get_order_status as _fp_get_status

    method = _fp_normalize_method(payment_method)
    existing_ref = (purchase.payment_reference or "").strip()
    # Usiamini ref isiyo ya purchase hii.
    if existing_ref and not _ref_belongs_to(purchase, existing_ref):
        existing_ref = ""

    if existing_ref:
        try:
            sd = _fp_get_status(existing_ref)
        except Exception:
            sd = None
        if not isinstance(sd, dict):
            # Hali ya order ya awali haijulikani: usiunde order ya pili
            # (mteja angeweza kuidhinisha zote mbili na kulipa mara mbili).
            raise ValidationError(
                "Imeshindwa kuthibitisha malipo ya awali. Jaribu tena baada ya dakika moja."
            )
        ps = (sd.get("payment_status") or "").upper()
        if is_paid(ps):
            if not _amount_matches(purchase, sd):
                raise ValidationError("Kiasi kilicholipwa hakilingani na ununuzi huu.")
            mark_purchase_paid_from_webhook(
                ref_id=purchase.pk,
                payment_reference=sd.get("transid") or existing_ref,
            )
            return sd
        # Tumia tena order inayosubiri kwa mobile tu. Njia nyingine (kadi/benki)
        # inahitaji order mpya ili payment_gateway_url ipatikane.
        if ps in ("PENDING", "INPROGRESS") and method == "mobile":
            return sd

    # FimiPay inakataa order_id iliyowahi kuonekana: kila jaribio lina id ya kipekee
    # (BND-<pk>-<random>). Webhook inasoma pk kutoka ndani yake.
    order_id = make_order_id("BND", purchase.pk)
    data = _fp_create_order(
        order_id=order_id,
        amount=purchase.amount,
        buyer_phone=phone or user.phone or "",
        buyer_email=user.email or "",
        buyer_name=user.name or "",
        payment_method=method,
    )
    purchase.payment_reference = data.get("order_id") or order_id
    purchase.save(update_fields=["payment_reference"])
    return data


@transaction.atomic
def mark_purchase_paid_from_webhook(*, ref_id, payment_reference):
    purchase = (
        BundlePurchase.objects
        .select_for_update()
        .select_related("bundle")
        .get(pk=ref_id)
    )
    if purchase.status == BundlePurchase.Status.PAID:
        return purchase

    # Replay ya webhook ya zamani ISIFUFUE malipo yaliyorudishwa.
    if purchase.status == BundlePurchase.Status.REFUNDED:
        return purchase

    ref = (payment_reference or "").strip()
    if ref and BundlePurchase.objects.filter(payment_reference=ref).exclude(pk=purchase.pk).exists():
        raise PermanentPaymentRejection("Payment reference hii tayari imetumika.")

    now = timezone.now()
    expires_at = now + timedelta(days=purchase.bundle.validity_days)
    purchase.status = BundlePurchase.Status.PAID
    purchase.payment_reference = ref or purchase.payment_reference
    purchase.paid_at = now
    purchase.expires_at = expires_at
    purchase.save(update_fields=[
        "status", "payment_reference", "paid_at", "expires_at",
    ])
    from apps.credits.services import grant_bundle_credits
    grant_bundle_credits(
        user=purchase.user,
        credits=purchase.credits_snapshot or {},
        services=purchase.services_snapshot or [],
        expires_at=expires_at,
        bundle_code=purchase.bundle.code,
        bundle_name=purchase.bundle.name_sw,
    )
    return purchase

def _services_to_revoke(purchase):
    """
    Service keys za purchase hii ambazo hakuna purchase nyingine hai (PAID na
    haijaisha) inayozihitaji. Hizo tu ndizo zinafutwa.
    """
    keys = set(purchase.services_snapshot or [])
    if not keys:
        return []
    others = BundlePurchase.objects.filter(
        user_id=purchase.user_id,
        status=BundlePurchase.Status.PAID,
        expires_at__gt=timezone.now(),
    ).exclude(pk=purchase.pk)
    for o in others:
        keys -= set(o.services_snapshot or [])
    return sorted(keys)


@transaction.atomic
def mark_purchase_as_refunded(*, ref_id, reason=""):
    """
    Marejesho yanaondoa credits zilizotolewa na purchase hii.
    Credits zinaondolewa TU kama purchase ilikuwa PAID (PENDING/FAILED hazikutoa
    chochote). Kurudia kuita hakuondoi mara mbili (REFUNDED inarudi mapema).
    """
    purchase = (
        BundlePurchase.objects
        .select_for_update()
        .select_related("bundle")
        .get(pk=ref_id)
    )
    if purchase.status == BundlePurchase.Status.REFUNDED:
        return purchase

    was_paid = purchase.status == BundlePurchase.Status.PAID
    purchase.status = BundlePurchase.Status.REFUNDED
    purchase.save(update_fields=["status"])

    if was_paid:
        from apps.credits.services import revoke_bundle_credits
        result = revoke_bundle_credits(
            user=purchase.user,
            credits=purchase.credits_snapshot or {},
            services=_services_to_revoke(purchase),
            reference=f"refund:BND-{purchase.pk}",
        )
        if result["shortfall"]:
            logger.warning(
                "bundle refund #%s: credits zilishatumika, hazikuweza kuondolewa "
                "kikamilifu: %s (reason=%r)",
                purchase.pk, result["shortfall"], reason,
            )
    return purchase
