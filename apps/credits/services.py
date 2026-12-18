"""
Credits service helpers — kutumia credits za bundles kwa huduma mbalimbali.

Bundle inatoa credits kwa service_key (mfano "boost", "listing", "leading",
"ads", "reservation", "success"). User anaweza kutumia credit moja kwa
kila huduma badala ya kulipa kwa FimiPay.
"""
from django.db import transaction
from django.utils import timezone

from .models import CreditUsage, UserCredit, UserService


def has_service(user, service_key):
    """
    Angalia kama user ana service active (mfano boost inayoendelea).
    Hii ilikuwa kwenye views.py ya awali — tumeihamisha hapa ili
    services.py iwe single source of truth.
    """
    if not user or not user.is_authenticated:
        return False
    obj = UserService.objects.filter(
        user=user, service_key=service_key,
    ).first()
    if not obj:
        return False
    if obj.expires_at and obj.expires_at < timezone.now():
        return False
    return True


def get_user_credits(user):
    """Rudisha dict ya {service_key: remaining} kwa user."""
    if not user or not user.is_authenticated:
        return {}
    rows = UserCredit.objects.filter(user=user)
    return {r.service_key: r.remaining for r in rows}


def has_credit(user, service_key, required=1):
    """Angalia kama user ana credit ya kutosha ya service_key."""
    if not user or not user.is_authenticated:
        return False
    try:
        credit = UserCredit.objects.get(user=user, service_key=service_key)
    except UserCredit.DoesNotExist:
        return False
    if credit.expires_at and credit.expires_at < timezone.now():
        return False
    return credit.remaining >= required


@transaction.atomic
def consume_credit(*, user, service_key, required=1, reference=""):
    """
    Consume `required` credits of `service_key` for `user`.

    Contract:
        Returns True  on success.
        Returns False if insufficient / expired / no row.
    NEVER raises for "insufficient" — callers check the boolean.
    """
    if not user or not user.is_authenticated:
        return False
    try:
        required = int(required)
    except (TypeError, ValueError):
        required = 1
    if required < 1:
        return True

    try:
        credit = (
            UserCredit.objects
            .select_for_update()
            .get(user=user, service_key=service_key)
        )
    except UserCredit.DoesNotExist:
        return False

    if credit.expires_at and credit.expires_at < timezone.now():
        return False
    if credit.remaining < required:
        return False

    credit.remaining -= required
    credit.save(update_fields=["remaining", "updated_at"])
    # Rekodi matumizi ndani ya transaction ile ile — credit ikitumika, historia ipo.
    CreditUsage.objects.create(
        user=user,
        service_key=service_key,
        amount=required,
        balance_after=credit.remaining,
        reference=(reference or "")[:255],
    )
    return True



@transaction.atomic
def grant_bundle_credits(
    *,
    user,
    credits,
    services,
    expires_at=None,
    bundle_code="",
    bundle_name="",
):
    """
    Apply a bundle's credits + services to a user.

    `credits` is a dict like {"listing": 5, "boost": 2, "ads": 1}.
    `services` is a list of service keys to grant for the bundle window.
    """
    for key, qty in (credits or {}).items():
        try:
            qty = int(qty)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue

        from django.db import IntegrityError as _IE
        try:
            with transaction.atomic():
                uc, _ = UserCredit.objects.select_for_update().get_or_create(
                    user=user, service_key=key,
                    defaults={"remaining": 0, "total": 0},
                )
        except _IE:
            uc = UserCredit.objects.select_for_update().get(
                user=user, service_key=key,
            )
        uc.remaining += qty
        uc.total += qty
        if expires_at:
            candidates = [d for d in (uc.expires_at, expires_at) if d]
            if candidates:
                uc.expires_at = max(candidates)
        uc.last_bundle_code = bundle_code
        uc.last_bundle_name = bundle_name
        uc.save()

    for key in (services or []):
        existing = UserService.objects.filter(
            user=user, service_key=key,
        ).first()
        if existing:
            # Never shorten an existing paid service window.
            if existing.expires_at and expires_at:
                existing.expires_at = max(existing.expires_at, expires_at)
            elif expires_at:
                existing.expires_at = expires_at
            existing.save(update_fields=["expires_at"])
        else:
            UserService.objects.create(
                user=user, service_key=key, expires_at=expires_at,
            )

@transaction.atomic
def revoke_bundle_credits(
    *,
    user,
    credits,
    services=None,
    reference="",
):
    """
    Rudisha (ondoa) credits ambazo bundle ilitoa — hutumika marejesho yanapofanyika.

    `credits`  : snapshot ya purchase, mfano {"listing": 5, "boost": 2}.
    `services` : service keys za kufuta (caller ameshaondoa zile ambazo
                 purchase nyingine hai bado inazihitaji).

    Sheria:
      * remaining haiendi chini ya 0 (PositiveIntegerField). Mteja akishatumia
        sehemu, tunaondoa kilichobaki tu; upungufu unarudishwa kwenye matokeo.
      * `total` inapunguzwa kwa idadi ile ile (isipungue chini ya 0).
      * expires_at HAIRUDISHWI nyuma (grant_bundle_credits inarefusha safu nzima,
        hatuna muda wa awali).
      * Kiasi kilichoondolewa kinarekodiwa kwenye CreditUsage (reference ya
        marejesho) ili kionekane kwenye historia ya salio.

    Inarudisha {"removed": {key: n}, "shortfall": {key: n}}.
    """
    removed, shortfall = {}, {}

    for key, qty in (credits or {}).items():
        try:
            qty = int(qty)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue

        try:
            uc = (
                UserCredit.objects
                .select_for_update()
                .get(user=user, service_key=key)
            )
        except UserCredit.DoesNotExist:
            shortfall[key] = qty
            continue

        take = min(uc.remaining, qty)
        if take < qty:
            shortfall[key] = qty - take
        uc.remaining -= take
        uc.total = max(uc.total - qty, 0)
        uc.save(update_fields=["remaining", "total", "updated_at"])

        if take > 0:
            removed[key] = take
            CreditUsage.objects.create(
                user=user,
                service_key=key,
                amount=take,
                balance_after=uc.remaining,
                reference=(reference or "refund")[:255],
            )

    if services:
        UserService.objects.filter(
            user=user, service_key__in=list(services),
        ).delete()

    return {"removed": removed, "shortfall": shortfall}
