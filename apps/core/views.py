from django.apps import apps
from django.db import connection, transaction
from django.db.models import ProtectedError
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .admin_2fa import IsAdminWith2FA
from .constants import AUDIT_PROTECTED_MODEL_NAMES  # kept for compat
from .models import SoftDeleteModel


# ✅ Wrapper imebadilishwa kupokea params=None
def _audit(request, action, model, pk, details="", params=None):
    try:
        from apps.audit.services.audit import log_action
        log_action(
            request=request,
            action=action,
            target=model.__name__,
            target_id=pk,
            details=details,
            params=params,
        )
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "trash audit log failed for %s#%s", model.__name__, pk,
        )


# Models ambazo hazionyeshwi wala kuguswa kupitia kikapu (API ya trash).
_TRASH_HIDDEN_MODELS = {"leads.lead"}


def _is_hidden(model):
    # Imefichwa kwa jina, au model yenyewe haitumii kikapu.
    return (
        model._meta.label_lower in _TRASH_HIDDEN_MODELS
        or not getattr(model, "soft_delete_enabled", True)
    )


def _resolve_model(type_str):
    """Model ya aina iliyoombwa; None kama haipo au imefichwa."""
    model = _lookup_model(type_str)
    if model is None or _is_hidden(model):
        return None
    return model


def _lookup_model(type_str):
    if not type_str:
        return None
    if "." in type_str:
        app_label, _, model_name = type_str.partition(".")
        for candidate in (model_name, model_name.lower()):
            try:
                return apps.get_model(app_label, candidate)
            except LookupError:
                continue
    needle = type_str.lower()
    for model in apps.get_models():
        lname = model._meta.model_name
        if needle in (lname, lname + "s", model.__name__.lower()):
            return model
    if needle.endswith("s"):
        singular = needle[:-1]
        for model in apps.get_models():
            if model._meta.model_name == singular:
                return model
    return None


def _is_protected(model):
    return False


def _wants_force(request):
    user = request.user
    if not user or not user.is_authenticated:
        return False
    if not (user.is_staff or user.is_superuser):
        return False
    return True


def _hard_delete_obj(obj):
    if hasattr(obj, "hard_delete") and callable(getattr(obj, "hard_delete")):
        obj.hard_delete()
    else:
        obj.delete()


# ============================================================
# ✅ CLEANUP — majedwali yanayorejelea `listings` bila CASCADE
# ============================================================
_LISTING_RELATED_TABLES = [
    "saved_search_matches",
    "feedback",
    "leads",
    "waiting_list_entries",
    "saved_listings",
    "banner_ads",
    "listing_boosts",
    "listing_leadings",
    "listing_fees",
    "listing_images",
    "property_details",
    "land_details",
    "vehicle_details",
    "business_details",
    "equipment_details",
]


def _cleanup_exec(cur, label, sql, params, removed, log):
    """
    Endesha DELETE moja ndani ya SAVEPOINT. Postgres inakataa kila amri
    baada ya kosa la kwanza ndani ya muamala ("current transaction is
    aborted...") — savepoint inarudisha kosa moja tu, si muamala mzima.
    """
    try:
        with transaction.atomic():
            cur.execute(sql, params)
            count = cur.rowcount
        if count > 0:
            removed.append(f"{label}({count})")
    except Exception as e:
        log.warning("[trash] cleanup %s skipped: %s", label, e)


def _cleanup_listing_relations(listing_id):
    import logging
    log = logging.getLogger(__name__)
    removed = []
    lid = [listing_id]

    with connection.cursor() as cur:
        _cleanup_exec(cur, "messages", """
            DELETE FROM messages
            WHERE conversation_id IN (
                SELECT id FROM conversations WHERE listing_id = %s
            )
        """, lid, removed, log)

        for child in ("reservations", "inspection_periods"):
            _cleanup_exec(cur, child, f"""
                DELETE FROM {child}
                WHERE transaction_id IN (
                    SELECT id FROM transactions WHERE listing_id = %s
                )
            """, lid, removed, log)

        for child in ("deal_messages", "negotiation_offers", "tickets"):
            _cleanup_exec(cur, child, f"""
                DELETE FROM {child}
                WHERE deal_room_id IN (
                    SELECT id FROM deal_rooms WHERE listing_id = %s
                )
            """, lid, removed, log)

        for table in _LISTING_RELATED_TABLES:
            _cleanup_exec(
                cur, table,
                f'DELETE FROM "{table}" WHERE listing_id = %s',
                lid, removed, log,
            )

        _cleanup_exec(cur, "transactions",
                      "DELETE FROM transactions WHERE listing_id = %s",
                      lid, removed, log)
        _cleanup_exec(cur, "deal_rooms",
                      "DELETE FROM deal_rooms WHERE listing_id = %s",
                      lid, removed, log)
        _cleanup_exec(cur, "conversations",
                      "DELETE FROM conversations WHERE listing_id = %s",
                      lid, removed, log)

    return removed


def _create_refunds_for_listing_inner(listing, admin_user):
    import logging
    log = logging.getLogger(__name__)
    created = []

    try:
        from apps.payments.models import Refund
        from apps.boosting.models import ListingBoost
        from apps.leading_fees.models import ListingLeading
        from apps.banners.models import BannerAd
        from django.utils import timezone

        now = timezone.now()

        boosts = ListingBoost.objects.filter(
            listing=listing,
            payment_status="PAID",
            status="ACTIVE",
        )
        for boost in boosts:
            if boost.expires_at and boost.expires_at <= now:
                continue
            seller = boost.seller
            refund = Refund.objects.create(
                user=seller,
                promotion_type=Refund.PromotionType.BOOST,
                promotion_id=boost.pk,
                amount_paid=boost.amount,
                user_phone=getattr(seller, "phone", "") or "",
                user_email=getattr(seller, "email", "") or "",
                user_payment_method=getattr(boost, "payment_method", "") or "",
                method=Refund.Method.MANUAL,
                reason=(
                    f"Tangazo \"{listing.title}\" limefutwa na admin "
                    f"kabla ya boost kuisha."
                ),
                processed_by=admin_user,
            )
            created.append(f"boost#{boost.pk}(TZS {boost.amount})")
            log.info(
                "[trash] created refund %s for boost#%s",
                refund.pk, boost.pk,
            )

        leadings = ListingLeading.objects.filter(
            listing=listing,
            payment_status=ListingLeading.PaymentStatus.PAID,
            status=ListingLeading.Status.ACTIVE,
        )
        for leading in leadings:
            if leading.expires_at and leading.expires_at <= now:
                continue
            seller = leading.seller
            refund = Refund.objects.create(
                user=seller,
                promotion_type=Refund.PromotionType.LEADING,
                promotion_id=leading.pk,
                amount_paid=leading.price,
                user_phone=getattr(seller, "phone", "") or "",
                user_email=getattr(seller, "email", "") or "",
                user_payment_method="",
                method=Refund.Method.MANUAL,
                reason=(
                    f"Tangazo \"{listing.title}\" limefutwa na admin "
                    f"kabla ya leading kuisha."
                ),
                processed_by=admin_user,
            )
            created.append(f"leading#{leading.pk}(TZS {leading.price})")
            log.info(
                "[trash] created refund %s for leading#%s",
                refund.pk, leading.pk,
            )

        banners = BannerAd.objects.filter(
            listing=listing,
            payment_status="PAID",
            active=True,
        )
        for banner in banners:
            if banner.expires_at and banner.expires_at <= now:
                continue
            seller = banner.seller
            refund = Refund.objects.create(
                user=seller,
                promotion_type=Refund.PromotionType.ADVERTISE,
                promotion_id=banner.pk,
                amount_paid=banner.amount or 0,
                user_phone=getattr(seller, "phone", "") or "",
                user_email=getattr(seller, "email", "") or "",
                user_payment_method="",
                method=Refund.Method.MANUAL,
                reason=(
                    f"Tangazo \"{listing.title}\" limefutwa na admin "
                    f"kabla ya tangazo (advertisement) kuisha."
                ),
                processed_by=admin_user,
            )
            created.append(f"advertise#{banner.pk}(TZS {banner.amount})")
            log.info(
                "[trash] created refund %s for banner#%s",
                refund.pk, banner.pk,
            )

    except Exception as e:
        log.exception("[trash] refund creation failed: %s", e)
        raise

    return created


def _create_refunds_for_listing(listing, admin_user):
    """
    Refund zinaundwa ndani ya SAVEPOINT: kosa la DB hapa lisiharibu muamala
    wa kufuta (Postgres ingekataa amri zote zinazofuata). Ikishindwa, refund
    za tangazo hili hazijaundwa (zote au hakuna) — kosa linalogiwa.
    """
    import logging
    try:
        with transaction.atomic():
            return _create_refunds_for_listing_inner(listing, admin_user)
    except Exception:
        logging.getLogger(__name__).exception(
            "[trash] refunds NOT created for listing %s", listing.pk,
        )
        return []


def _cascade_protected(obj, max_depth=5):
    import logging
    log = logging.getLogger(__name__)

    removed = []

    if obj._meta.model_name == "listing":
        removed.extend(_cleanup_listing_relations(obj.pk))

    for attempt in range(max_depth):
        try:
            _hard_delete_obj(obj)
            return True, removed, None
        except ProtectedError as e:
            progressed = False
            for rel in e.protected_objects:
                rel_model = rel._meta.model
                label = f"{rel_model._meta.app_label}.{rel_model.__name__}#{rel.pk}"
                try:
                    _hard_delete_obj(rel)
                    removed.append(label)
                    progressed = True
                except ProtectedError:
                    ok, sub_removed, sub_err = _cascade_protected(
                        rel, max_depth - 1
                    )
                    if ok:
                        removed.extend(sub_removed)
                        removed.append(label)
                        progressed = True
                    else:
                        log.warning(
                            "[trash] cascade failed for %s: %s", label, sub_err
                        )
                        return False, removed, (
                            f"Imeshindwa kufuta {label}: {sub_err}"
                        )
                except Exception as inner:
                    log.exception(
                        "[trash] cascade exception for %s: %s", label, inner
                    )
                    return False, removed, (
                        f"Imeshindwa kufuta {label}: {inner}"
                    )
            if not progressed:
                return False, removed, (
                    "Bado imezuiliwa na: "
                    + ", ".join(str(o) for o in e.protected_objects)[:500]
                )

    try:
        _hard_delete_obj(obj)
        return True, removed, None
    except ProtectedError as e:
        return False, removed, (
            "Bado imezuiliwa na: "
            + ", ".join(str(o) for o in e.protected_objects)[:500]
        )
    except Exception as e:
        log.exception("[trash] final hard_delete failed: %s", e)
        return False, removed, f"Hitilafu: {e}"


def _build_subtitle(model, obj):
    for field in (
        "title", "name", "subject", "email",
        "description", "location", "address",
    ):
        try:
            val = getattr(obj, field, None)
        except Exception:
            val = None
        if val:
            text = str(val).strip()
            if text:
                return text[:200]
    try:
        price = getattr(obj, "price", None)
        if price is not None:
            return f"TZS {price}"
    except Exception:
        pass
    return ""


def _build_deleted_by_name(obj):
    user = None
    try:
        user = getattr(obj, "deleted_by", None)
    except Exception:
        user = None
    if not user:
        return None
    name = getattr(user, "name", None)
    if name:
        return name
    email = getattr(user, "email", None)
    if email:
        return email
    try:
        from django.contrib.auth import get_user_model
        User = get_user_model()
        u = User.objects.filter(pk=user).first()
        if u:
            return getattr(u, "name", None) or getattr(u, "email", None)
    except Exception:
        pass
    return None


def _build_thumbnail(obj):
    for field in (
        "image", "avatar", "thumbnail", "photo",
        "logo", "banner", "cover", "image_url",
    ):
        try:
            f = getattr(obj, field, None)
        except Exception:
            f = None
        if not f:
            continue
        if isinstance(f, str):
            return f
        if hasattr(f, "url"):
            try:
                return f.url
            except Exception:
                pass
    return None


def _format_protected(e):
    try:
        return [str(o) for o in e.protected_objects][:10]
    except Exception:
        return []


class TrashOverviewView(APIView):
    permission_classes = [IsAdminWith2FA]

    def get(self, request):
        out = []
        for model in apps.get_models():
            if not issubclass(model, SoftDeleteModel) or model._meta.abstract:
                continue
            if _is_hidden(model):
                continue
            out.append({
                "type": f"{model._meta.app_label}.{model.__name__}",
                "app": model._meta.app_label,
                "model": model.__name__,
                "count": model.all_objects.filter(is_deleted=True).count(),
                "protected": False,
            })
        out.sort(key=lambda r: (-r["count"], r["model"]))
        return Response({"totals": out})


class TrashListView(APIView):
    permission_classes = [IsAdminWith2FA]

    def get(self, request, type):
        model = _resolve_model(type)
        if not model or not issubclass(model, SoftDeleteModel):
            return Response(
                {"detail": "Aina ya kikapu haipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )

        qs = model.all_objects.filter(is_deleted=True).order_by("-deleted_at")

        results = []
        for obj in qs[:500]:
            subtitle = _build_subtitle(model, obj)
            results.append({
                "id": obj.pk,
                "type": type,
                "name": subtitle or str(obj),
                "subtitle": subtitle,
                "deleted_at": getattr(obj, "deleted_at", None),
                "deleted_by": getattr(obj, "deleted_by_id", None),
                "deleted_by_name": _build_deleted_by_name(obj),
                "reason": getattr(obj, "deletion_reason", "") or "",
                "details": getattr(obj, "deletion_reason", "") or "",
                "thumbnail": _build_thumbnail(obj),
                "repr": str(obj),
                "protected": False,
            })

        return Response({
            "type": type,
            "count": qs.count(),
            "protected": False,
            "results": results,
        })


class TrashRestoreView(APIView):
    permission_classes = [IsAdminWith2FA]

    def post(self, request, type, pk):
        model = _resolve_model(type)
        if not model or not issubclass(model, SoftDeleteModel):
            return Response(
                {"detail": "Aina ya kikapu haipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )
        obj = model.all_objects.filter(pk=pk, is_deleted=True).first()
        if not obj:
            return Response(
                {"detail": "Haipatikani kwenye kikapu."},
                status=status.HTTP_404_NOT_FOUND,
            )
        obj.restore()
        # ✅ Tumia params
        _audit(
            request, "trash.restored", model, obj.pk,
            params={"name": f"{model.__name__}#{obj.pk}"},
        )
        return Response({"detail": "Imerejeshwa."})


class TrashPermanentDeleteView(APIView):
    permission_classes = [IsAdminWith2FA]

    def delete(self, request, type, pk):
        import logging
        log = logging.getLogger(__name__)

        model = _resolve_model(type)
        if not model or not issubclass(model, SoftDeleteModel):
            return Response(
                {"detail": "Aina ya kikapu haipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )

        obj = model.all_objects.filter(pk=pk, is_deleted=True).first()
        if not obj:
            return Response(
                {"detail": "Haipatikani kwenye kikapu."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            with transaction.atomic():
                # ✅ Tumia params
                _audit(
                    request, "trash.hard_deleted", model, obj.pk,
                    params={"name": f"{model.__name__}#{obj.pk}"},
                )

                if model.__name__ == "Listing":
                    refunds_created = _create_refunds_for_listing(
                        obj, request.user
                    )
                    if refunds_created:
                        # ✅ Tumia params kwa refunds
                        _audit(
                            request, "trash.refunds_created", model, obj.pk,
                            params={
                                "name": f"{model.__name__}#{obj.pk}",
                                "count": len(refunds_created),
                                "items": ", ".join(refunds_created[:10]),
                            },
                        )

                ok, removed, err = _cascade_protected(obj)
                if not ok:
                    transaction.set_rollback(True)
                    return Response(
                        {
                            "detail": (
                                err
                                or "Haifutiki — inatumika mahali pengine."
                            ),
                            "protected_objects": removed[:10] or [],
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                if removed:
                    # ✅ Tumia params kwa cascade
                    _audit(
                        request, "trash.cascade_deleted", model, obj.pk,
                        params={
                            "name": f"{model.__name__}#{obj.pk}",
                            "count": len(removed),
                            "items": ", ".join(removed[:10]),
                        },
                    )
        except ProtectedError as e:
            return Response(
                {
                    "detail": "Haifutiki — inatumika mahali pengine.",
                    "protected_objects": _format_protected(e),
                },
                status=status.HTTP_409_CONFLICT,
            )
        except Exception as e:
            log.exception(
                "[trash] permanent delete failed for %s#%s: %s",
                model.__name__, obj.pk, e,
            )
            return Response(
                {
                    "detail": f"Hitilafu ya mfumo: {e}",
                    "type": type,
                    "id": pk,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)


class TrashEmptyByTypeView(APIView):
    permission_classes = [IsAdminWith2FA]

    def post(self, request, type):
        import logging
        log = logging.getLogger(__name__)

        model = _resolve_model(type)
        if not model or not issubclass(model, SoftDeleteModel):
            return Response(
                {"detail": "Aina ya kikapu haipatikani."},
                status=status.HTTP_404_NOT_FOUND,
            )

        body = request.data if isinstance(request.data, dict) else {}
        if body.get("confirm") != "DELETE ALL":
            return Response(
                {"detail": 'Tuma {"confirm": "DELETE ALL"} ili kuthibitisha.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        deleted = skipped = 0
        protected_objs = []
        for obj in model.all_objects.filter(is_deleted=True).iterator():
            try:
                with transaction.atomic():
                    # ✅ Tumia details={"sw","en"} kwa muktadha wa "empty-by-type"
                    _audit(
                        request, "trash.hard_deleted", model, obj.pk,
                        details={
                            "sw": f"Kufuta kikapu cha aina: {model.__name__}#{obj.pk} kimefutwa kabisa [KWA NGUVU]",
                            "en": f"Empty-by-type: {model.__name__}#{obj.pk} [FORCED]",
                        },
                    )

                    if model.__name__ == "Listing":
                        _create_refunds_for_listing(obj, request.user)

                    ok, removed, err = _cascade_protected(obj)
                    if not ok:
                        transaction.set_rollback(True)
                        skipped += 1
                        protected_objs.extend(removed[:5] or [err])
                        continue
                    if removed:
                        # ✅ Tumia params kwa cascade
                        _audit(
                            request, "trash.cascade_deleted", model, obj.pk,
                            params={
                                "name": f"{model.__name__}#{obj.pk}",
                                "count": len(removed),
                                "items": ", ".join(removed[:10]),
                            },
                        )
                deleted += 1
            except ProtectedError as e:
                skipped += 1
                protected_objs.extend(_format_protected(e))
            except Exception as e:
                log.exception(
                    "[trash] empty-by-type failed for %s#%s: %s",
                    model.__name__, obj.pk, e,
                )
                skipped += 1
                protected_objs.append(f"{model.__name__}#{obj.pk}: {e}")
        return Response({
            "deleted": deleted,
            "skipped": skipped,
            "protected_objects": protected_objs[:10],
            "forced": True,
        })


class TrashEmptyAllView(APIView):
    permission_classes = [IsAdminWith2FA]

    def post(self, request):
        import logging
        log = logging.getLogger(__name__)

        body = request.data if isinstance(request.data, dict) else {}
        if body.get("confirm") != "DELETE ALL":
            return Response({
                "detail": (
                    'Tuma {"confirm": "DELETE ALL"} ili kuthibitisha. '
                    "Operesheni hii haiwezi kurudishwa."
                )
            }, status=status.HTTP_400_BAD_REQUEST)

        deleted = skipped = 0
        for model in apps.get_models():
            if not issubclass(model, SoftDeleteModel) or model._meta.abstract:
                continue
            if _is_hidden(model):
                continue
            for obj in model.all_objects.filter(is_deleted=True).iterator():
                try:
                    with transaction.atomic():
                        # ✅ Tumia details={"sw","en"} kwa muktadha wa "empty-all"
                        _audit(
                            request, "trash.hard_deleted", model, obj.pk,
                            details={
                                "sw": f"Kufuta kikapu chote: {model.__name__}#{obj.pk} kimefutwa kabisa [KWA NGUVU]",
                                "en": f"Empty-all: {model.__name__}#{obj.pk} [FORCED]",
                            },
                        )

                        if model.__name__ == "Listing":
                            _create_refunds_for_listing(obj, request.user)

                        ok, _removed, _err = _cascade_protected(obj)
                        if not ok:
                            transaction.set_rollback(True)
                            skipped += 1
                            continue
                    deleted += 1
                except ProtectedError:
                    skipped += 1
                except Exception as e:
                    log.exception(
                        "[trash] empty-all failed for %s#%s: %s",
                        model.__name__, obj.pk, e,
                    )
                    skipped += 1
        return Response({
            "deleted": deleted,
            "skipped": skipped,
            "protected_models": [],
            "forced": True,
        })