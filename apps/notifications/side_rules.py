# apps/notifications/side_rules.py
"""
Single source of truth ya `side` (buyer/seller/both) kwa notifications.

Inalingana 1:1 na `resolveNotificationSide` ya web (notificationsStore.js),
ili web na mobile zipate matokeo yale yale kutoka backend moja.

Kanuni (kwa mpangilio):
  1. side ya rekodi ikiwa "buyer" au "seller" -> tumia hiyo
  2. aina za seller pekee / buyer pekee
  3. LISTING_*, SUCCESS_FEE_PAID, BOOST_*, LEADING_*, ADVERTISEMENT_* -> seller
  4. PRICE_DROP, SEARCH_ALERT, WAITING_LIST_AVAILABLE -> buyer
  5. deal/offer/reservation/inspection/transaction/payment/message/
     dispute/report/ticket/support/verification/account/feedback -> both
  6. related_object_type = listing -> seller; vinginevyo both
"""
from django.db.models import Q

from .models import Notification

SELLER_ONLY_TYPES = {
    "NEW_OFFER",
    "RESERVATION_CREATED",
    "PAYMENT_PROOF_UPLOADED",
    "BUYER_DECISION",
}
BUYER_ONLY_TYPES = {"WAITING_LIST_JOINED"}
SELLER_TYPES = {
    "SUCCESS_FEE_PAID",
    "BOOST_PURCHASED",
    "BOOST_ACTIVATED",
    "LEADING_PURCHASED",
    "ADVERTISEMENT_PURCHASED",
}
BUYER_TYPES = {"PRICE_DROP", "SEARCH_ALERT", "WAITING_LIST_AVAILABLE"}
BOTH_KEYWORDS = (
    "DEAL", "OFFER", "RESERVATION", "INSPECTION", "TRANSACTION",
    "PAYMENT", "MESSAGE", "DISPUTE", "REPORT", "TICKET", "SUPPORT",
    "VERIFICATION", "ACCOUNT_", "FEEDBACK_",
)


def side_for_type(ntype, related_object_type=""):
    t = str(ntype or "").strip().upper()
    if t in SELLER_ONLY_TYPES:
        return "seller"
    if t in BUYER_ONLY_TYPES:
        return "buyer"
    if t.startswith("LISTING_") or t in SELLER_TYPES:
        return "seller"
    if t in BUYER_TYPES:
        return "buyer"
    if any(k in t for k in BOTH_KEYWORDS):
        return "both"
    if str(related_object_type or "").lower() == "listing":
        return "seller"
    return "both"


def effective_side(side, ntype, related_object_type=""):
    """Side halisi ya kuonyesha: ya rekodi ikiwa wazi, vinginevyo kutoka aina."""
    if side in ("buyer", "seller"):
        return side
    return side_for_type(ntype, related_object_type)


def filter_by_side(qs, side):
    """
    Chuja queryset kwa side ya sasa ya dashboard ("buyer" | "seller").
    Inaonyesha arifa za side hiyo + za "both". Side nyingine -> bila kuchuja.

    Kikomo: fallback ya related_object_type=listing haitumiki hapa
    (aina zote zilizo kwenye NotificationType zinashughulikiwa kwa aina).
    """
    if side not in ("buyer", "seller"):
        return qs
    types = [
        value for value, _ in Notification.NotificationType.choices
        if side_for_type(value) in (side, "both")
    ]
    cond = Q(side=side) | Q(side=Notification.Side.BOTH, notification_type__in=types)
    if side == "seller":
        cond |= Q(side=Notification.Side.BOTH, notification_type__startswith="LISTING_")
    return qs.filter(cond)
