"""Liveness + deep readiness."""
from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache


def _check_database():
    """Rudisha 'ok' au ujumbe wa kosa."""
    try:
        with connection.cursor() as c:
            c.execute("SELECT 1")
            c.fetchone()
        return "ok"
    except Exception as exc:
        return str(exc)


def _check_redis():
    """Rudisha 'ok' au ujumbe wa kosa (write + read kupitia cache)."""
    try:
        cache.set("__health__", "1", 5)
        return "ok" if cache.get("__health__") == "1" else "read_failed"
    except Exception as exc:
        return str(exc)


@never_cache
def health(request):
    """
    Ukaguzi wa haraka: database + Redis.
    Ikiwa kimoja kimefeli -> 503 (status "unhealthy").
    """
    db = _check_database()
    redis = _check_redis()
    ok = db == "ok" and redis == "ok"
    return JsonResponse(
        {
            "status": "ok" if ok else "unhealthy",
            "database": db,
            "redis": redis,
            "time": timezone.now().isoformat(),
        },
        status=200 if ok else 503,
    )


@never_cache
def health_deep(request):
    """
    Sawa na health() lakini hali ni "degraded" badala ya "unhealthy".
    Imehifadhiwa kwa ajili ya URL zilizopo tayari.
    """
    db = _check_database()
    redis = _check_redis()
    ok = db == "ok" and redis == "ok"
    return JsonResponse(
        {
            "status": "ok" if ok else "degraded",
            "database": db,
            "redis": redis,
        },
        status=200 if ok else 503,
    )
