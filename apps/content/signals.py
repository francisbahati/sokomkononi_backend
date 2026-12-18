# ============================================================
# apps/content/signals.py
#
# Banner, FAQ, Testimonial na SiteContent zinaweza kubadilishwa kwingine
# (admin panel nyingine, Django admin, scripts). Signals hizi zinafuta
# cache ya "content" popote mabadiliko yanapotokea.
# ============================================================
from django.db import transaction
from django.db.models.signals import post_delete, post_save

from apps.core.cache import delete_prefix

from .models import FAQ, Banner, SiteContent, Testimonial


def _invalidate_content(sender, **kwargs):
    transaction.on_commit(lambda: delete_prefix("content"))


for _model in (Banner, FAQ, SiteContent, Testimonial):
    post_save.connect(
        _invalidate_content, sender=_model,
        dispatch_uid=f"content_cache_save_{_model.__name__}",
    )
    post_delete.connect(
        _invalidate_content, sender=_model,
        dispatch_uid=f"content_cache_delete_{_model.__name__}",
    )
