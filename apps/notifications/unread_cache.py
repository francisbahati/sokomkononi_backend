# ============================================================
# apps/notifications/unread_cache.py
#
# Cache ya idadi ya arifa ambazo hazijasomwa — KILA MTUMIAJI PEKE YAKE.
# Key ina user id, kwa hiyo mtumiaji mmoja hawezi kuona hesabu ya mwingine.
#
#   - unread_key(user_id, audience, side)  key ya cache
#   - invalidate_unread(user_id)           futa variants zote za mtumiaji huyo
#   - InvalidateUnreadOnWrite              mixin ya ViewSet: POST/DELETE yenye
#                                          mafanikio inafuta cache ya mwenye request
# ============================================================
import functools

from django.core.cache import cache
from django.db import transaction
from rest_framework.permissions import SAFE_METHODS

# Sekunde. Punguza (mfano 20) kama unataka bell ijisasishe haraka zaidi
# kwa arifa zinazoundwa kwa bulk (bulk_create/update hazitumi signals).
UNREAD_TTL = 60

_AUDIENCES = (None, "user", "admin")
_SIDES = (None, "buyer", "seller")


def unread_key(user_id, audience=None, side=None):
    return f"notif:unread:{user_id}:{audience or 'all'}:{side or 'all'}"


def invalidate_unread(user_id):
    """Futa mchanganyiko wote wa audience x side wa mtumiaji huyu."""
    cache.delete_many([
        unread_key(user_id, a, s) for a in _AUDIENCES for s in _SIDES
    ])


class InvalidateUnreadOnWrite:
    """Weka KWANZA kwenye bases za NotificationViewSet."""

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        # Angalia status KWANZA: request.user inaguswa tu pale auth ilipofaulu.
        if (
            request.method not in SAFE_METHODS
            and response.status_code < 400
            and request.user.is_authenticated
        ):
            transaction.on_commit(
                functools.partial(invalidate_unread, request.user.id)
            )
        return response
