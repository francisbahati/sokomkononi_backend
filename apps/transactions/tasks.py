"""
Celery tasks for the transactions app.

Drives time-based transitions:

    - ACTIVE reservations past their expiry are moved to EXPIRED,
      cascading the parent transaction to CANCELLED.
    - ACTIVE inspection periods past their expiry are completed,
      moving the parent transaction to DISPUTED when the buyer
      has not submitted a decision.
    - ACTIVE reservations approaching their expiry trigger a
      warning notification so the buyer can act in time.

    - RECONCILE: listings stuck on RESERVED with no holding transaction
      are returned to LIVE (safety net for failed/missed expiries).

MPYA:
    - notify_expiring_in_5_minutes: email + in-app 5 min kabla ya
      reservation kuexpire (buyer).
    - notify_waiting_list_expiring: waiting list buyers wanaarifiwa
      reservation inapokaribia kuexpire, ili waweze kureserve.
"""

import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone
from django.utils.translation import gettext as _, override

from apps.notifications.models import Notification
from apps.notifications.services.notification import create_notification

from apps.listings.models import Listing
from .models import InspectionPeriod, Reservation, Transaction
from .services.reservation import (
    expire_inspection_period,
    expire_reservation,
)
from .services._lang import user_lang
from .email_notifications import (
    send_reservation_expiring_email,
    send_waiting_list_reservation_email,
)


logger = logging.getLogger(__name__)


RESERVATION_WARNING_HOURS = 6
RESERVATION_5MIN_MINUTES = 5


# ============================================================
# EXPIRE STALE RESERVATIONS
# ============================================================
@shared_task(name="transactions.expire_stale_reservations")
def expire_stale_reservations():
    """
    Expire every ACTIVE reservation whose `expires_at` has passed.
    """
    now = timezone.now()

    reservation_ids = list(
        Reservation.objects
        .filter(
            status=Reservation.Status.ACTIVE,
            expires_at__lt=now,
        )
        .values_list("pk", flat=True)
    )

    expired = 0
    failed = 0

    for reservation_id in reservation_ids:
        try:
            reservation = Reservation.objects.get(pk=reservation_id)
            expire_reservation(reservation=reservation)
            expired += 1
        except Exception:
            failed += 1
            logger.exception(
                "Failed to expire reservation %s", reservation_id
            )

    logger.info(
        "expire_stale_reservations: expired=%s failed=%s",
        expired,
        failed,
    )
    return {"expired": expired, "failed": failed}


# ============================================================
# EXPIRE STALE INSPECTIONS
# ============================================================
@shared_task(name="transactions.expire_stale_inspections")
def expire_stale_inspections():
    """
    Complete every ACTIVE inspection whose `expires_at` has passed.
    """
    now = timezone.now()

    inspection_ids = list(
        InspectionPeriod.objects
        .filter(
            status=InspectionPeriod.Status.ACTIVE,
            expires_at__lt=now,
        )
        .values_list("pk", flat=True)
    )

    expired = 0
    failed = 0

    for inspection_id in inspection_ids:
        try:
            inspection = InspectionPeriod.objects.get(pk=inspection_id)
            expire_inspection_period(inspection=inspection)
            expired += 1
        except Exception:
            failed += 1
            logger.exception(
                "Failed to expire inspection %s", inspection_id
            )

    logger.info(
        "expire_stale_inspections: expired=%s failed=%s",
        expired,
        failed,
    )
    return {"expired": expired, "failed": failed}


# ============================================================
# WARN EXPIRING RESERVATIONS (6 hours)
# ============================================================
@shared_task(name="transactions.warn_expiring_reservations")
def warn_expiring_reservations():
    """
    Notify buyers whose ACTIVE reservation expires within
    RESERVATION_WARNING_HOURS. Skips if already warned.
    """
    now = timezone.now()
    cutoff = now + timedelta(hours=RESERVATION_WARNING_HOURS)

    reservations = list(
        Reservation.objects
        .filter(
            status=Reservation.Status.ACTIVE,
            expires_at__gte=now,
            expires_at__lte=cutoff,
        )
        .select_related(
            "transaction",
            "transaction__buyer",
            "transaction__listing",
            "transaction__deal_room",
        )
    )

    warned = 0
    from django.core.cache import cache

    for reservation in reservations:
        if not cache.add(f"warn_resv_{reservation.id}", "1", timeout=7200):
            continue
        transaction = reservation.transaction

        already_warned = Notification.objects.filter(
            recipient=transaction.buyer,
            notification_type=(
                Notification.NotificationType.RESERVATION_EXPIRING
            ),
            related_object_type="deal",
            related_object_id=transaction.deal_room_id,
        ).exists()

        if already_warned:
            continue

        hours_left = max(
            1,
            int(
                (reservation.expires_at - now).total_seconds() / 3600
            ),
        )

        lang = user_lang(transaction.buyer)
        with override(lang):
            create_notification(
                recipient=transaction.buyer,
                notification_type=(
                    Notification.NotificationType.RESERVATION_EXPIRING
                ),
                title=_("Reservation inakaribia kuisha"),
                message=_(
                    "Reservation yako ya Transaction #{id} ya '{title}' "
                    "inaisha baada ya saa {hours}. Tafadhali kamilisha "
                    "hatua zinazofuata."
                ).format(
                    id=transaction.id,
                    title=transaction.listing.title,
                    hours=hours_left,
                ),
                priority=Notification.Priority.HIGH,
                related_object_type="deal",
                related_object_id=transaction.deal_room_id,
                action_url=(
                    f"/dashboard/buyer/deals?deal={transaction.deal_room_id}"
                ),
                side="buyer",
            )

        warned += 1

    logger.info("warn_expiring_reservations: warned=%s", warned)
    return {"warned": warned}


# ============================================================
# EXPIRE UNPAID RESERVATIONS
# ============================================================
@shared_task(name="transactions.expire_unpaid_reservations")
def expire_unpaid_reservations():
    """Cancel PENDING_PAYMENT reservations whose payment window closed."""
    now = timezone.now()
    reservation_ids = list(
        Reservation.objects
        .filter(
            status=Reservation.Status.PENDING_PAYMENT,
            expires_at__lt=now,
            payment_status=Reservation.PaymentStatus.PENDING,
        )
        .values_list("pk", flat=True)
    )
    cancelled = 0
    failed = 0
    from django.db import transaction as db_transaction
    for rid in reservation_ids:
        try:
            with db_transaction.atomic():
                reservation = (
                    Reservation.objects.select_for_update(of=("self",))
                    .select_related("transaction", "transaction__listing")
                    .get(pk=rid)
                )
                if reservation.status != Reservation.Status.PENDING_PAYMENT:
                    continue
                transaction = reservation.transaction

                reservation.status = Reservation.Status.CANCELLED
                reservation.save(update_fields=["status", "updated_at"])

                if transaction.status in (
                    Transaction.Status.RESERVATION_PENDING,
                    Transaction.Status.RESERVED,
                    Transaction.Status.INSPECTION,
                ):
                    transaction.status = Transaction.Status.CANCELLED
                    transaction.cancelled_at = now
                    transaction.cancellation_reason = (
                        "Reservation payment window expired."
                    )
                    transaction.save(update_fields=[
                        "status", "cancelled_at",
                        "cancellation_reason", "updated_at",
                    ])

                # DealRoom isibaki ACCEPTED/RESERVED baada ya reservation
                # kuisha — sawazisha na transaction iliyoghairiwa.
                from apps.deals.models import DealRoom
                if transaction.deal_room_id:
                    DealRoom.objects.filter(
                        pk=transaction.deal_room_id,
                    ).exclude(
                        status__in=[
                            DealRoom.Status.COMPLETED,
                            DealRoom.Status.CANCELLED,
                        ],
                    ).update(
                        status=DealRoom.Status.CANCELLED,
                        updated_at=now,
                    )

                listing = Listing.objects.select_for_update().filter(
                    pk=transaction.listing_id
                ).first()
                reopened = False
                if listing and listing.status == Listing.Status.RESERVED:
                    listing.status = Listing.Status.LIVE
                    listing.save(update_fields=["status", "updated_at"])
                    reopened = True

                # Alichukua nafasi kupitia waiting list lakini hakulipa
                # kwa wakati -> arudishwe kwenye foleni.
                from .services.reservation import restore_waiting_list_entry
                if restore_waiting_list_entry(
                    reservation=reservation
                ) is not None:
                    reopened = True

            if reopened:
                try:
                    from apps.waiting_list.services.notifications import (
                        notify_waiting_buyers,
                    )
                    notify_waiting_buyers(listing=listing)
                except Exception:
                    logger.exception(
                        "waiting-list notify failed for listing %s",
                        listing.pk,
                    )

            cancelled += 1
        except Exception:
            failed += 1
            logger.exception("Failed to expire unpaid reservation %s", rid)
    logger.info("expire_unpaid_reservations: cancelled=%s failed=%s", cancelled, failed)
    return {"cancelled": cancelled, "failed": failed}


# ============================================================
# NOTIFY EXPIRING IN 5 MINUTES (MPYA)
# ============================================================
@shared_task(name="transactions.notify_expiring_in_5_minutes")
def notify_expiring_in_5_minutes():
    """
    Notify buyer 5 minutes before reservation expires.
    - In-app notification
    - Email notification
    - Skip kama tayari amepewa notification hii (using cache)
    """
    from django.core.cache import cache

    now = timezone.now()
    cutoff = now + timedelta(minutes=RESERVATION_5MIN_MINUTES)

    reservations = list(
        Reservation.objects
        .filter(
            status=Reservation.Status.ACTIVE,
            expires_at__gte=now,
            expires_at__lte=cutoff,
        )
        .select_related(
            "transaction",
            "transaction__buyer",
            "transaction__listing",
            "transaction__deal_room",
        )
    )

    notified = 0
    for reservation in reservations:
        cache_key = f"notify_5min_resv_{reservation.id}"
        if not cache.add(cache_key, "1", timeout=600):
            continue

        transaction = reservation.transaction
        minutes_left = max(
            1,
            int((reservation.expires_at - now).total_seconds() / 60),
        )

        # In-app
        lang = user_lang(transaction.buyer)
        with override(lang):
            create_notification(
                recipient=transaction.buyer,
                notification_type=(
                    Notification.NotificationType.RESERVATION_EXPIRING
                ),
                title=_("Reservation inaisha baada ya dakika 5"),
                message=_(
                    "Reservation yako ya Transaction #{id} ya '{title}' "
                    "inaisha baada ya dakika {minutes}. Tafadhali renew "
                    "ili uendelee kureserve, au cancel."
                ).format(
                    id=transaction.id,
                    title=transaction.listing.title,
                    minutes=minutes_left,
                ),
                priority=Notification.Priority.URGENT,
                related_object_type="deal",
                related_object_id=transaction.deal_room_id,
                action_url=(
                    f"/dashboard/buyer/deals?deal={transaction.deal_room_id}"
                ),
                side="buyer",
            )

        # Email
        try:
            send_reservation_expiring_email(
                buyer=transaction.buyer,
                reservation=reservation,
                minutes_left=minutes_left,
            )
        except Exception:
            logger.exception(
                "Failed to send email for reservation %s", reservation.id
            )

        notified += 1

    logger.info("notify_expiring_in_5_minutes: notified=%s", notified)
    return {"notified": notified}


# ============================================================
# NOTIFY WAITING LIST EXPIRING (MPYA)
# ============================================================
@shared_task(name="transactions.notify_waiting_list_expiring")
def notify_waiting_list_expiring():
    """
    Notify waiting list buyers kwamba reservation ya mali wanayosubiri
    inaisha karibu. Inawaomba wareserve.
    """
    from django.core.cache import cache
    from apps.waiting_list.models import WaitingListEntry

    now = timezone.now()
    cutoff = now + timedelta(minutes=RESERVATION_5MIN_MINUTES)

    reservations = list(
        Reservation.objects
        .filter(
            status=Reservation.Status.ACTIVE,
            expires_at__gte=now,
            expires_at__lte=cutoff,
        )
        .select_related(
            "transaction",
            "transaction__listing",
        )
    )

    notified = 0
    for reservation in reservations:
        listing = reservation.transaction.listing
        cache_key = f"notify_waitlist_expiring_{reservation.id}"
        if not cache.add(cache_key, "1", timeout=600):
            continue

        entries = (
            WaitingListEntry.objects
            .filter(
                listing=listing,
                status__in=["WAITING", "NOTIFIED"],
            )
            .select_related("buyer")
        )

        for entry in entries:
            try:
                lang = user_lang(entry.buyer)
                with override(lang):
                    create_notification(
                        recipient=entry.buyer,
                        notification_type=(
                            Notification.NotificationType.WAITING_LIST_AVAILABLE
                        ),
                        title=_("Nafasi inakaribia kufunguka: {title}").format(
                            title=listing.title,
                        ),
                        message=_(
                            "Mtu aliyekuwa ameshikilia mali '{title}' "
                            "anakaribia kumaliza muda wake wa reservation. "
                            "Bofya kuweka reservation yako mapema."
                        ).format(title=listing.title),
                        priority=Notification.Priority.HIGH,
                        related_object_type="Listing",
                        related_object_id=listing.id,
                        action_url=(
                            f"/dashboard/buyer/deals"
                            f"?listing={listing.id}&action=reserve"
                        ),
                        side="buyer",
                    )

                # Email kwa waiting list buyer
                try:
                    send_waiting_list_reservation_email(
                        buyer=entry.buyer,
                        listing=listing,
                    )
                except Exception:
                    logger.exception(
                        "Failed to send waiting-list email to user %s",
                        entry.buyer_id,
                    )

                notified += 1
            except Exception:
                logger.exception(
                    "Failed to notify waiting list user %s",
                    entry.buyer_id,
                )

    logger.info(
        "notify_waiting_list_expiring: notified=%s", notified,
    )
    return {"notified": notified}


# ============================================================
# RECONCILE STUCK RESERVED LISTINGS
# ============================================================
ACCEPTED_DEAL_GRACE_HOURS = 72


def _has_recent_accepted_deal(listing):
    from apps.deals.models import DealRoom
    return DealRoom.objects.filter(
        listing=listing,
        status=DealRoom.Status.ACCEPTED,
        updated_at__gte=(
            timezone.now() - timedelta(hours=ACCEPTED_DEAL_GRACE_HOURS)
        ),
    ).exists()


@shared_task(name="transactions.reconcile_stuck_reserved_listings")
def reconcile_stuck_reserved_listings():
    """
    Listing iliyo RESERVED lakini haina transaction inayoishikilia kihalali
    (RESERVED / INSPECTION / READY_FOR_FINAL_PAYMENT / DISPUTED)
    inarudishwa LIVE, na waiting list inaarifiwa.

    Safety net: inashughulikia mali zilizokwama (mf. expire_reservation
    ilishindwa katikati). Ni idempotent; ina grace ya dakika 10 ili
    isigongane na malipo/uanzishaji wa reservation unaoendelea.
    """
    from django.db import transaction as db_transaction
    from apps.waiting_list.services.notifications import notify_waiting_buyers

    now = timezone.now()
    holding = [
        Transaction.Status.PENDING,
        Transaction.Status.RESERVATION_PENDING,
        Transaction.Status.RESERVED,
        Transaction.Status.INSPECTION,
        Transaction.Status.READY_FOR_FINAL_PAYMENT,
        Transaction.Status.DISPUTED,
    ]

    ids = list(
        Listing.objects
        .filter(
            status=Listing.Status.RESERVED,
            updated_at__lt=now - timedelta(minutes=10),
        )
        .exclude(transactions__status__in=holding)
        .values_list("pk", flat=True)
    )

    reopened = 0
    failed = 0

    for pk in ids:
        try:
            with db_transaction.atomic():
                listing = Listing.objects.select_for_update().get(pk=pk)
                if listing.status != Listing.Status.RESERVED:
                    continue
                # Rudia ndani ya lock (huenda hali imebadilika)
                if Transaction.objects.filter(
                    listing=listing, status__in=holding,
                ).exists():
                    continue
                if _has_recent_accepted_deal(listing):
                    continue
                listing.status = Listing.Status.LIVE
                listing.save(update_fields=["status", "updated_at"])
            reopened += 1
            try:
                notify_waiting_buyers(listing=listing)
            except Exception:
                logger.exception(
                    "waiting-list notify failed for listing %s", pk
                )
        except Exception:
            failed += 1
            logger.exception("reconcile failed for listing %s", pk)

    logger.info(
        "reconcile_stuck_reserved_listings: reopened=%s failed=%s",
        reopened,
        failed,
    )
    return {"reopened": reopened, "failed": failed}


# ============================================================
# EXPIRE OVERDUE FINAL PAYMENTS
# ============================================================
@shared_task(name="transactions.expire_overdue_payments")
def expire_overdue_payments_task():
    """
    - Mnunuzi hakulipa ndani ya saa 72 -> transaction inaghairiwa, mali
      inarudi sokoni.
    - Muuzaji hakujibu uthibitisho wa malipo ndani ya saa 1 -> rufaa admin.
    Awali service hii haikuwa na task wala beat entry, kwa hiyo muda
    haukuwa ukitekelezwa.
    """
    from .services.payment_expiry import expire_overdue_payments
    result = expire_overdue_payments()
    logger.info("expire_overdue_payments: %s", result)
    return result
