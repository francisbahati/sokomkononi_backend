# apps/finance/services/overview_stats.py
"""
Takwimu za Overview ya admin, zote kwa request moja (hakuna cache ya
frontend, kwa hiyo hakuna "flash" ya namba za zamani).
"""
from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone

from .user_stats import calculate_user_stats

DRAFT_STATUSES = ["DRAFT", "PENDING_PAYMENT"]
PENDING_REVIEW_STATUSES = ["PENDING_APPROVAL", "PAID_PENDING_APPROVAL"]

ACTIVE_DEAL_STATUSES = [
    "OPEN", "NEGOTIATING", "ACCEPTED", "RESERVED",
    "AWAITING_FINAL_PAYMENT", "PAYMENT_PROOF_SUBMITTED",
]

# Malipo ya PENDING yaliyozidi muda huu yanahesabiwa kuwa yametelekezwa
# (mtumiaji alianzisha malipo na hakumaliza), kwa hiyo hayaonyeshwi kwenye kadi.
PENDING_PAYMENT_WINDOW = timedelta(hours=24)


def calculate_overview_stats():
    from apps.deals.models import DealRoom
    from apps.listings.models import Listing, ListingFee
    from apps.transactions.models import Reservation

    from ..models import SuccessFeePayment

    listings = Listing.objects.filter(is_deleted=False).aggregate(
        total=Count("id"),
        drafts=Count("id", filter=Q(status__in=DRAFT_STATUSES)),
        pending=Count("id", filter=Q(status__in=PENDING_REVIEW_STATUSES)),
    )

    deals = DealRoom.objects.aggregate(
        active=Count("id", filter=Q(status__in=ACTIVE_DEAL_STATUSES)),
        completed=Count("id", filter=Q(status="COMPLETED")),
    )

    # Malipo halisi yanayosubiri: kiasi > 0 na yameanzishwa ndani ya saa 24.
    # Reservation inatumia `deposit_amount`, majedwali mengine yanatumia `amount`.
    cutoff = timezone.now() - PENDING_PAYMENT_WINDOW
    base = {"payment_status": "PENDING", "created_at__gte": cutoff}

    pending_payments = (
        ListingFee.objects.filter(**base, amount__gt=0).count()
        + Reservation.objects.filter(**base, deposit_amount__gt=0).count()
        + SuccessFeePayment.objects.filter(**base, amount__gt=0).count()
    )

    return {
        "users": calculate_user_stats(),
        "listings": listings,
        "deals": deals,
        "pendingPayments": pending_payments,
    }