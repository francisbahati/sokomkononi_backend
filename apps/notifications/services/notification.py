# apps/notifications/services/notification.py
"""
Notification service — create notifications for users and admins.

Marekebisho:
  - create_notification_for_admins: imeongezwa `action_url` param
  - create_notification: imeongezwa `action_url` param (tayari ipo)
  - create_notification inaita `send_notification_via_channels`
    (email/SMS/push) kupitia `transaction.on_commit()` ili kuzuia
    kushindwa kwa channel kuathiri DB write.
  - ✅ MPYA: channel "push" sasa inatuma kwa web (pywebpush) NA kwa
    simu za Android/iOS (FCM) kupitia `_push_all()`.
  - ✅ MPYA: aina za arifa zilizokuwa hazipo kwenye map sasa zipo
    (zilikuwa hazitumi push/email kabisa).
  - ✅ MPYA: `_PUSH_ONLY_TYPES` — aina zinazotumwa kwa push tu
    (si email/SMS), mfano ujumbe mpya, price drop, search alert.
  - ✅ MPYA: `push_directly()` — push kwa admin bila kuangalia prefs;
    `create_notification_for_admins` inaitumia.
"""
import logging

from rest_framework.exceptions import PermissionDenied
from django.utils import timezone

from ..models import Notification

logger = logging.getLogger(__name__)


# ============================================================
# NOTIFICATION TYPE → (channel, category) MAPPING
# ============================================================
#
# Kila notification_type inahusiana na channel + category.
# `_should_send_via_channel()` inatumia hii kupata prefs field
# inayofaa (mfano `email_deals`, `push_deals`).
#
# MUHIMU: type isiyo kwenye map hii HAITUMI email/SMS/push kabisa.
# Type ikiwa kwenye map, channels zote (email, sms, push) zinaruhusiwa
# kulingana na prefs za mtumiaji, isipokuwa ikiwa kwenye
# `_PUSH_ONLY_TYPES` hapo chini.
#
# NOTE (Chaguo B): Mapping hii HAITUMIKI kuzuia in-app notifications.
# Inatumika TU kwenye send_notification_via_channels() — kwa
# email/SMS/push services.
#
_NOTIFICATION_TYPE_MAP = {
    # ── Listings — deals ──────────────────────────────────
    # Kategoria "properties" ndiyo toggle ya "Mali / Listings" kwenye
    # Profile -> Taarifa (email_properties / push_properties).
    "LISTING_CREATED":    ("email", "properties"),
    "LISTING_APPROVED":   ("email", "properties"),
    "LISTING_REJECTED":   ("email", "properties"),
    "LISTING_DELETED":    ("email", "properties"),
    "LISTING_RESTORED":   ("email", "properties"),

    # ── Listing moderation flow — deals ───────────────────
    "LISTING_NEEDS_EDIT":        ("push", "deals"),
    "LISTING_PAYMENT_REQUESTED": ("push", "deals"),
    "LISTING_FINAL_APPROVED":    ("push", "deals"),

    # ── Deals / Offers — deals ────────────────────────────
    "NEW_OFFER":           ("push",  "deals"),
    "OFFER_COUNTERED":     ("push",  "deals"),
    "OFFER_ACCEPTED":      ("push",  "deals"),

    # ── Transactions — deals ──────────────────────────────
    "TRANSACTION_CREATED":   ("email", "deals"),
    "TRANSACTION_COMPLETED": ("email", "deals"),
    "TRANSACTION_CANCELLED": ("email", "deals"),
    "DISPUTE_RESOLVED":      ("push",  "deals"),

    # ── Reservations — deals ──────────────────────────────
    "RESERVATION_CREATED":  ("email", "deals"),
    "RESERVATION_PAID":     ("email", "deals"),
    "RESERVATION_EXPIRING": ("push",  "deals"),
    "RESERVATION_EXPIRED":  ("email", "deals"),

    # ── Inspection / Buyer decision — deals ───────────────
    "INSPECTION_STARTED":   ("email", "deals"),
    "INSPECTION_COMPLETED": ("email", "deals"),
    "BUYER_DECISION":       ("email", "deals"),

    # ── Payment proof — deals ─────────────────────────────
    "PAYMENT_PROOF_UPLOADED": ("push",  "deals"),
    "PAYMENT_CONFIRMED":      ("email", "deals"),

    # ── Waiting list — deals ──────────────────────────────
    "WAITING_LIST_JOINED":    ("email", "deals"),
    "WAITING_LIST_AVAILABLE": ("push",  "deals"),

    # ── Messages / alerts — push only (angalia _PUSH_ONLY_TYPES)
    "MESSAGE_RECEIVED": ("push", "deals"),
    "PRICE_DROP":       ("push", "properties"),
    "SEARCH_ALERT":     ("push", "properties"),

    # ── Boost — promotions ────────────────────────────────
    "BOOST_ACTIVATED": ("email", "promotions"),

    # ── System notifications — always send ────────────────
    "ACCOUNT_DELETED":  (None, None),
    "ACCOUNT_RESTORED": (None, None),
    "GENERAL":          (None, None),
}

# Aina zinazotumwa kwa PUSH tu. Hazitumi email wala SMS, kwa sababu
# email kwa kila ujumbe / price drop / search alert ni nyingi mno.
_PUSH_ONLY_TYPES = {
    "MESSAGE_RECEIVED",
    "PRICE_DROP",
    "SEARCH_ALERT",
}


def _should_send_via_channel(recipient, notification_type, channel):
    """
    Angalia kama mtumiaji amezima channel fulani (email/sms/push)
    kwa notification_type fulani.

    Chaguo B: Function hii HAITUMIKI kwenye create_notification().
    Inatumika TU kwenye send_notification_via_channels().
    """
    try:
        prefs = recipient.notification_preferences
    except Exception:
        return True

    nt = str(notification_type or "").strip().upper()
    if not nt:
        return True

    if nt not in _NOTIFICATION_TYPE_MAP:
        return False

    mapped_channel, category = _NOTIFICATION_TYPE_MAP[nt]

    # System notification — tuma kila wakati
    if mapped_channel is None or category is None:
        return True

    # Angalia prefs field kwa channel iliyotolewa
    field = f"{channel}_{category}"

    if not hasattr(prefs, field):
        return True

    return bool(getattr(prefs, field))


def create_notification(
    *,
    recipient,
    notification_type,
    title,
    message,
    priority=Notification.Priority.NORMAL,
    audience=Notification.Audience.USER,
    related_object_type="",
    related_object_id=None,
    action_url="",
    side=Notification.Side.BOTH,
):
    """
    Create a notification (in-app, DB record) + send via channels.

    Chaguo B: Hii inaunda DB record KILA WAKATI bila kuzingatia
    prefs za mtumiaji. Mtumiaji anaona kwenye bell icon.

    Baada ya DB record kuundwa, inaita `send_notification_via_channels()`
    kupitia `transaction.on_commit()` ili kuzuia kushindwa kwa channel
    (email/SMS/push) kuathiri DB write.

    Callers that run inside an atomic block should invoke this via
    transaction.on_commit() to avoid coupling the notification write
    to the business transaction.
    """
    notification = Notification.objects.create(
        recipient=recipient,
        notification_type=notification_type,
        title=title,
        message=message,
        priority=priority,
        audience=audience,
        related_object_type=related_object_type,
        related_object_id=related_object_id,
        action_url=action_url,
        side=side,
    )

    # Tuma kupitia channels (email, SMS, push) kama prefs zinaruhusu.
    # Tumia on_commit ili kuzuia kushindwa kwa channel kuathiri DB write.
    try:
        from django.db import transaction as _tx
        from ..side_rules import effective_side

        _eff_side = effective_side(side, notification_type, related_object_type)
        _tx.on_commit(
            lambda: send_notification_via_channels(
                recipient=recipient,
                notification_type=notification_type,
                title=title,
                message=message,
                action_url=action_url,
                notification_id=notification.pk,
                related_object_type=related_object_type,
                related_object_id=related_object_id,
                side=_eff_side,
                audience=audience,
            )
        )
    except Exception:
        logger.exception("[notify] send_notification_via_channels failed")

    return notification


# ============================================================
# SEND VIA CHANNELS (email/SMS/push)
# ============================================================
def send_notification_via_channels(
    *,
    recipient,
    notification_type,
    title,
    message,
    channels=("email", "sms", "push"),
    **kwargs,
):
    """
    Tuma notification kupitia channels mbalimbali, ukizingatia
    prefs za mtumiaji.
    """
    results = {}

    # Aina za push-only hazitumi email/SMS
    nt = str(notification_type or "").strip().upper()
    if nt in _PUSH_ONLY_TYPES:
        channels = tuple(c for c in channels if c == "push")

    for channel in channels:
        if not _should_send_via_channel(recipient, notification_type, channel):
            results[channel] = False
            continue

        sent = _send_via_channel(
            channel=channel,
            recipient=recipient,
            title=title,
            message=message,
            notification_type=notification_type,
            **kwargs,
        )
        results[channel] = sent

    return results


def _push_all(*, recipient, title, message, notification_type="", action_url="", extra=None):
    """
    Tuma push kwa vifaa vyote vya mtumiaji:
      - web (Service Worker, pywebpush)
      - simu Android/iOS (FCM)

    Kila moja ina try/except yake: kushindwa kwa moja hakuzuii nyingine.
    Inarudisha True kama angalau kifaa kimoja kimepokea.
    """
    url = action_url or "/dashboard/notifications"
    sent_total = 0

    # Web push
    try:
        from apps.push.send import send_push_to_user
        result = send_push_to_user(
            user=recipient,
            title=title,
            body=message,
            url=url,
            tag=f"smk-{str(notification_type or 'notif').lower()}-{recipient.id}",
        )
        sent_total += result.get("sent", 0)
    except Exception:
        logger.exception("[notif:push] web push failed")

    # Mobile push (FCM)
    try:
        from apps.push.fcm import send_fcm_to_user
        sent_total += send_fcm_to_user(
            user=recipient,
            title=title,
            body=message,
            url=url,
            notification_type=notification_type,
            extra=extra,
        )
    except Exception:
        logger.exception("[notif:push] fcm failed")

    return sent_total > 0


def push_directly(*, recipient, title, message="", notification_type="", action_url="", extra=None):
    """
    Push (web + simu) bila kuangalia prefs wala `_NOTIFICATION_TYPE_MAP`.

    Kwa admin alerts (ticket mpya, verification request n.k.) ambazo
    zinaundwa bila kupitia create_notification().
    """
    return _push_all(
        recipient=recipient,
        title=title,
        message=message,
        notification_type=notification_type,
        action_url=action_url,
        extra=extra,
    )


def _send_via_channel(*, channel, recipient, title, message, notification_type=None, **kwargs):
    """
    Tuma notification via channel fulani.

    - email: inatumia `apps.accounts.email_service._send`
    - sms: stub (ina-log tu)
    - push: web (`apps.push.send`) + simu (`apps.push.fcm`) kupitia `_push_all`
    """
    if channel == "email":
        if not recipient.email:
            return False
        try:
            from apps.accounts.email_service import _send as _email_send
            result = _email_send(
                to_email=recipient.email,
                subject=title,
                template_base="notification",
                context={
                    "title": title,
                    "message": message,
                    "name": recipient.name or "mteja",
                    "action_url": kwargs.get("action_url", ""),
                },
            )
            return result.ok
        except Exception:
            logger.exception("[notif:email] send failed")
            return False

    if channel == "sms":
        if not recipient.phone:
            return False
        logger.info(
            "[notif:sms] Would send to %s: %s",
            recipient.phone, title,
        )
        return True

    if channel == "push":
        return _push_all(
            recipient=recipient,
            title=title,
            message=message,
            notification_type=notification_type,
            action_url=kwargs.get("action_url", ""),
            extra={
                k: kwargs.get(k)
                for k in (
                    "notification_id", "related_object_type",
                    "related_object_id", "side", "audience",
                )
            },
        )

    return False


def mark_notification_as_read(*, notification, user):
    if notification.recipient_id != user.id and not user.is_staff:
        raise PermissionDenied(
            "Huruhusiwi kubadilisha arifa ya mtumiaji mwingine."
        )

    if not notification.is_read:
        notification.is_read = True
        notification.read_at = timezone.now()
        notification.save(
            update_fields=["is_read", "read_at", "updated_at"],
        )

    return notification


def mark_all_notifications_as_read(*, user, audience=None):
    """
    Soma zote za mtumiaji. `audience` ("user" | "admin") ikitolewa,
    inasoma za audience hiyo tu (bell ya admin isiguse za user, na kinyume).
    """
    now = timezone.now()
    qs = Notification.objects.filter(recipient=user, is_read=False)
    if audience:
        qs = qs.filter(audience=audience)
    return qs.update(is_read=True, read_at=now, updated_at=now)


def get_unread_notification_count(*, user, audience=None, side=None):
    """
    Idadi ya unread. `audience` na `side` ni hiari; side ikitolewa
    ("buyer" | "seller") inahesabu za side hiyo + "both".
    """
    from ..side_rules import filter_by_side

    qs = Notification.objects.filter(recipient=user, is_read=False)
    if audience:
        qs = qs.filter(audience=audience)
    qs = filter_by_side(qs, side)
    return qs.count()


# ============================================================
# ADMIN NOTIFICATIONS — broadcast kwa admins wote
# ============================================================

def create_notification_for_admins(
    *,
    notification_type,
    title,
    message,
    priority=Notification.Priority.NORMAL,
    related_object_type="",
    related_object_id=None,
    action_url="",
    exclude_user_id=None,
):
    """
    Tuma notification kwa admins wote (is_staff=True).

    - `action_url` param ili admin aweze kubofya na kuenda kwenye
      screen husika (mfano user drawer ili kuona sold listings).
    - ✅ MPYA: admin pia anapata push (web + simu) kupitia
      `push_directly()`, baada ya DB commit.

    Admin notifications HAZIATHIRIWI na prefs za mtumiaji —
    admin anaona kila kitu.
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()

    admins = User.objects.filter(
        is_staff=True,
        is_active=True,
    )

    if exclude_user_id is not None:
        admins = admins.exclude(pk=exclude_user_id)

    admin_list = list(admins.distinct())

    notifications = [
        Notification(
            recipient=admin,
            notification_type=notification_type,
            title=title,
            message=message,
            priority=priority,
            audience=Notification.Audience.ADMIN,
            related_object_type=related_object_type,
            related_object_id=related_object_id,
            action_url=action_url,
        )
        for admin in admin_list
    ]

    if not notifications:
        return []

    created = Notification.objects.bulk_create(notifications)

    try:
        from django.db import transaction as _tx
        for admin, notif in zip(admin_list, created):
            _tx.on_commit(
                lambda a=admin, n=notif: push_directly(
                    recipient=a,
                    title=title,
                    message=message,
                    notification_type=notification_type,
                    action_url=action_url,
                    extra={
                        "notification_id": n.pk,
                        "related_object_type": related_object_type,
                        "related_object_id": related_object_id,
                        "audience": "admin",
                    },
                )
            )
    except Exception:
        logger.exception("[notify] admin push scheduling failed")

    return created
