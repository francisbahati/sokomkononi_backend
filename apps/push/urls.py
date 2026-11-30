# apps/push/urls.py
from django.urls import path

from .views import (
    DeviceRegisterView,
    DeviceUnregisterView,
    PushSubscribeView,
    PushUnsubscribeView,
)


urlpatterns = [
    # Web (Service Worker)
    path("subscribe/", PushSubscribeView.as_view(), name="push-subscribe"),
    path("unsubscribe/", PushUnsubscribeView.as_view(), name="push-unsubscribe"),

    # Mobile (FCM)
    path("device/register/", DeviceRegisterView.as_view(), name="push-device-register"),
    path("device/unregister/", DeviceUnregisterView.as_view(), name="push-device-unregister"),
]
