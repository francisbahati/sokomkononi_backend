# apps/push/fcm.py
"""
Tuma push notification kwa simu (Android + iOS) kupitia Firebase Cloud
Messaging (firebase-admin).

Credentials (service-account JSON) zinasomwa kwa mpangilio huu:
  1. settings.FIREBASE_CREDENTIALS_JSON
  2. env FIREBASE_CREDENTIALS_JSON
  3. env FIREBASE_CREDENTIALS
  4. env GOOGLE_APPLICATION_CREDENTIALS

Thamani inaweza kuwa:
  - JSON yenyewe, MSTARI MMOJA (inaanza na "{"), au
  - path ya faili la JSON ndani ya container, au
  - JSON iliyofanywa base64.

Inatumika na `apps/notifications/services/notification.py`.
"""
import base64
import json
import logging
import os

from django.conf import settings

from .models import DeviceToken

logger = logging.getLogger(__name__)

FCM_BATCH_SIZE = 500  # kikomo cha FCM kwa multicast


def _read_raw_credentials():
    for value in (
        getattr(settings, "FIREBASE_CREDENTIALS_JSON", ""),
        os.environ.get("FIREBASE_CREDENTIALS_JSON", ""),
        os.environ.get("FIREBASE_CREDENTIALS", ""),
        os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", ""),
    ):
        value = (value or "").strip()
        if value:
            return value
    return ""


def _parse_credentials(raw):
    """Rudisha dict (JSON) au path ya faili kwa ajili ya credentials.Certificate."""
    # Ondoa nukuu za nje kama zipo ('...' au "...")
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1].strip()

    if raw.startswith("{"):
        # strict=False inakubali newline halisi ndani ya private_key
        return json.loads(raw, strict=False)

    if os.path.isfile(raw):
        return raw

    # Jaribu base64
    decoded = base64.b64decode(raw).decode("utf-8")
    return json.loads(decoded, strict=False)


def _get_app():
    """Anzisha Firebase app mara moja kwa process. None kama haijawekwa."""
    try:
        import firebase_admin
        from firebase_admin import credentials
    except ImportError:
        logger.warning(
            "[fcm] firebase-admin haipo. Ongeza `firebase-admin` kwenye requirements.txt."
        )
        return None

    try:
        return firebase_admin.get_app()
    except ValueError:
        pass  # bado haijaanzishwa

    raw = _read_raw_credentials()
    if not raw:
        logger.warning("[fcm] Firebase credentials hazijawekwa.")
        return None

    try:
        cred = credentials.Certificate(_parse_credentials(raw))
        return firebase_admin.initialize_app(cred)
    except Exception:
        logger.exception(
            "[fcm] Imeshindwa kuanzisha Firebase app. Kama FIREBASE_CREDENTIALS_JSON "
            "ina mistari mingi, ibadilishe iwe mstari mmoja (au tumia base64)."
        )
        return None


def send_fcm_to_user(
    *,
    user,
    title,
    body,
    url="",
    notification_type="",
    extra=None,
):
    """
    Tuma kwa simu zote zinazotumika za mtumiaji.

    `extra` (dict, hiari): data ya ziada kwa mobile, mfano
    notification_id, related_object_type, related_object_id, side,
    audience. Thamani None/"" zinarukwa; zote zinabadilishwa kuwa string.

    Inarudisha idadi ya simu zilizofanikiwa (int). Haitupi exception
    kwa makosa ya FCM; inarudisha 0 au idadi ya waliofanikiwa.

    Tokens zilizokufa (app imefutwa / token imebadilika) zinawekwa
    is_active=False ili zisijaribiwe tena.
    """
    tokens = list(
        DeviceToken.objects
        .filter(user=user, is_active=True)
        .values_list("token", flat=True)
    )
    if not tokens:
        return 0

    app = _get_app()
    if app is None:
        return 0

    from firebase_admin import messaging

    # Thamani zote za `data` lazima ziwe string
    data = {
        "url": str(url or ""),
        "type": str(notification_type or ""),
    }
    for key, value in (extra or {}).items():
        if value is None or value == "":
            continue
        data[str(key)] = str(value)

    sent = 0
    dead = []

    for i in range(0, len(tokens), FCM_BATCH_SIZE):
        chunk = tokens[i:i + FCM_BATCH_SIZE]

        message = messaging.MulticastMessage(
            tokens=chunk,
            notification=messaging.Notification(
                title=title or "SokoMkononi",
                body=(body or "")[:200],
            ),
            data=data,
            android=messaging.AndroidConfig(priority="high"),
            apns=messaging.APNSConfig(
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(sound="default"),
                ),
            ),
        )

        try:
            response = messaging.send_each_for_multicast(message, app=app)
        except Exception:
            logger.exception("[fcm] send_each_for_multicast failed")
            continue

        for token, result in zip(chunk, response.responses):
            if result.success:
                sent += 1
            elif isinstance(
                result.exception,
                (messaging.UnregisteredError, messaging.SenderIdMismatchError),
            ):
                dead.append(token)
            else:
                logger.warning("[fcm] send failed: %s", result.exception)

    if dead:
        DeviceToken.objects.filter(token__in=dead).update(is_active=False)

    return sent
