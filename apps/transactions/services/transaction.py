import logging
logger = logging.getLogger(__name__)
from django.db import transaction as db_transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.deals.models import DealRoom
from apps.deals.services.system_messages import post_system_message

from . import payment_rules as rules
from django.utils.translation import gettext as _, override

from ._lang import user_lang
from apps.listings.models import Listing
from apps.waiting_list.services.notifications import notify_waiting_buyers

from ..models import InspectionPeriod, Reservation, Transaction
from .notifications import (
    notify_buyer_decision,
    notify_payment_confirmed,
    notify_payment_dispute_opened,
    notify_payment_proof_uploaded,
    notify_transaction_cancelled,
    notify_transaction_completed,
    notify_transaction_created,
)


# ============================================================
# DEAL ROOM STATUS SYNC HELPER
# ============================================================
def _sync_deal_room_status(*, transaction, new_status):
    """
    Syncs DealRoom.status na transaction lifecycle ili baada ya
    page refresh, buyer/seller aone hali sahihi.

    Idempotent — saves tu kama status imebadilika.
    """
    try:
        deal_room = DealRoom.objects.select_for_update().get(
            pk=transaction.deal_room_id,
        )
    except DealRoom.DoesNotExist:
        logger.warning(
            "DealRoom #%s haipo kwa transaction #%s",
            transaction.deal_room_id, transaction.pk,
        )
        return None

    if deal_room.status == new_status:
        return deal_room

    deal_room.status = new_status
    deal_room.save(update_fields=["status", "updated_at"])
    return deal_room


# ============================================================
# CREATE
# ============================================================
@db_transaction.atomic
def create_transaction_from_deal_room(*, deal_room, user):
    if not user or not user.is_authenticated:
        raise ValidationError("Lazima uwe umeingia kwenye akaunti.")
    if not user.is_active:
        raise ValidationError(
            "Akaunti yako haipo active."
        )
    if deal_room.status != DealRoom.Status.ACCEPTED:
        raise ValidationError(
            "Transaction inaweza kuundwa tu baada ya Deal Room "
            "kukubaliana bei."
        )
    if deal_room.agreed_price is None:
        raise ValidationError("Deal Room haina bei iliyokubaliwa.")
    if user.id not in [deal_room.buyer_id, deal_room.seller_id]:
        raise ValidationError(
            "Huruhusiwi kuunda Transaction ya Deal Room hii."
        )

    if Transaction.objects.select_for_update().filter(
        deal_room=deal_room,
    ).exists():
        raise ValidationError(
            "Transaction tayari imeundwa kwa Deal Room hii."
        )

    listing = Listing.objects.select_for_update().get(
        pk=deal_room.listing_id,
    )

    if listing.status not in [
        Listing.Status.LIVE,
        Listing.Status.RESERVED,   # accept_offer already reserved it
    ]:
        raise ValidationError(
            "Tangazo hili halipo kwenye hali ya AVAILABLE au RESERVED."
        )

    transaction = Transaction.objects.create(
        deal_room=deal_room,
        listing=listing,
        buyer=deal_room.buyer,
        seller=deal_room.seller,
        agreed_price=deal_room.agreed_price,
        status=Transaction.Status.RESERVATION_PENDING,
    )

    db_transaction.on_commit(
        lambda: notify_transaction_created(transaction=transaction)
    )
    return transaction


# ============================================================
# BUYER DECISION (inspection outcome)
# ============================================================
@db_transaction.atomic
def submit_buyer_decision(*, transaction, buyer, decision, note=""):
    transaction = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related("listing", "buyer", "seller")
        .get(pk=transaction.pk)
    )

    if buyer.id != transaction.buyer_id:
        raise ValidationError(
            "Uamuzi huu unaweza kufanywa na mnunuzi pekee."
        )
    if transaction.status != Transaction.Status.INSPECTION:
        raise ValidationError(
            "Uamuzi unaweza kufanywa wakati wa inspection pekee."
        )

    valid_decisions = {
        Transaction.BuyerDecision.READY_FOR_FINAL_PAYMENT,
        Transaction.BuyerDecision.NOT_AS_DESCRIBED,
        Transaction.BuyerDecision.REQUEST_NEGOTIATION,
        Transaction.BuyerDecision.CANCEL_TRANSACTION,
    }
    if decision not in valid_decisions:
        raise ValidationError("Uamuzi wa mnunuzi si sahihi.")

    note = (note or "").strip()
    if decision in {
        Transaction.BuyerDecision.NOT_AS_DESCRIBED,
        Transaction.BuyerDecision.REQUEST_NEGOTIATION,
        Transaction.BuyerDecision.CANCEL_TRANSACTION,
    } and not note:
        raise ValidationError(
            "Tafadhali toa maelezo ya uamuzi wako."
        )

    now = timezone.now()
    transaction.buyer_decision = decision
    transaction.buyer_decision_note = note
    transaction.buyer_decision_at = now

    listing_reopened = False

    if decision == Transaction.BuyerDecision.READY_FOR_FINAL_PAYMENT:
        transaction.status = Transaction.Status.READY_FOR_FINAL_PAYMENT
        transaction.final_payment_due_at = rules.final_payment_deadline(now)
        inspection = getattr(transaction, "inspection_period", None)
        if inspection and inspection.status == InspectionPeriod.Status.ACTIVE:
            inspection.status = InspectionPeriod.Status.COMPLETED
            inspection.completed_at = now
            inspection.save(update_fields=["status", "completed_at", "updated_at"])
    elif decision in {
        Transaction.BuyerDecision.NOT_AS_DESCRIBED,
        Transaction.BuyerDecision.REQUEST_NEGOTIATION,
    }:
        transaction.status = Transaction.Status.DISPUTED
    elif decision == Transaction.BuyerDecision.CANCEL_TRANSACTION:
        transaction.status = Transaction.Status.CANCELLED
        transaction.cancelled_at = now
        transaction.cancellation_reason = note

        listing = Listing.objects.select_for_update().get(
            pk=transaction.listing_id,
        )
        if listing.status in [
            Listing.Status.RESERVED, Listing.Status.SOLD,
        ]:
            listing.status = Listing.Status.LIVE
            listing.save(update_fields=["status", "updated_at"])
            listing_reopened = True

        # Funga pia Reservation na InspectionPeriod ili zisibaki ACTIVE
        # (vinginevyo cron za expire zinaendelea kuzigusa transaction
        # iliyoghairiwa na kutuma arifa zisizo sahihi).
        reservation = getattr(transaction, "reservation", None)
        if reservation and reservation.status in [
            Reservation.Status.PENDING_PAYMENT, Reservation.Status.ACTIVE,
        ]:
            reservation.status = Reservation.Status.CANCELLED
            reservation.save(update_fields=["status", "updated_at"])
        inspection = getattr(transaction, "inspection_period", None)
        if inspection and inspection.status in [
            InspectionPeriod.Status.PENDING, InspectionPeriod.Status.ACTIVE,
        ]:
            inspection.status = InspectionPeriod.Status.CANCELLED
            inspection.save(update_fields=["status", "updated_at"])

    transaction.save(update_fields=[
        "buyer_decision", "buyer_decision_note", "buyer_decision_at",
        "status", "cancelled_at", "cancellation_reason", "updated_at",
        "final_payment_due_at",
    ])

    # ── Ujumbe wa mfumo kwenye chat ──
    if decision == Transaction.BuyerDecision.READY_FOR_FINAL_PAYMENT:
        post_system_message(
            deal_room_id=transaction.deal_room_id, code="INSPECTION_PASSED",
            actor=buyer,
            data={
                "amount": str(transaction.agreed_price),
                "due_at": transaction.final_payment_due_at.isoformat(),
                "window_hours": rules.FINAL_PAYMENT_WINDOW_HOURS,
            },
        )
    elif decision in {
        Transaction.BuyerDecision.NOT_AS_DESCRIBED,
        Transaction.BuyerDecision.REQUEST_NEGOTIATION,
    }:
        post_system_message(
            deal_room_id=transaction.deal_room_id, code="DISPUTED",
            actor=buyer, data={"decision": decision, "note": note},
        )
    elif decision == Transaction.BuyerDecision.CANCEL_TRANSACTION:
        post_system_message(
            deal_room_id=transaction.deal_room_id, code="INSPECTION_CANCELLED",
            actor=buyer, data={"note": note},
        )

    # ── Sync DealRoom.status ili ibaki baada ya refresh ──
    if decision == Transaction.BuyerDecision.READY_FOR_FINAL_PAYMENT:
        _sync_deal_room_status(
            transaction=transaction,
            new_status=DealRoom.Status.AWAITING_FINAL_PAYMENT,
        )
    elif decision == Transaction.BuyerDecision.CANCEL_TRANSACTION:
        _sync_deal_room_status(
            transaction=transaction,
            new_status=DealRoom.Status.CANCELLED,
        )

    db_transaction.on_commit(
        lambda: notify_buyer_decision(transaction=transaction)
    )
    if listing_reopened:
        from apps.waiting_list.services.notifications import notify_waiting_buyers
        db_transaction.on_commit(lambda: notify_waiting_buyers(listing=listing))
    return transaction


# ============================================================
# UPLOAD FINAL PAYMENT PROOF
# ============================================================
@db_transaction.atomic
def upload_final_payment_proof(
    *, transaction, buyer, proof, payment_reference="",
):
    transaction = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related("listing", "buyer", "seller")
        .get(pk=transaction.pk)
    )

    if buyer.id != transaction.buyer_id:
        raise ValidationError(
            "Ushahidi wa malipo unaweza kupakiwa na mnunuzi pekee."
        )
    if transaction.status != Transaction.Status.READY_FOR_FINAL_PAYMENT:
        raise ValidationError(
            "Transaction haipo tayari kwa malipo ya mwisho."
        )
    if not proof:
        raise ValidationError("Ushahidi wa malipo unahitajika.")
    if proof.size > 10 * 1024 * 1024:
        raise ValidationError("Faili haliwezi kuzidi 10MB.")

    # ── Zuia kupakia proof mara mbili ──
    # Seller anaweza ku-reject (ambayo inafuta proof), ndio buyer aweze
    # kupakia tena.
    if transaction.final_payment_uploaded_at:
        raise ValidationError(
            "Ushahidi wa malipo tayari umepakiwa. "
            "Tafadhali subiri muuzaji athibitishe au akatae."
        )

    now = timezone.now()
    if (transaction.proof_attempts or 0) >= rules.MAX_PROOF_ATTEMPTS:
        raise ValidationError(
            "Umefikia kikomo cha majaribio "
            f"{rules.MAX_PROOF_ATTEMPTS} ya kupakia uthibitisho. "
            "Tafadhali omba msaada kwa timu ya SokoMkononi."
        )
    if (
        transaction.final_payment_due_at
        and now > transaction.final_payment_due_at
    ):
        raise ValidationError(
            "Muda wa kulipa umeisha. Deal hii itaghairiwa."
        )

    transaction.final_payment_proof = proof
    transaction.final_payment_reference = (payment_reference or "").strip()
    transaction.final_payment_uploaded_at = now
    transaction.proof_attempts = (transaction.proof_attempts or 0) + 1
    transaction.seller_response_due_at = rules.seller_response_deadline(now)
    transaction.save(update_fields=[
        "final_payment_proof", "final_payment_reference",
        "final_payment_uploaded_at", "proof_attempts",
        "seller_response_due_at", "updated_at",
    ])

    # Sync DealRoom → PAYMENT_PROOF_SUBMITTED
    _sync_deal_room_status(
        transaction=transaction,
        new_status=DealRoom.Status.PAYMENT_PROOF_SUBMITTED,
    )
    post_system_message(
        deal_room_id=transaction.deal_room_id, code="PROOF_SUBMITTED", actor=buyer,
        data={
            "reference": transaction.final_payment_reference,
            "attempt": transaction.proof_attempts,
            "attempts_max": rules.MAX_PROOF_ATTEMPTS,
            "respond_by": transaction.seller_response_due_at.isoformat(),
            "key": f"proof-{transaction.pk}-{int(transaction.final_payment_uploaded_at.timestamp())}",
        },
    )

    db_transaction.on_commit(
        lambda: notify_payment_proof_uploaded(transaction=transaction)
    )
    return transaction


# ============================================================
# REJECT FINAL PAYMENT PROOF (seller)
# ============================================================
@db_transaction.atomic
def reject_final_payment_proof(*, transaction, seller, reason=""):
    """
    Muuzaji anakataa uthibitisho wa malipo (bado hajapokea malipo).
    Inafuta proof ili buyer aweze kupakia tena.

    DealRoom.status → AWAITING_FINAL_PAYMENT (ili buyer aone panel tena)
    Transaction.status inabaki READY_FOR_FINAL_PAYMENT.
    """
    transaction = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related("listing", "buyer", "seller")
        .get(pk=transaction.pk)
    )

    if seller.id != transaction.seller_id:
        raise ValidationError(
            "Ni muuzaji pekee anayeweza kukataa uthibitisho."
        )
    if transaction.status != Transaction.Status.READY_FOR_FINAL_PAYMENT:
        raise ValidationError(
            "Transaction haipo kwenye hatua ya malipo ya mwisho."
        )
    if not transaction.final_payment_proof:
        raise ValidationError("Hakuna uthibitisho wa malipo uliopakiwa.")

    reason = (reason or "").strip()

    # Futa proof — buyer anaweza kupakia tena
    transaction.final_payment_proof = None
    transaction.final_payment_reference = ""
    transaction.final_payment_uploaded_at = None
    transaction.seller_response_due_at = None
    attempts_left = max(
        0, rules.MAX_PROOF_ATTEMPTS - (transaction.proof_attempts or 0)
    )
    exhausted = attempts_left == 0
    if exhausted:
        # Majaribio yote yametumika: rufaa kwa admin (si kitanzi bila mwisho)
        transaction.status = Transaction.Status.DISPUTED
        transaction.dispute_reason = rules.DISPUTE_PROOF_REJECTED_MAX
    else:
        # Mnunuzi apewe dirisha jipya la kulipa/kupakia tena
        transaction.final_payment_due_at = rules.final_payment_deadline(
            timezone.now()
        )
    transaction.save(update_fields=[
        "final_payment_due_at",
        "final_payment_proof", "final_payment_reference",
        "final_payment_uploaded_at", "seller_response_due_at",
        "status", "dispute_reason", "updated_at",
    ])

    # Sync DealRoom → AWAITING_FINAL_PAYMENT (buyer apakie tena)
    # Kama majaribio yameisha, usimrudishe buyer kwenye hatua ya kupakia.
    if not exhausted:
        _sync_deal_room_status(
            transaction=transaction,
            new_status=DealRoom.Status.AWAITING_FINAL_PAYMENT,
        )
    post_system_message(
        deal_room_id=transaction.deal_room_id, code="PROOF_REJECTED",
        actor=seller,
        data={"reason": reason, "attempts_left": attempts_left},
    )
    if exhausted:
        post_system_message(
            deal_room_id=transaction.deal_room_id, code="APPEAL_OPENED",
            actor=seller,
            data={"reason": rules.DISPUTE_PROOF_REJECTED_MAX},
        )
        db_transaction.on_commit(
            lambda: notify_payment_dispute_opened(transaction=transaction)
        )

    # Notification kwa mnunuzi
        # Notification kwa mnunuzi
    try:
        from apps.notifications.models import Notification
        from apps.notifications.services.notification import create_notification

        lang = user_lang(transaction.buyer)
        with override(lang):
            create_notification(
                recipient=transaction.buyer,
                notification_type=Notification.NotificationType.GENERAL,
                title=_("Uthibitisho wa malipo haujapokelewa"),
                message=_(
                    "Muuzaji hajapokea malipo yako ya Transaction #{id}"
                ).format(id=transaction.pk)
                + (f". " + _("Sababu: {reason}").format(reason=reason) if reason else ".")
                + (
                    " " + _("Tafadhali pakia uthibitisho mpya.")
                    if not exhausted else ""
                ),
                priority=Notification.Priority.HIGH,
                related_object_type="Transaction",
                related_object_id=transaction.pk,
                action_url=f"/transactions/{transaction.pk}",
            )
    except Exception:
        logger.exception("reject proof notification failed")

    logger.info(
        "Payment proof rejected for transaction %s by seller %s. Reason: %s",
        transaction.pk, seller.pk, reason or "(none)",
    )
    return transaction


# ============================================================
# SELLER CONFIRM PAYMENT
# ============================================================
@db_transaction.atomic
def seller_confirm_final_payment(*, transaction, seller):
    transaction = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related("listing", "deal_room", "buyer", "seller")
        .get(pk=transaction.pk)
    )

    if seller.id != transaction.seller_id:
        raise ValidationError(
            "Uthibitisho wa malipo unaweza kufanywa na muuzaji pekee."
        )
    if transaction.status != Transaction.Status.READY_FOR_FINAL_PAYMENT:
        raise ValidationError(
            "Transaction haipo kwenye hatua ya malipo ya mwisho."
        )
    if not transaction.final_payment_proof:
        raise ValidationError(
            "Mnunuzi bado hajapakia ushahidi wa malipo ya mwisho."
        )
    if transaction.seller_confirmed_payment:
        raise ValidationError("Malipo tayari yamethibitishwa.")

    inspection = getattr(transaction, "inspection_period", None)
    if inspection and inspection.status != InspectionPeriod.Status.COMPLETED:
        raise ValidationError(
            "Inspection period bado haijakamilika."
        )

    now = timezone.now()
    transaction.seller_confirmed_payment = True
    transaction.seller_confirmed_at = now
    transaction.status = Transaction.Status.COMPLETED
    transaction.completed_at = now
    transaction.seller_response_due_at = None
    transaction.save(update_fields=[
        "seller_confirmed_payment", "seller_confirmed_at",
        "status", "completed_at", "seller_response_due_at", "updated_at",
    ])

    listing = Listing.objects.select_for_update().get(
        pk=transaction.listing_id,
    )
    listing.status = Listing.Status.SOLD
    listing.save(update_fields=["status", "updated_at"])

    deal_room = DealRoom.objects.select_for_update().get(
        pk=transaction.deal_room_id,
    )
    deal_room.status = DealRoom.Status.COMPLETED
    deal_room.save(update_fields=["status", "updated_at"])
    post_system_message(
        deal_room_id=transaction.deal_room_id, code="COMPLETED", actor=seller,
    )

    reservation = getattr(transaction, "reservation", None)
    if reservation:
        reservation.status = Reservation.Status.COMPLETED
        reservation.save(update_fields=["status", "updated_at"])

    if inspection:
        inspection.status = InspectionPeriod.Status.COMPLETED
        inspection.completed_at = now
        inspection.save(
            update_fields=["status", "completed_at", "updated_at"],
        )

    db_transaction.on_commit(lambda: _fire_completion_side_effects(
        transaction=transaction, listing=listing,
    ))
    return transaction


def _fire_completion_side_effects(*, transaction, listing):
    try:
        notify_payment_confirmed(transaction=transaction)
        notify_transaction_completed(transaction=transaction)
    except Exception:
        logger.exception(
            "Completion notifications failed for transaction %s",
            transaction.pk,
        )


# ============================================================
# CANCEL TRANSACTION
# ============================================================
@db_transaction.atomic
def cancel_transaction(*, transaction, user, reason, silent=False):
    transaction = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related("listing", "deal_room", "buyer", "seller")
        .get(pk=transaction.pk)
    )

    if user.id not in [transaction.buyer_id, transaction.seller_id] \
            and not user.is_staff:
        raise ValidationError("Huruhusiwi kughairi Transaction hii.")

    if transaction.status in [
        Transaction.Status.COMPLETED, Transaction.Status.CANCELLED,
    ]:
        raise ValidationError("Transaction hii haiwezi kughairiwa tena.")

    if transaction.status == Transaction.Status.DISPUTED and not user.is_staff:
        raise ValidationError(
            "Transaction iliyo kwenye mgogoro inaweza kufungwa na admin pekee."
        )

    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("Sababu ya kughairi inahitajika.")

    now = timezone.now()
    transaction.status = Transaction.Status.CANCELLED
    transaction.cancelled_at = now
    transaction.cancellation_reason = reason
    transaction.save(update_fields=[
        "status", "cancelled_at", "cancellation_reason", "updated_at",
    ])

    listing = Listing.objects.select_for_update().get(
        pk=transaction.listing_id,
    )
    listing_was_reopened = False
    if listing.status in [Listing.Status.RESERVED, Listing.Status.SOLD]:
        listing.status = Listing.Status.LIVE
        listing.save(update_fields=["status", "updated_at"])
        listing_was_reopened = True

    deal_room = DealRoom.objects.select_for_update().get(
        pk=transaction.deal_room_id,
    )
    if deal_room.status != DealRoom.Status.COMPLETED:
        deal_room.status = DealRoom.Status.CANCELLED
        deal_room.save(update_fields=["status", "updated_at"])

    reservation = getattr(transaction, "reservation", None)
    if reservation and reservation.status in [
        Reservation.Status.PENDING_PAYMENT, Reservation.Status.ACTIVE,
    ]:
        reservation.status = Reservation.Status.CANCELLED
        reservation.save(update_fields=["status", "updated_at"])

    inspection = getattr(transaction, "inspection_period", None)
    if inspection and inspection.status in [
        InspectionPeriod.Status.PENDING, InspectionPeriod.Status.ACTIVE,
    ]:
        inspection.status = InspectionPeriod.Status.CANCELLED
        inspection.save(update_fields=["status", "updated_at"])

    if not silent and user.id in [
        transaction.buyer_id, transaction.seller_id,
    ]:
        db_transaction.on_commit(
            lambda: notify_transaction_cancelled(
                transaction=transaction,
                cancelled_by=user,
                reason=reason,
            )
        )

    if listing_was_reopened:
        db_transaction.on_commit(
            lambda: notify_waiting_buyers(listing=listing)
        )

    return transaction


# ============================================================
# RELEASE RESERVED LISTING (admin)
# ============================================================
DEFAULT_RELEASE_REASON = (
    "Mnunuzi hakukamilisha ununuzi. Ada ya reservation haitarudishwa."
)


@db_transaction.atomic
def release_reserved_listing(*, listing_id, admin_user, reason=""):
    from apps.deals.models import NegotiationOffer

    reason = (reason or "").strip() or DEFAULT_RELEASE_REASON

    listing = Listing.objects.select_for_update().get(pk=listing_id)
    if listing.status != Listing.Status.RESERVED:
        raise ValidationError("Tangazo hili halijahifadhiwa (si RESERVED).")

    # Kesi 1: kuna Transaction hai -> tumia cancel_transaction iliyopo.
    tx = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related("deal_room")
        .filter(listing=listing)
        .exclude(status__in=[
            Transaction.Status.COMPLETED,
            Transaction.Status.CANCELLED,
        ])
        .order_by("-created_at")
        .first()
    )
    if tx:
        if tx.deal_room.status == DealRoom.Status.PAYMENT_PROOF_SUBMITTED:
            raise ValidationError(
                "Mnunuzi ametuma uthibitisho wa malipo ya mwisho. "
                "Kagua deal hiyo kwanza."
            )
        cancel_transaction(transaction=tx, user=admin_user, reason=reason)
        listing.refresh_from_db()
        return listing

    # Kesi 2: hakuna Transaction, deal bado ACCEPTED -> ighairi mwenyewe.
    room = (
        DealRoom.objects.select_for_update()
        .filter(listing=listing, status=DealRoom.Status.ACCEPTED)
        .first()
    )
    if room:
        room.status = DealRoom.Status.CANCELLED
        room.save(update_fields=["status", "updated_at"])
        NegotiationOffer.objects.filter(
            deal_room=room, status=NegotiationOffer.Status.PENDING,
        ).update(status=NegotiationOffer.Status.CANCELLED)

    listing.status = Listing.Status.LIVE
    listing.save(update_fields=["status", "updated_at"])
    db_transaction.on_commit(lambda: notify_waiting_buyers(listing=listing))
    return listing


# ============================================================
# APPEAL (rufaa) — mnunuzi au muuzaji anaomba admin aingilie kati
# ============================================================
@db_transaction.atomic
def open_payment_appeal(*, transaction, user, reason=""):
    """
    Mgogoro wa malipo ya nje ya mfumo. Inaruhusiwa baada ya mnunuzi
    kudai amelipa (angalau uthibitisho mmoja umepakiwa).
    Transaction → DISPUTED; admin anaamua kupitia resolve-dispute.
    """
    transaction = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related("listing", "buyer", "seller")
        .get(pk=transaction.pk)
    )

    if user.id not in (transaction.buyer_id, transaction.seller_id):
        raise ValidationError("Rufaa inaweza kufunguliwa na mnunuzi au muuzaji pekee.")
    if transaction.status != Transaction.Status.READY_FOR_FINAL_PAYMENT:
        raise ValidationError("Rufaa inaruhusiwa kwenye hatua ya malipo ya mwisho pekee.")
    if not (transaction.proof_attempts or 0):
        raise ValidationError(
            "Rufaa inaweza kufunguliwa baada ya uthibitisho wa malipo kupakiwa."
        )

    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("Tafadhali eleza tatizo lako.")

    transaction.status = Transaction.Status.DISPUTED
    transaction.dispute_reason = rules.DISPUTE_PAYMENT_APPEAL
    transaction.dispute_opened_by = user
    transaction.dispute_note = reason[:500]
    transaction.seller_response_due_at = None
    transaction.save(update_fields=[
        "status", "dispute_reason", "dispute_opened_by", "dispute_note",
        "seller_response_due_at", "updated_at",
    ])
    post_system_message(
        deal_room_id=transaction.deal_room_id, code="APPEAL_OPENED",
        actor=user,
        data={
            "reason": rules.DISPUTE_PAYMENT_APPEAL,
            "note": reason[:500],
            "by": "buyer" if user.id == transaction.buyer_id else "seller",
        },
    )
    db_transaction.on_commit(
        lambda: notify_payment_dispute_opened(
            transaction=transaction, opened_by=user,
        )
    )
    logger.info("Payment appeal opened tx=%s by=%s", transaction.pk, user.pk)
    return transaction