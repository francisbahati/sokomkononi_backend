# ============================================================
# apps/core/cache.py
#
# Helpers za cache ya API views (django-redis, fail-open).
#
#  - cached_list(...)         decorator ya list/sent/similar (GET)
#  - InvalidateCacheOnWrite   mixin: futa cache baada ya POST/PUT/PATCH/DELETE
#                             yenye mafanikio (inajumuisha @action zote)
#  - delete_prefix(prefix)    futa keys zote za prefix
#
# Redis ikizima (IGNORE_EXCEPTIONS=True) cache.get() inarudisha None,
# kwa hiyo view inaenda DB kama kawaida — hakuna 500.
# ============================================================
import functools
import hashlib

from django.core.cache import cache
from django.db import transaction
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response


def request_cache_key(request, prefix):
    """
    Key ya kipekee kwa scheme + host + path + query string + lugha.

    Host/scheme vimo kwa sababu serializers (picha za listings, links za
    pagination) zinatumia request.build_absolute_uri(): bila hivi, jibu
    lililohifadhiwa kupitia api.sokomkononi.co.tz lingerudishwa kwa
    mtumiaji wa www.sokomkononi.co.tz likiwa na URLs za host nyingine.
    Accept-Language imo kwa sababu majibu yanaweza kutofautiana sw/en.
    Mfano: "categories:3f2a9c..."
    """
    raw = "|".join((
        request.scheme,
        request.get_host(),
        request.path,
        request.META.get("QUERY_STRING", ""),
        request.META.get("HTTP_ACCEPT_LANGUAGE", ""),
    ))
    digest = hashlib.md5(raw.encode("utf-8"), usedforsecurity=False).hexdigest()
    return f"{prefix}:{digest}"


def delete_prefix(prefix):
    """Futa keys zote zinazoanza na `prefix:` (django-redis delete_pattern)."""
    if hasattr(cache, "delete_pattern"):
        cache.delete_pattern(f"{prefix}:*")
    else:
        cache.clear()  # LocMem ya dev pekee


def get_or_set(key, producer, timeout=300):
    """Cache ya low-level kwa data maalum (si response nzima)."""
    data = cache.get(key)
    if data is None:
        data = producer()
        cache.set(key, data, timeout)
    return data


def cached_list(prefix, ttl=300, allow=None):
    """
    Decorator kwa method ya ViewSet inayojibu GET (list, sent, similar).

    prefix : jina la kundi la keys (linatumika na delete_prefix)
    ttl    : sekunde
    allow  : function(view, request) -> bool. Kama inarudisha False,
             cache inapitwa (mfano: staff, au mtumiaji aliyeingia).

    Kwa @action, weka @action JUU ya decorator hii.
    """
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(self, request, *args, **kwargs):
            if request.method != "GET" or (allow and not allow(self, request)):
                return fn(self, request, *args, **kwargs)

            key = request_cache_key(request, prefix)
            data = cache.get(key)
            if data is not None:
                return Response(data)

            response = fn(self, request, *args, **kwargs)
            if response.status_code == 200:
                cache.set(key, response.data, ttl)
            return response
        return wrapper
    return decorator


class InvalidateCacheOnWrite:
    """
    Weka KWANZA kwenye bases za ViewSet:

        class BundleViewSet(InvalidateCacheOnWrite, viewsets.ModelViewSet):
            invalidate_prefixes = ("bundles",)

    Request yoyote isiyo-safe (POST/PUT/PATCH/DELETE) yenye status < 400
    inafuta cache ya prefixes zilizoorodheshwa, baada ya transaction
    kukamilika (on_commit) ili cache isijazwe na data ya zamani.
    """
    invalidate_prefixes = ()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if request.method not in SAFE_METHODS and response.status_code < 400:
            for prefix in self.invalidate_prefixes:
                transaction.on_commit(functools.partial(delete_prefix, prefix))
        return response
