# apps/push/models.py
from django.conf import settings
from django.db import models


class PushSubscription(models.Model):
    """
    Subscription ya Service Worker kwa push notifications.

    Kila kifaa/browser kina subscription yake. Mtumiaji anaweza kuwa
    na subscriptions nyingi (simu + laptop). Tuma kwa zote.

    `endpoint` ni URL ya kipekee ya push service (Firefox, Chrome, Safari).
    `p256dh` na `auth` ni keys za encryption.
    """
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
        verbose_name="Mtumiaji",
    )
    endpoint = models.URLField(
        max_length=500,
        unique=True,
        verbose_name="Endpoint",
    )
    p256dh = models.CharField(
        max_length=200,
        verbose_name="P256DH key",
    )
    auth = models.CharField(
        max_length=100,
        verbose_name="Auth key",
    )
    user_agent = models.CharField(
        max_length=255,
        blank=True,
        verbose_name="User Agent",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
    )
    last_used_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Ilitumika mwisho",
    )

    class Meta:
        db_table = "push_subscriptions"
        ordering = ["-created_at"]
        verbose_name = "Push subscription"
        verbose_name_plural = "Push subscriptions"

        indexes = [
            models.Index(
                fields=["user"],
                name="push_sub_user_idx",
            ),
        ]

    def __str__(self):
        return f"{self.user} → {self.endpoint[:50]}…"


class DeviceToken(models.Model):
    """
    FCM token ya app ya simu (Android / iOS).

    Kila simu ina token yake. Mtumiaji anaweza kuwa na simu nyingi.
    `token` ni unique: mtu mwingine akiingia kwenye simu ile ile,
    token inahamia kwa mtumiaji mpya (angalia DeviceRegisterView),
    kwa hiyo mtu wa kwanza hapati tena arifa za mwingine.
    """

    class Platform(models.TextChoices):
        ANDROID = "android", "Android"
        IOS = "ios", "iOS"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="device_tokens",
        verbose_name="Mtumiaji",
    )
    token = models.CharField(
        max_length=512,
        unique=True,
        verbose_name="FCM token",
    )
    platform = models.CharField(
        max_length=10,
        choices=Platform.choices,
        verbose_name="Platform",
    )
    app_version = models.CharField(
        max_length=30,
        blank=True,
        verbose_name="Toleo la app",
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        verbose_name="Hai",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
    )
    last_seen_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Ilionekana mwisho",
    )

    class Meta:
        db_table = "push_device_tokens"
        ordering = ["-last_seen_at"]
        verbose_name = "Device token"
        verbose_name_plural = "Device tokens"

        indexes = [
            models.Index(
                fields=["user", "is_active"],
                name="push_dev_user_active_idx",
            ),
        ]

    def __str__(self):
        return f"{self.user} → {self.platform} {self.token[:16]}…"
