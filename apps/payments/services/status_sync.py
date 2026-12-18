import importlib, logging
from datetime import timedelta
from decimal import Decimal
from django.db import connection
from django.utils import timezone
from apps.payments.fimipay import get_order_status, is_paid
from apps.payments.order_ids import parse_order_id

logger = logging.getLogger(__name__)

# "prefix" lazima ilingane na prefix ya order_id ya huduma hiyo
# (angalia _SUCCESS_HANDLERS kwenye apps/payments/views.py).
SYNC_SOURCES = [
    {"model":"listings.ListingFee","prefix":"LSF","pending_field":"payment_status","pending_value":"PENDING",
     "reference_field":"payment_reference","user_field":"seller",
     "ref_attr":"listing_id","time_field":"updated_at",
     "handler":("apps.listings.services.listing_payment","mark_listing_fee_as_paid_from_webhook")},
    {"model":"boosting.ListingBoost","prefix":"BST","pending_field":"payment_status","pending_value":"PENDING",
     "reference_field":"payment_reference","user_field":"seller",
     "handler":("apps.boosting.services.boost","mark_boost_as_paid_from_webhook")},
    {"model":"leading_fees.ListingLeading","prefix":"LDS","pending_field":"payment_status","pending_value":"PENDING",
     "reference_field":"payment_reference","user_field":"seller",
     "handler":("apps.leading_fees.services.leading","mark_leading_paid_from_webhook")},
    {"model":"bundles.BundlePurchase","prefix":"BND","pending_field":"status","pending_value":"PENDING",
     "reference_field":"payment_reference","user_field":"user",
     "handler":("apps.bundles.services","mark_purchase_paid_from_webhook")},
    {"model":"banners.BannerAd","prefix":"ADV","pending_field":"payment_status","pending_value":"PENDING",
     "reference_field":"payment_reference","user_field":"seller",
     "handler":("apps.banners.services","mark_banner_paid_from_webhook")},
    {"model":"finance.SuccessFeePayment","prefix":"SFE","pending_field":"payment_status","pending_value":"PENDING",
     "reference_field":"payment_reference","user_field":"user",
     "handler":("apps.finance.services_success_fee","mark_success_fee_paid_from_webhook")},
    {"model":"transactions.Reservation","prefix":"RSV","pending_field":"payment_status","pending_value":"PENDING",
     "reference_field":"payment_reference","user_field":"transaction__buyer",
     "handler":("apps.transactions.services.reservation","mark_reservation_paid_from_webhook")},
    # Ada ya kuongeza muda wa reservation (order prefix "RSX")
    {"model":"transactions.ReservationExtension","prefix":"RSX","pending_field":"status","pending_value":"PENDING_PAYMENT",
     "reference_field":"payment_reference","user_field":"reservation__transaction__buyer",
     "handler":("apps.transactions.services.reservation","mark_extension_paid_from_webhook")},
]

def _ensure_db():
    try: connection.ensure_connection()
    except Exception as e:
        logger.warning("db reconnect: %s", e); connection.close(); connection.ensure_connection()

def _get_model(path):
    from django.apps import apps
    a, m = path.split("."); return apps.get_model(a, m)

def _fimipay_status(ref):
    """Rudisha dict ya order status kutoka FimiPay ikiwa imelipwa, vinginevyo None."""
    if not ref: return None
    try: d = get_order_status(ref)
    except Exception as e: logger.warning("get_order_status %s: %s", ref, e); return None
    if not isinstance(d, dict): return None
    return d if is_paid(d.get("payment_status")) else None

def _ref_belongs_to(src, ref, ref_id):
    """
    USALAMA: payment_reference ya rekodi lazima iwe order ya rekodi HII HII
    (prefix sahihi + pk/ref_id inayolingana). Vinginevyo mtu angeweza kuweka
    ref ya order ya bei ndogo (iliyolipwa) kwenye rekodi ya bei kubwa.
    """
    try:
        prefix, ref_pk = parse_order_id(ref)
    except (ValueError, TypeError):
        return False
    return prefix == src["prefix"] and ref_pk is not None and ref_pk == ref_id

def _amount_ok(src, ref_id, data, ref):
    """
    Linganisha kiasi kilichoripotiwa na FimiPay na kiasi kilichopo DB.
    Kama FimiPay haijarudisha amount, hatuwezi kukagua: tunaruhusu
    (ukaguzi wa ref hapo juu ndio kinga kuu).
    """
    reported = data.get("amount")
    if reported is None:
        return True
    try:
        from apps.payments.views import _lookup_expected_amount
        expected = _lookup_expected_amount(src["prefix"], ref_id)
        if expected is None:
            return False
        reported = Decimal(str(reported)).quantize(Decimal("0.01"))
        expected = Decimal(str(expected)).quantize(Decimal("0.01"))
        charged = Decimal(int(expected)).quantize(Decimal("0.01"))
    except Exception:
        logger.exception("sync amount check failed for %s", ref)
        return False
    return reported in (expected, charged)

def _sync_source(src, user=None, since_hours=48, dry_run=False, no_time_filter=False):
    M = _get_model(src["model"])
    f = {src["pending_field"]: src["pending_value"]}
    if not no_time_filter:
        f[src.get("time_field", "created_at") + "__gte"] = timezone.now() - timedelta(hours=since_hours)
    if user: f[src["user_field"]] = user
    _ensure_db()
    try:
        objs = list(M.objects.filter(**f).exclude(**{f"{src['reference_field']}__isnull": True}).exclude(**{src["reference_field"]: ""}))
    except Exception:
        _ensure_db()
        objs = list(M.objects.filter(**f).exclude(**{f"{src['reference_field']}__isnull": True}).exclude(**{src["reference_field"]: ""}))
    checked = updated = errors = 0
    mod, fn = src["handler"]
    for o in objs:
        checked += 1
        ref = getattr(o, src["reference_field"], None)
        if not ref: continue
        try:
            ref_id = getattr(o, src.get("ref_attr", "pk"))
            if not _ref_belongs_to(src, ref, ref_id):
                logger.warning(
                    "sync %s#%s: ref %r si ya rekodi hii (expected %s-%s) - imeruka",
                    src["model"], o.pk, ref, src["prefix"], ref_id,
                )
                continue
            data = _fimipay_status(ref)
            if data is not None:
                if not _amount_ok(src, ref_id, data, ref):
                    logger.error(
                        "sync %s#%s: amount mismatch for ref %r (reported=%r) - imeruka",
                        src["model"], o.pk, ref, data.get("amount"),
                    )
                    continue
                if dry_run:
                    updated += 1
                else:
                    result = getattr(importlib.import_module(mod), fn)(
                        ref_id=ref_id, payment_reference=ref,
                    )
                    # Handler inarudisha None kama rekodi haikupatikana:
                    # usihesabu hiyo kama "updated".
                    if result is not None:
                        updated += 1
                    else:
                        logger.warning(
                            "sync %s#%s: handler returned None (ref_id=%s)",
                            src["model"], o.pk, ref_id,
                        )
        except Exception:
            errors += 1; logger.exception("sync %s#%s failed", src["model"], o.pk)
    return {"checked": checked, "updated": updated, "errors": errors}

def sync_all_pending(since_hours=48, dry_run=False, no_time_filter=False):
    out = {}; c = u = 0
    for s in SYNC_SOURCES:
        try:
            r = _sync_source(s, None, since_hours, dry_run, no_time_filter)
            out[s["model"]] = r; c += r["checked"]; u += r["updated"]
        except Exception as e:
            logger.exception("source %s failed", s["model"]); out[s["model"]] = {"error": str(e)}
    return {"total_checked": c, "total_updated": u, "by_source": out}

def sync_user_pending(user, since_hours=48, dry_run=False, no_time_filter=False):
    out = {}; c = u = 0
    for s in SYNC_SOURCES:
        try:
            r = _sync_source(s, user, since_hours, dry_run, no_time_filter)
            out[s["model"]] = r; c += r["checked"]; u += r["updated"]
        except Exception as e:
            logger.exception("user=%s source=%s failed", user.id, s["model"]); out[s["model"]] = {"error": str(e)}
    return {"total_checked": c, "total_updated": u, "by_source": out}
