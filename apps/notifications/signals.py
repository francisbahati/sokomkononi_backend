"""
Auto-emit notifications on events.

Every domain that wants to notify the bell calls the two helpers:

    _notify(user, TYPE, title, message, **extra)
    _notify_admin(TYPE, title, message, **extra)

The helper swallows its own exceptions so a signal failure never
breaks the caller's transaction.

`_notify_admin` pia inatuma push (web + simu) kwa admin wote baada
ya DB commit, kupitia `push_directly()` (haiangalii prefs).
"""
import functools
import logging

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import Notification
from .unread_cache import invalidate_unread

logger = logging.getLogger(__name__)


def _invalidate_on_commit(user_id):
    """Futa cache ya idadi ya unread ya mtumiaji huyu baada ya DB commit."""
    if user_id:
        transaction.on_commit(functools.partial(invalidate_unread, user_id))


# ── helper functions (used by every receiver) ────────────────

def _safe_create(**kwargs):
    """Create one Notification, swallow any error."""
    try:
        return Notification.objects.create(**kwargs)
    except Exception:
        logger.exception("notifications._safe_create failed: %s", kwargs)
        return None


def _notify(recipient, ntype, title, message="", **extra):
    """Notify one user."""
    if recipient is None:
        return None
    priority = extra.pop("priority", Notification.Priority.NORMAL)
    return _safe_create(
        recipient=recipient,
        audience=Notification.Audience.USER,
        notification_type=ntype,
        title=title,
        message=message,
        priority=priority,
        **extra,
    )


def _notify_admin(ntype, title, message="", **extra):
    """Notify every active staff user (in-app + push web/simu)."""
    from django.contrib.auth import get_user_model
    User = get_user_model()
    priority = extra.pop("priority", Notification.Priority.NORMAL)
    try:
        admins = list(User.objects.filter(is_staff=True, is_active=True))
        rows = [
            Notification(
                recipient=admin,
                audience=Notification.Audience.ADMIN,
                notification_type=ntype,
                title=title,
                message=message,
                priority=priority,
                **extra,
            )
            for admin in admins
        ]
        if not rows:
            return None

        created = Notification.objects.bulk_create(rows)
        # bulk_create() haitumi post_save, kwa hiyo futa cache ya kila admin hapa.
        for admin in admins:
            _invalidate_on_commit(admin.id)
    except Exception:
        logger.exception("notifications._notify_admin failed")
        return None

    # Push (web + simu) — baada ya commit, na kamwe isivunje caller
    try:
        from django.db import transaction

        from .services.notification import push_directly

        action_url = extra.get("action_url", "")
        for admin, notif in zip(admins, created):
            transaction.on_commit(
                lambda a=admin, n=notif: push_directly(
                    recipient=a,
                    title=title,
                    message=message,
                    notification_type=ntype,
                    action_url=action_url,
                    extra={
                        "notification_id": n.pk,
                        "related_object_type": extra.get("related_object_type"),
                        "related_object_id": extra.get("related_object_id"),
                        "audience": "admin",
                    },
                )
            )
    except Exception:
        logger.exception("notifications._notify_admin push scheduling failed")

    return created


# ── Waiting list events ─────────────────────────────────────

@receiver(post_save, sender="waiting_list.WaitingListEntry")
def on_waitlist_change(sender, instance, created, **kwargs):
    if not created:
        return
    listing = getattr(instance, "listing", None)
    title = getattr(listing, "title", "—") if listing else "—"
    recipient = (
        getattr(instance, "buyer", None)
        or getattr(instance, "user", None)
    )
    if recipient is not None:
        _notify(
            recipient,
            "WAITING_LIST_JOINED",
            f"Umejiunga na waiting list: {title}",
            "Utapata taarifa nafasi ikifunguka.",
            related_object_type="listing",
            related_object_id=getattr(listing, "id", None),
            action_url="/dashboard/buyer/waiting",
            side="buyer",
        )


# ── Feedback events ────────────────────────────────────────

@receiver(post_save, sender="feedback.Feedback")
def on_feedback_created(sender, instance, created, **kwargs):
    if not created:
        return
    user = getattr(instance, "user", None)
    user_label = "—"
    try:
        user_label = (
            getattr(user, "name", "") or getattr(user, "email", "")
        )
    except Exception:
        pass
    _notify_admin(
        "VERIFICATION_REQUEST",
        f"Maoni mapya: {instance.subject}",
        f"Kutoka {user_label} ({instance.author_side})",
        related_object_type="feedback",
        related_object_id=instance.id,
        action_url="/dashboard/admin/support?view=feedback",
    )


# ── Ticket events ──────────────────────────────────────────

@receiver(post_save, sender="tickets.Ticket")
def on_ticket_created(sender, instance, created, **kwargs):
    if not created:
        return
    user = getattr(instance, "user", None)
    user_label = "—"
    try:
        user_label = (
            getattr(user, "name", "") or getattr(user, "email", "")
        )
    except Exception:
        pass
    _notify_admin(
        "VERIFICATION_REQUEST",
        f"Ticket mpya: {instance.subject}",
        f"Kutoka {user_label} — kategoria: {instance.category}",
        related_object_type="ticket",
        related_object_id=instance.id,
        action_url=f"/dashboard/admin/support?ticket={instance.id}",
    )


# ── Reservation events ─────────────────────────────────────
# NOTE: `on_reservation_created` imeondolewa kwa sababu
# `apps.transactions.services.notifications.notify_reservation_created`
# inashughulikia buyer + seller kwa undani zaidi. Kuwa na zote mbili
# kulisababisha duplicate notifications kwa seller.

# ── Verification events ────────────────────────────────────

@receiver(post_save, sender="verifications.VerificationRequest")
def on_verification_created(sender, instance, created, **kwargs):
    if not created:
        return
    user = getattr(instance, "user", None)
    user_label = "—"
    try:
        user_label = (
            getattr(user, "name", "") or getattr(user, "email", "")
        )
    except Exception:
        pass
    _notify_admin(
        "VERIFICATION_REQUEST",
        f"Ombi la uthibitisho: {instance.type}",
        f"Kutoka {user_label}",
        related_object_type="verification",
        related_object_id=instance.id,
        action_url="/dashboard/admin/verification",
    )


# ── Unread-count cache invalidation ─────────────────────────
# Arifa ikiundwa (create()/save()), ikisomwa au kufutwa popote kwenye mfumo,
# futa cache ya idadi ya unread ya mpokeaji ili bell iwe sahihi.
# bulk_create() na QuerySet.update() HAZITUMI signals: zinashughulikiwa kwa
# mkono (mf. _notify_admin juu) au zinasubiri UNREAD_TTL (unread_cache.py).

def _invalidate_recipient_unread(sender, instance, **kwargs):
    _invalidate_on_commit(getattr(instance, "recipient_id", None))


post_save.connect(
    _invalidate_recipient_unread, sender=Notification,
    dispatch_uid="notifications_unread_cache_save",
)
post_delete.connect(
    _invalidate_recipient_unread, sender=Notification,
    dispatch_uid="notifications_unread_cache_delete",
)
