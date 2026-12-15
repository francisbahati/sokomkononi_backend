"""
Dispute resolution for transactions.

A transaction can enter DISPUTED status from:

    - submit_buyer_decision (NOT_AS_DESCRIBED / REQUEST_NEGOTIATION)
    - expire_inspection_period (buyer never submitted a decision)
    - open_payment_appeal / reject_final_payment_proof (3rd rejection) /
      expire_overdue_payments (seller silent) — off-platform payment
      disputes (see Transaction.dispute_reason)

Only an admin can move a transaction out of DISPUTED:

    - COMPLETED: deal is honoured; listing -> SOLD
    - CANCELLED: deal is cancelled; listing -> AVAILABLE
"""

import logging

from django.db import transaction as db_transaction
from django.utils import timezone
from django.utils.translation import gettext as _, override
from rest_framework.exceptions import ValidationError

from apps.deals.models import DealRoom
from apps.deals.services.system_messages import post_system_message
from apps.listings.models import Listing
from apps.notifications.models import Notification
from apps.notifications.services.notification import create_notification

from ..models import InspectionPeriod, Reservation, Transaction
from ._lang import user_lang


RESOLUTION_COMPLETED = "COMPLETED"
RESOLUTION_CANCELLED = "CANCELLED"

VALID_RESOLUTIONS = {RESOLUTION_COMPLETED, RESOLUTION_CANCELLED}

logger = logging.getLogger(__name__)


def _lock_listing(listing_id):
    """
    Funga Listing kwa update — pamoja na iliyo kwenye kikapu (soft-deleted).
    `Listing.objects` inaficha zilizofutwa, na muamala unaweza kuwa na tangazo
    lililofutwa (mf. muuzaji/admin alilifuta) — hapo `.get()` ilitupa
    DoesNotExist na kughairi kulishindikana kwa 500.
    """
    manager = getattr(Listing, "all_objects", Listing.objects)
    return manager.select_for_update().get(pk=listing_id)


@db_transaction.atomic
def resolve_dispute(
    *,
    transaction,
    admin_user,
    resolution,
    note="",
):
    """
    Resolve a DISPUTED transaction. Staff-only.
    """
    if not admin_user or not admin_user.is_authenticated:
        raise ValidationError(
            "Lazima uwe umeingia kwenye akaunti."
        )

    if not admin_user.is_staff:
        raise ValidationError(
            "Ni wasimamizi pekee wanaoweza kutatua mgogoro."
        )

    if resolution not in VALID_RESOLUTIONS:
        raise ValidationError(
            "Uamuzi wa mgogoro si sahihi. "
            "Tumia COMPLETED au CANCELLED."
        )

    note = (note or "").strip()

    transaction = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related(
            "listing",
            "deal_room",
            "buyer",
            "seller",
        )
        .get(pk=transaction.pk)
    )

    if transaction.status != Transaction.Status.DISPUTED:
        raise ValidationError(
            "Transaction hii haipo kwenye hali ya mgogoro."
        )

    now = timezone.now()

    if resolution == RESOLUTION_COMPLETED:
        _resolve_as_completed(
            transaction=transaction,
            note=note,
            now=now,
            admin_user=admin_user,
        )
    else:
        _resolve_as_cancelled(
            transaction=transaction,
            note=note,
            now=now,
            admin_user=admin_user,
        )

    # Muda wa malipo haufai tena baada ya uamuzi wa admin
    transaction.final_payment_due_at = None
    transaction.seller_response_due_at = None
    transaction.save()

    post_system_message(
        deal_room_id=transaction.deal_room_id,
        code="DISPUTE_RESOLVED",
        actor=admin_user,
        data={
            "resolution": resolution,
            "note": note,
            "key": f"resolved-{transaction.pk}",
        },
    )
    return transaction


@db_transaction.atomic
def admin_cancel_transaction(*, transaction, admin_user, reason):
    """
    Admin anaghairi Transaction inayoendelea (reservation, inspection,
    malipo ya mwisho, au mgogoro) — si lazima iwe DISPUTED.

    Inafanya yale yale ya `_resolve_as_cancelled`: tangazo linarudi LIVE,
    reservation na inspection zinaghairiwa, wahusika wanaarifiwa, na
    waiting list inaarifiwa. Ada ya reservation HAIRUDISHWI hapa —
    admin anaamua kupitia refund_deal_payments.
    """
    if not admin_user or not admin_user.is_authenticated or not admin_user.is_staff:
        raise ValidationError("Ni wasimamizi pekee wanaoweza kughairi muamala.")

    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("Sababu ya kughairi ni lazima.")

    locked = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related("listing", "deal_room", "buyer", "seller")
        .get(pk=transaction.pk)
    )

    if locked.status in (
        Transaction.Status.COMPLETED,
        Transaction.Status.CANCELLED,
    ):
        raise ValidationError(
            "Transaction hii tayari imekwisha (imekamilika au imeghairiwa)."
        )

    _resolve_as_cancelled(
        transaction=locked,
        note=reason,
        now=timezone.now(),
        admin_user=admin_user,
        via_dispute=False,
    )
    locked.final_payment_due_at = None
    locked.seller_response_due_at = None
    locked.save()
    return locked


def _resolve_as_completed(*, transaction, note, now, admin_user=None):
    transaction.status = Transaction.Status.COMPLETED
    transaction.dispute_resolved_by = admin_user
    transaction.dispute_resolution_note = note
    transaction.completed_at = now
    transaction.cancellation_reason = ""

    note_text = note or "Mgogoro umetatuliwa kwa manufaa ya mauzo."
    transaction.buyer_decision_note = (
        (transaction.buyer_decision_note + " | " + note_text)
        if transaction.buyer_decision_note
        else note_text
    )

    listing = _lock_listing(transaction.listing_id)
    listing.status = Listing.Status.SOLD
    listing.save(update_fields=["status", "updated_at"])

    deal_room = DealRoom.objects.select_for_update().get(
        pk=transaction.deal_room_id
    )
    deal_room.status = DealRoom.Status.COMPLETED
    deal_room.save(update_fields=["status", "updated_at"])

    reservation = getattr(transaction, "reservation", None)
    if reservation and reservation.status in (
        Reservation.Status.PENDING_PAYMENT,
        Reservation.Status.ACTIVE,
    ):
        reservation.status = Reservation.Status.COMPLETED
        reservation.save(update_fields=["status", "updated_at"])

    inspection = getattr(transaction, "inspection_period", None)
    if inspection:
        inspection.status = InspectionPeriod.Status.COMPLETED
        inspection.completed_at = now
        inspection.save(
            update_fields=["status", "completed_at", "updated_at"]
        )

    recipients = [transaction.buyer, transaction.seller]
    for recipient in recipients:
        lang = user_lang(recipient)

        def _send(recipient=recipient, lang=lang):
          # Arifa isivunje commit-hook: kosa linalogiwa tu.
          try:
            with override(lang):
                create_notification(
                    recipient=recipient,
                    notification_type=(
                        Notification.NotificationType.TRANSACTION_COMPLETED
                    ),
                    title=_("Mgogoro umetatuliwa — Transaction imekamilika"),
                    message=_(
                        "Mgogoro wa Transaction #{id} umetatuliwa na "
                        "msimamizi. Transaction imekamilika na tangazo "
                        "limewekwa SOLD."
                    ).format(id=transaction.id),
                    priority=Notification.Priority.URGENT,
                    related_object_type="Transaction",
                    related_object_id=transaction.id,
                    action_url=f"/transactions/{transaction.id}",
                )
          except Exception:
            logger.exception(
                "completion notification failed: txn=%s recipient=%s",
                transaction.id, getattr(recipient, "pk", None),
            )

        db_transaction.on_commit(_send)


def _resolve_as_cancelled(
    *, transaction, note, now, admin_user=None, via_dispute=True,
):
    transaction.status = Transaction.Status.CANCELLED
    if via_dispute:
        transaction.dispute_resolved_by = admin_user
        transaction.dispute_resolution_note = note
    transaction.cancelled_at = now
    transaction.cancellation_reason = note or (
        "Mgogoro umetatuliwa kwa kughairi muamala."
        if via_dispute
        else "Imeghairiwa na msimamizi."
    )

    listing = _lock_listing(transaction.listing_id)
    listing_reopened = False
    # Tangazo lililo kwenye kikapu haliirudishwi hewani kwa kughairi muamala.
    if not getattr(listing, "is_deleted", False) and listing.status in [
        Listing.Status.RESERVED,
        Listing.Status.SOLD,
    ]:
        listing.status = Listing.Status.LIVE
        listing.save(update_fields=["status", "updated_at"])
        listing_reopened = True

    deal_room = DealRoom.objects.select_for_update().get(
        pk=transaction.deal_room_id
    )
    if deal_room.status != DealRoom.Status.COMPLETED:
        deal_room.status = DealRoom.Status.CANCELLED
        deal_room.save(update_fields=["status", "updated_at"])

    reservation = getattr(transaction, "reservation", None)
    if reservation and reservation.status in [
        Reservation.Status.PENDING_PAYMENT,
        Reservation.Status.ACTIVE,
    ]:
        reservation.status = Reservation.Status.CANCELLED
        reservation.save(update_fields=["status", "updated_at"])

    inspection = getattr(transaction, "inspection_period", None)
    if inspection and inspection.status in [
        InspectionPeriod.Status.PENDING,
        InspectionPeriod.Status.ACTIVE,
    ]:
        inspection.status = InspectionPeriod.Status.CANCELLED
        inspection.save(update_fields=["status", "updated_at"])

    for recipient in (transaction.buyer, transaction.seller):
        lang = user_lang(recipient)
        with override(lang):
            if via_dispute:
                _title = _("Mgogoro umetatuliwa — Transaction imeghairiwa")
                _message = _(
                    "Mgogoro wa Transaction #{id} umetatuliwa na "
                    "msimamizi. Transaction imeghairiwa na tangazo "
                    "limerudishwa hewani."
                ).format(id=transaction.id) if listing_reopened else _(
                    "Mgogoro wa Transaction #{id} umetatuliwa na "
                    "msimamizi. Transaction imeghairiwa."
                ).format(id=transaction.id)
            else:
                _title = _("Transaction imeghairiwa na msimamizi")
                _message = _(
                    "Transaction #{id} imeghairiwa na msimamizi. "
                    "Sababu: {reason}."
                ).format(id=transaction.id, reason=note or "—")
                if listing_reopened:
                    _message += " " + _("Tangazo limerudishwa hewani.")
            # Arifa isivunje kughairi: savepoint kila mpokeaji, kosa linalogiwa tu.
            try:
                with db_transaction.atomic():
                    create_notification(
                        recipient=recipient,
                        notification_type=(
                            Notification.NotificationType.TRANSACTION_CANCELLED
                        ),
                        title=_title,
                        message=_message,
                        priority=Notification.Priority.URGENT,
                        related_object_type="Transaction",
                        related_object_id=transaction.id,
                        action_url=f"/transactions/{transaction.id}",
                    )
            except Exception:
                logger.exception(
                    "cancel notification failed: txn=%s recipient=%s",
                    transaction.id, getattr(recipient, "pk", None),
                )

    if listing_reopened:
        # Import + wito ndani ya callback salama: kosa hapa (baada ya commit)
        # lisigeuke 500 wakati kughairi tayari kumehifadhiwa.
        def _notify_waiting():
            try:
                from apps.waiting_list.services.notifications import (
                    notify_waiting_buyers,
                )
                notify_waiting_buyers(listing=listing)
            except Exception:
                logger.exception(
                    "waiting-list notification failed: listing=%s", listing.pk,
                )

        db_transaction.on_commit(_notify_waiting)