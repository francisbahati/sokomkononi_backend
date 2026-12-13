"""Celery tasks for the listings app."""
import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from .models import Listing

logger = logging.getLogger(__name__)


@shared_task(name="listings.expire_stale_listings")
def expire_stale_listings():
    """
    Mark LIVE listings older than PlatformPolicy.listing_lifetime_days
    as EXPIRED (not ARCHIVED — archived is reserved for manual admin action).
    """
    try:
        from apps.system_settings.models import PlatformPolicy
        days = PlatformPolicy.get_solo().listing_lifetime_days
    except Exception:
        days = 60

    cutoff = timezone.now() - timedelta(days=days)
    count = Listing.objects.filter(
        status=Listing.Status.LIVE,
        created_at__lt=cutoff,
    ).update(
        status=Listing.Status.EXPIRED,   # ⬅️ FIX: EXPIRED, sio ARCHIVED
        updated_at=timezone.now(),
    )
    logger.info("expire_stale_listings: expired=%s", count)
    return {"expired": count}


@shared_task(name="listings.cleanup_expired_boosts")
def cleanup_expired_boosts():
    """
    Weka `is_boosted=False` kwa listings zenye boost zilizoisha muda
    (`boosted_until < now`).

    Hii inasaidia:
      - Admin panel isionyeshe boost za zamani kwenye Promotions tab.
      - `cancel` isirudishe 404 kwa boost zilizoisha muda (kwa sababu
        boost haipo tena kwenye `is_boosted=True`).

    Inatumia batch update ili isilete memory pressure kwa listings nyingi.
    """
    now = timezone.now()
    batch_size = 1000

    qs = Listing.objects.filter(
        is_boosted=True,
        boosted_until__lt=now,
    )

    total = qs.count()
    if total == 0:
        logger.info("cleanup_expired_boosts: no expired boosts found")
        return {"updated": 0}

    updated_total = 0
    while True:
        batch_ids = list(qs.values_list("id", flat=True)[:batch_size])
        if not batch_ids:
            break

        updated = Listing.objects.filter(
            id__in=batch_ids,
        ).update(
            is_boosted=False,
            updated_at=now,
        )
        updated_total += updated

        logger.info(
            "cleanup_expired_boosts: batch updated=%s", updated,
        )

        if len(batch_ids) < batch_size:
            break

    logger.info(
        "cleanup_expired_boosts: total updated=%s", updated_total,
    )
    return {"updated": updated_total}