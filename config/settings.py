# ============================================================
# config/settings.py — SokoMkononi (production-ready)
# ============================================================
import os
from datetime import timedelta
from pathlib import Path

from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

# django-csp 4.0 constants
from csp.constants import SELF, UNSAFE_INLINE, UNSAFE_EVAL

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def env_bool(key, default=False):
    v = os.environ.get(key)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def env_list(key, default=""):
    raw = os.environ.get(key, default) or ""
    return [i.strip() for i in raw.split(",") if i.strip()]


def env_int(key, default=0):
    v = os.environ.get(key)
    if v is None or v == "":
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ---------------- CORE ----------------
SECRET_KEY = os.environ.get("SECRET_KEY", "insecure-dev-key-change-me")
DEBUG = env_bool("DEBUG", False)

if not DEBUG:
    if SECRET_KEY == "insecure-dev-key-change-me":
        raise ImproperlyConfigured("SECRET_KEY must be set when DEBUG=False.")
    if len(SECRET_KEY) < 50:
        raise ImproperlyConfigured("SECRET_KEY must be at least 50 chars in production.")

ALLOWED_HOSTS = list(dict.fromkeys(
    env_list("ALLOWED_HOSTS", "127.0.0.1,localhost") + [
        "sokomkononi.co.tz",
        "www.sokomkononi.co.tz",
        "api.sokomkononi.co.tz",
        "127.0.0.1",
        "localhost",
    ]
))
SITE_URL = os.environ.get("SITE_URL", "https://sokomkononi.co.tz")

INSTALLED_APPS = [
    "daphne",
    "channels",
    "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    # DRF
    "rest_framework", "rest_framework_simplejwt", "rest_framework_simplejwt.token_blacklist",
    "corsheaders", "django_filters", "drf_spectacular",
    "drf_spectacular_sidecar", "storages", "csp",
    # Apps
    "apps.core", "apps.stats",
    "apps.payments", "apps.contact", "apps.accounts", "apps.categories", "apps.listings",
    "apps.boosting", "apps.deals", "apps.transactions", "apps.finance",
    "apps.notifications", "apps.waiting_list", "apps.saved", "apps.searches",
    "apps.leads", "apps.verifications", "apps.tickets",
    "apps.audit", "apps.feedback", "apps.announcements", "apps.content", "apps.rbac",
    "apps.system_settings", "apps.bundles", "apps.credits", "apps.banners",
    "apps.leading_fees", "apps.advertisement_fees", "apps.reservation_rates",
    "apps.newsletter", "apps.push",
]

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "csp.middleware.CSPMiddleware",
    "apps.core.middleware.RequestIDMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.debug",
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

if env_bool("USE_SQLITE", False):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }
else:
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("DB_NAME", "sokomkononi"),
        "USER": os.environ.get("DB_USER", "postgres"),
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),
        "HOST": os.environ.get("DB_HOST", "localhost"),
        "PORT": os.environ.get("DB_PORT", "5432"),
        "CONN_MAX_AGE": 60,
    }}

AUTH_USER_MODEL = "accounts.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ============================================================
# CACHE — Redis kwa cache ya API (fail-open)
# ============================================================
_REDIS_CACHE_URL = (
    os.environ.get("REDIS_CACHE_URL")
    or os.environ.get("CELERY_BROKER_URL", "")
)

if _REDIS_CACHE_URL.startswith(("redis://", "rediss://")):
    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": _REDIS_CACHE_URL,
            "TIMEOUT": env_int("CACHE_DEFAULT_TIMEOUT", 300),
            "KEY_PREFIX": os.environ.get("CACHE_KEY_PREFIX", "smk"),
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
                # Fail-open: Redis ikishindwa, cache.get() inarudisha None
                # badala ya kurusha exception (na kusababisha 500).
                "IGNORE_EXCEPTIONS": env_bool("CACHE_IGNORE_EXCEPTIONS", True),
                "CONNECTION_POOL_KWARGS": {
                    "max_connections": env_int("CACHE_MAX_CONNECTIONS", 100),
                    "retry_on_timeout": env_bool("CACHE_RETRY_ON_TIMEOUT", True),
                },
            },
        }
    }
    if "django_ratelimit" not in INSTALLED_APPS:
        INSTALLED_APPS.append("django_ratelimit")
else:
    # Dev / fallback — in-memory (haifanyi kazi multi-worker)
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "soko-default",
        }
    }

# Log exceptions zilizopuuzwa (Redis down) ili uzijue kwenye logs.
DJANGO_REDIS_LOG_IGNORED_EXCEPTIONS = True
DJANGO_REDIS_LOGGER = "apps.core.redis_logger"

# ============================================================
# DJANGO CHANNELS (WebSocket)
# ============================================================
_CHANNEL_REDIS_URL = os.environ.get(
    "CHANNEL_REDIS_URL",
    _REDIS_CACHE_URL or "redis://localhost:6379/0",
)

if _CHANNEL_REDIS_URL.startswith(("redis://", "rediss://")):
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {
                "hosts": [_CHANNEL_REDIS_URL],
                "prefix": os.environ.get("CHANNEL_PREFIX", "smk"),
                "capacity": env_int("CHANNEL_CAPACITY", 1500),
                "expiry": env_int("CHANNEL_EXPIRY", 60),
            },
        }
    }
else:
    # Dev / fallback — in-memory (haifanyi kazi multi-worker)
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels.layers.InMemoryChannelLayer",
        }
    }

LANGUAGE_CODE = os.environ.get("LANGUAGE_CODE", "sw")
TIME_ZONE = "Africa/Dar_es_Salaam"
USE_I18N = True
USE_TZ = True

LANGUAGES = [
    ("sw", "Kiswahili"),
    ("en", "English"),
]

LOCALE_PATHS = [BASE_DIR / "locale"]

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 2000

# ---------------- R2 STORAGE ----------------
R2_BUCKET_NAME = os.environ.get("R2_BUCKET_NAME", "")
R2_ENDPOINT_URL = os.environ.get("R2_ENDPOINT_URL", "")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_MEDIA_LOCATION = os.environ.get("R2_MEDIA_LOCATION", "media")
R2_PRIVATE_LOCATION = os.environ.get("R2_PRIVATE_LOCATION", "private")

_raw_domain = (os.environ.get("R2_CUSTOM_DOMAIN", "") or "").strip().rstrip("/")
_raw_domain = _raw_domain.replace("https//", "https://").replace("http//", "http://")
for _p in ("https://", "http://"):
    if _raw_domain.startswith(_p):
        _raw_domain = _raw_domain[len(_p):]
R2_CUSTOM_DOMAIN = _raw_domain or None

R2_ENABLED = bool(R2_BUCKET_NAME and R2_ENDPOINT_URL and R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY)
SIGNED_URL_EXPIRY = int(os.getenv("SIGNED_URL_EXPIRY", "3600"))

_default_storage = (
    "config.storages.CloudflareR2MediaStorage" if R2_ENABLED
    else "django.core.files.storage.FileSystemStorage"
)

STORAGES = {
    "default": {"BACKEND": _default_storage},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

# ============================================================
# CSP — django-csp 4.0 (muundo mpya)
# ============================================================
R2_PUBLIC_ORIGIN = f"https://{R2_CUSTOM_DOMAIN}" if R2_CUSTOM_DOMAIN else None

_CSP_IMG_SRC = [SELF, "data:", "blob:"]
_CSP_MEDIA_SRC = [SELF]
if R2_PUBLIC_ORIGIN:
    _CSP_IMG_SRC.append(R2_PUBLIC_ORIGIN)
    _CSP_MEDIA_SRC.append(R2_PUBLIC_ORIGIN)

_connect_src = [SELF] + [
    o for o in [
        "https://api.sokomkononi.co.tz",
        "https://sokomkononi.co.tz",
        "https://www.sokomkononi.co.tz",
        "https://appleid.apple.com",
        "https://cloudflareinsights.com",
        R2_PUBLIC_ORIGIN,
        # WebSocket
        "wss://sokomkononi.co.tz",
        "wss://www.sokomkononi.co.tz",
        "wss://api.sokomkononi.co.tz",
    ] if o
]

if DEBUG:
    _connect_src += [
        "ws://localhost:5173",
        "ws://127.0.0.1:5173",
        "ws://localhost:8000",
        "ws://127.0.0.1:8000",
    ]

CONTENT_SECURITY_POLICY = {
    "EXCLUDE_URL_PREFIXES": ["/api/docs", "/api/schema", "/admin", "/docs"],
    "DIRECTIVES": {
        "default-src": [SELF],
        "img-src": _CSP_IMG_SRC,
        "media-src": _CSP_MEDIA_SRC,
        "script-src": [
            SELF, UNSAFE_INLINE, UNSAFE_EVAL,
            "https://unpkg.com",
            "https://cdn.jsdelivr.net",
            "https://static.cloudflareinsights.com",
            "https://appleid.cdn-apple.com",
        ],
        "script-src-elem": [
            SELF, UNSAFE_INLINE, UNSAFE_EVAL,
            "https://unpkg.com",
            "https://cdn.jsdelivr.net",
            "https://static.cloudflareinsights.com",
            "https://appleid.cdn-apple.com",
        ],
        "style-src": [
            SELF, UNSAFE_INLINE,
            "https://unpkg.com",
            "https://cdn.jsdelivr.net",
            "https://fonts.googleapis.com",
        ],
        "style-src-elem": [
            SELF, UNSAFE_INLINE,
            "https://unpkg.com",
            "https://cdn.jsdelivr.net",
            "https://fonts.googleapis.com",
        ],
        "font-src": [SELF, "data:", "https://fonts.gstatic.com", "https://www.apple.com"],
        "connect-src": _connect_src,
        "frame-src": [SELF, "https://appleid.apple.com"],
        "frame-ancestors": ["'none'"],
        "base-uri": [SELF],
        "form-action": [SELF, "https://appleid.apple.com"],
    },
}

# ============================================================
# CORS
# ============================================================
_CORS_REQUIRED_ORIGINS = [
    "https://sokomkononi.co.tz",
    "https://www.sokomkononi.co.tz",
    "https://api.sokomkononi.co.tz",
]

if DEBUG:
    _CORS_REQUIRED_ORIGINS += [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
    ]

CORS_ALLOWED_ORIGINS = list(dict.fromkeys(
    env_list("CORS_ALLOWED_ORIGINS", "") + _CORS_REQUIRED_ORIGINS
))

CORS_ALLOW_CREDENTIALS = env_bool("CORS_ALLOW_CREDENTIALS", True)
CORS_PREFLIGHT_MAX_AGE = env_int("CORS_PREFLIGHT_MAX_AGE", 86400)

CORS_ALLOW_HEADERS = [
    "accept",
    "accept-encoding",
    "accept-language",
    "authorization",
    "cache-control",
    "content-type",
    "dnt",
    "origin",
    "pragma",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
    "x-access-token",
    "idempotency-key",
    "x-idempotency-key",
    "x-request-id",
    "x-client",
]
CORS_ALLOW_METHODS = ["DELETE", "GET", "OPTIONS", "PATCH", "POST", "PUT"]
CORS_ALLOW_ALL_ORIGINS = False
CORS_URLS_REGEX = r"^.*$"

# ============================================================
# CSRF TRUSTED ORIGINS
# ============================================================
_CSRF_REQUIRED_ORIGINS = [
    "https://sokomkononi.co.tz",
    "https://www.sokomkononi.co.tz",
    "https://api.sokomkononi.co.tz",
]

if DEBUG:
    _CSRF_REQUIRED_ORIGINS += [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
    ]

CSRF_TRUSTED_ORIGINS = list(dict.fromkeys(
    env_list("CSRF_TRUSTED_ORIGINS", "") + _CSRF_REQUIRED_ORIGINS
))

# ---------------- DRF ----------------
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "")

REST_FRAMEWORK = {
    "NUM_PROXIES": int(os.environ.get("NUM_PROXIES", "2")),
    "URL_FORMAT_OVERRIDE": None,
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "apps.core.auth.Admin2FAFlexibleJWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.DefaultPagination",
    "PAGE_SIZE": 20,
    "DEFAULT_FILTER_BACKENDS": (
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "apps.core.exceptions.handler",
    "DEFAULT_THROTTLE_CLASSES": (
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
        "rest_framework.throttling.ScopedRateThrottle",
    ),
    "DEFAULT_THROTTLE_RATES": {
        "register": "10/hour",
        "login": "20/min",
        "otp_send": "5/hour",
        "otp_verify": "10/hour",
        "password_reset": "5/hour",
        "anon": "100/min",
        "user": "5000/hour",
        "payment_poll": "120/min",
        "support_ticket": "5/hour",
        "support_ticket_admin": "500/hour",
        "contact": "5/hour",
        "refresh": "60/min",
        "verification_request": "5/hour",
        "newsletter": "5/hour",
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=20),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=14),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": False,
    "ALGORITHM": "HS256",
    "SIGNING_KEY": SECRET_KEY,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
    "AUTH_TOKEN_CLASSES": ("rest_framework_simplejwt.tokens.AccessToken",),
}

# ---------------- ADMIN 2FA ----------------
ADMIN_REQUIRE_2FA = env_bool("ADMIN_REQUIRE_2FA", True)
ADMIN_2FA_GUARD_READS = env_bool("ADMIN_2FA_GUARD_READS", False)
ADMIN_2FA_ENFORCE_TOKEN_CLAIM = env_bool("ADMIN_2FA_ENFORCE_TOKEN_CLAIM", False)

DJANGO_ADMIN_ENABLED = env_bool("DJANGO_ADMIN_ENABLED", True)
DJANGO_ADMIN_URL = os.environ.get("DJANGO_ADMIN_URL", "admin")
DJANGO_ADMIN_SUPERUSER_ONLY = env_bool("DJANGO_ADMIN_SUPERUSER_ONLY", False)

# ---------------- SPECTACULAR (SWAGGER) ----------------
SPECTACULAR_SETTINGS = {
    "TITLE": "SokoMkononi API",
    "DESCRIPTION": "SokoMkononi marketplace API",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
    "COMPONENT_SPLIT_REQUEST": True,
    "SORT_OPERATIONS": False,
    "ENUM_NAME_OVERRIDES": {
        "TransactionStatusEnum": "apps.transactions.models.Transaction.Status.choices",
        "ReservationStatusEnum": "apps.transactions.models.Reservation.Status.choices",
        "InspectionStatusEnum": "apps.transactions.models.InspectionPeriod.Status.choices",
        "ListingStatusEnum": "apps.listings.models.Listing.Status.choices",
        "ListingFeeStatusEnum": "apps.listings.models.ListingFee.PaymentStatus.choices",
        "BoostStatusEnum": "apps.boosting.models.ListingBoost.BoostStatus.choices",
        "BoostPaymentStatusEnum": "apps.boosting.models.ListingBoost.PaymentStatus.choices",
        "DealRoomStatusEnum": "apps.deals.models.DealRoom.Status.choices",
        "BundleStatusEnum": "apps.bundles.models.BundlePurchase.Status.choices",
        "BundleTypeEnum": "apps.bundles.models.Bundle.Type.choices",
        "BannerPaymentStatusEnum": [
            ("PENDING", "Pending"),
            ("PAID", "Paid"),
            ("FAILED", "Failed"),
            ("REFUNDED", "Refunded"),
        ],
        "NotificationTypeEnum": "apps.notifications.models.Notification.NotificationType.choices",
        "NotificationPriorityEnum": "apps.notifications.models.Notification.Priority.choices",
        "NotificationAudienceEnum": "apps.notifications.models.Notification.Audience.choices",
        "TicketStatusEnum": "apps.tickets.models.Ticket.Status.choices",
        "TicketPriorityEnum": "apps.tickets.models.Ticket.Priority.choices",
        "TicketCategoryEnum": "apps.tickets.models.Ticket.Category.choices",
        "VerificationStatusEnum": "apps.verifications.models.VerificationRequest.Status.choices",
        "VerificationTypeEnum": "apps.verifications.models.VerificationRequest.Type.choices",
        "LeadingStatusEnum": "apps.leading_fees.models.ListingLeading.Status.choices",
        "LeadingPaymentStatusEnum": "apps.leading_fees.models.ListingLeading.PaymentStatus.choices",
        "PayoutStatusEnum": "apps.payments.models.Payout.Status.choices",
        "WaitingListStatusEnum": "apps.waiting_list.models.WaitingListEntry.Status.choices",
        "UserAccountTypeEnum": "apps.accounts.models.User.AccountType.choices",
    },
}

if not DEBUG and env_bool("RESTRICT_DOCS", True):
    SPECTACULAR_SETTINGS["SERVE_PERMISSIONS"] = [
        "rest_framework.permissions.IsAdminUser",
    ]

# ---------------- EMAIL ----------------
_default_email_backend = (
    "django.core.mail.backends.console.EmailBackend"
    if DEBUG else
    "django.core.mail.backends.smtp.EmailBackend"
)
EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", _default_email_backend)
if not DEBUG and EMAIL_BACKEND.endswith("console.EmailBackend"):
    raise ImproperlyConfigured("EMAIL_BACKEND=console is not allowed when DEBUG=False.")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = env_int("EMAIL_PORT", 587)
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "SokoMkononi <no-reply@sokomkononi.co.tz>")

if not DEBUG and not EMAIL_HOST:
    raise ImproperlyConfigured("EMAIL_HOST must be set when DEBUG=False.")

ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "support@sokomkononi.co.tz")
TRUSTED_PROXY_CIDRS = env_list("TRUSTED_PROXY_CIDRS", "")
ADMINS = [("SokoMkononi Admin", ADMIN_EMAIL)]
MANAGERS = ADMINS

# ============================================================
# WEB PUSH (VAPID)
# ============================================================
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_ADMIN_EMAIL = os.environ.get(
    "VAPID_ADMIN_EMAIL", "support@sokomkononi.co.tz"
)

# ---------------- SOCIAL ----------------
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
APPLE_SERVICES_ID = os.environ.get("APPLE_CLIENT_ID", "co.tz.sokomkononi.web")

PYNEXTSMS_TOKEN = os.environ.get("PYNEXTSMS_TOKEN", "")
PYNEXTSMS_SENDER_ID = os.environ.get("PYNEXTSMS_SENDER_ID", "")

# ---------------- FIMIPAY PAYMENTS ----------------
FIMIPAY_SECRET_KEY = os.environ.get("FIMIPAY_SECRET_KEY", "")
FIMIPAY_WEBHOOK_SECRET = os.environ.get("FIMIPAY_WEBHOOK_SECRET", "")
FIMIPAY_BASE_URL = "https://fimipay.com/api/v1"
FIMIPAY_CURRENCY = os.environ.get("FIMIPAY_CURRENCY", "TZS")
FIMIPAY_DEFAULT_REDIRECT_URL = os.environ.get(
    "FIMIPAY_DEFAULT_REDIRECT_URL", f"{SITE_URL.rstrip('/')}/payments/return"
)

if not DEBUG and not FIMIPAY_SECRET_KEY:
    raise ImproperlyConfigured("FIMIPAY_SECRET_KEY must be set when DEBUG=False.")
if not DEBUG and not FIMIPAY_WEBHOOK_SECRET:
    raise ImproperlyConfigured("FIMIPAY_WEBHOOK_SECRET must be set when DEBUG=False.")

# ---------------- CELERY ----------------
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", "redis://localhost:6379/0")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 10 * 60
CELERY_TASK_SOFT_TIME_LIMIT = 8 * 60
CELERY_RESULT_EXPIRES = 60 * 60 * 24
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_ALWAYS_EAGER = env_bool("CELERY_TASK_ALWAYS_EAGER", False)
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_IMPORTS = ("apps.listings.price_drop", "apps.searches.alerts")

CELERY_BEAT_SCHEDULE = {
    "purge-soft-deleted": {"task": "core.purge_soft_deleted", "schedule": crontab(hour=3, minute=0)},
    "expire-stale-reservations": {"task": "transactions.expire_stale_reservations", "schedule": crontab(minute="*")},
    "reconcile-stuck-reserved": {"task": "transactions.reconcile_stuck_reserved_listings", "schedule": crontab(minute="*/5")},
    "expire-unpaid-reservations": {"task": "transactions.expire_unpaid_reservations", "schedule": crontab(minute="*/10")},
    "expire-overdue-payments": {"task": "transactions.expire_overdue_payments", "schedule": crontab(minute="*/5")},
    "expire-stale-inspections": {"task": "transactions.expire_stale_inspections", "schedule": crontab(minute="*/15")},
    "warn-expiring-reservations": {"task": "transactions.warn_expiring_reservations", "schedule": crontab(minute=0)},
    "expire-stale-boosts": {"task": "boosting.expire_stale_boosts", "schedule": crontab(minute="*/15")},
    "expire-stale-banners": {"task": "banners.expire_stale_banners", "schedule": crontab(minute="*/15")},
    "expire-stale-credits": {"task": "credits.expire_stale_credits", "schedule": crontab(hour=2, minute=30)},
    "notify-expiring-credits": {
        "task": "credits.notify_expiring_credits",
        "schedule": crontab(hour=9, minute=0),
    },
    "cleanup-stale-services": {"task": "credits.cleanup_stale_services", "schedule": crontab(hour=2, minute=45)},
    "refresh-pending-payouts": {"task": "payments.refresh_pending_payouts", "schedule": crontab(minute="*/10")},
    "expire-stale-leading": {"task": "leading_fees.expire_stale_leading", "schedule": crontab(minute="*/15")},
    "cleanup-otp": {"task": "accounts.cleanup_old_otps", "schedule": crontab(hour=2, minute=15)},
    "cleanup-outstanding-tokens": {"task": "accounts.cleanup_expired_tokens", "schedule": crontab(hour=2, minute=25)},
    "expire-stale-success-fee": {"task": "finance.expire_stale_success_fee", "schedule": crontab(hour=3, minute=15)},
    "waiting-list-expire-notified": {"task": "waiting_list.expire_notified", "schedule": crontab(minute="*/15")},
    "announcements-flush-scheduled": {"task": "announcements.flush_scheduled", "schedule": crontab(minute="*/5")},
    "expire-stale-listings": {
        "task": "listings.expire_stale_listings",
        "schedule": crontab(hour=2, minute=0),
    },
    "cleanup-old-data-exports": {
        "task": "accounts.cleanup_old_data_exports",
        "schedule": crontab(hour=3, minute=30),
    },
    "cleanup-expired-boosts": {
        "task": "listings.cleanup_expired_boosts",
        "schedule": crontab(hour=2, minute=5),
    },
    "sync-pending-fimipay-statuses": {
        "task": "payments.sync_pending_fimipay_statuses",
        "schedule": crontab(minute="*/5"),
        "kwargs": {"since_hours": 720},
    },
    "notify-expiring-in-5-minutes": {
        "task": "transactions.notify_expiring_in_5_minutes",
        "schedule": crontab(minute="*/2"),
    },
    "notify-waiting-list-expiring": {
        "task": "transactions.notify_waiting_list_expiring",
        "schedule": crontab(minute="*/2"),
    },
    "notify-price-drops": {
        "task": "listings.notify_price_drops",
        "schedule": crontab(minute="*/10"),
    },
    "send-search-alerts": {
        "task": "searches.send_search_alerts",
        "schedule": crontab(minute="*/5"),
    },
}

# ---------------- SECURITY (prod) ----------------
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = "DENY"
    SECURE_REFERRER_POLICY = "same-origin"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"verbose": {"format": "[{levelname}] {asctime} {name}:{lineno} — {message}", "style": "{"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "verbose"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        "django.security": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "csp": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "celery": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "apps": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "corsheaders": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
        # Logger maalum kwa django-redis (IGNORE_EXCEPTIONS)
        "apps.core.redis_logger": {"handlers": ["console"], "level": "WARNING", "propagate": False},
    },
}

# ---------------- SENTRY (optional) ----------------
SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
if SENTRY_DSN:
    try:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration
        from sentry_sdk.integrations.celery import CeleryIntegration
        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=[DjangoIntegration(), CeleryIntegration()],
            traces_sample_rate=float(os.environ.get("SENTRY_TRACES_RATE", "0.1")),
            send_default_pii=False,
            environment=os.environ.get("SENTRY_ENV", "production" if not DEBUG else "local"),
        )
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Sentry init failed")

# ---------------- CSRF COOKIE ----------------
CSRF_COOKIE_HTTPONLY = False
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SECURE = not DEBUG

# ============================================================
# LISTING FEE BEHAVIOUR
# ============================================================
LISTING_FEE_ALLOW_FALLBACK = env_bool("LISTING_FEE_ALLOW_FALLBACK", False)
LISTING_FEE_REPRICE_AFTER_HOURS = env_int("LISTING_FEE_REPRICE_AFTER_HOURS", 24)

# ============================================================
# DATA EXPORT
# ============================================================
DATA_EXPORT_RETENTION_DAYS = env_int("DATA_EXPORT_RETENTION_DAYS", 7)

# ============================================================
# ADMIN PATH
# ============================================================
ADMIN_PATH = os.environ.get("ADMIN_PATH", "/smk-control-9x7k")

# ============================================================
# HEALTH CHECK — Redis
# ============================================================
# Tumia function hii kwenye view ya /health/ (mfano apps/core/views.py):
#
#   from django.conf import settings
#   from django.http import JsonResponse
#   from django.views.decorators.cache import never_cache
#
#   @never_cache
#   def health(request):
#       return JsonResponse(settings.health_check_redis())
#
# Mfano wa view kamili umo chini ya settings.py (kama comment).

def health_check_redis():
    """
    Angalia kama Redis (cache, channel layer, celery) inafanya kazi.
    Inarudisha dict: {status, cache, channels, celery}.
    """
    import json
    from django.core.cache import cache

    result = {
        "status": "ok",
        "cache": "unknown",
        "channels": "unknown",
        "celery": "unknown",
    }

    # ── Cache ──
    try:
        cache.set("smk:health:cache", "ok", 10)
        result["cache"] = "ok" if cache.get("smk:health:cache") == "ok" else "fail"
    except Exception as exc:
        result["cache"] = f"fail: {type(exc).__name__}"
        result["status"] = "degraded"

    # ── Channel layer ──
    try:
        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync

        layer = get_channel_layer()
        if layer is None:
            result["channels"] = "not configured"
        else:
            async_to_sync(layer.group_send)(
                "smk:health:channels",
                {"type": "health.check", "text": "ok"},
            )
            result["channels"] = "ok"
    except Exception as exc:
        result["channels"] = f"fail: {type(exc).__name__}"
        result["status"] = "degraded"

    # ── Celery ──
    try:
        from config.celery import app as celery_app
        pong = celery_app.control.ping(timeout=1.0)
        result["celery"] = "ok" if pong else "no workers"
        if not pong:
            result["status"] = "degraded"
    except Exception as exc:
        result["celery"] = f"fail: {type(exc).__name__}"
        result["status"] = "degraded"

    return result


# ============================================================
# SILENCE WARNINGS
# ============================================================
SILENCED_SYSTEM_CHECKS = ["django_ratelimit.W001"]