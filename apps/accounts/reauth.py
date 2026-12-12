# apps/accounts/reauth.py
"""
Re-authentication kwa vitendo nyeti (kufuta akaunti n.k.).

Sheria:
  1. Mtumiaji mwenye nenosiri (user.has_usable_password()) -> `password`.
  2. Mtumiaji asiye na nenosiri (alijisajili kwa Google/Apple) ->
     `otp`: msimbo wa tarakimu 6 uliotumwa kwenye barua pepe yake
     (`DeleteAccountOTPView`).
  3. Kama 2FA imewashwa -> pia `code` (TOTP au recovery code).

Majaribio yaliyoshindwa yanahesabiwa kwa bucket ile ile ya 2FA
(`totp.register_failure`): baada ya MAX_FAILS mtumiaji anazuiwa
dakika 10.

Matumizi kwenye view ya kufuta akaunti (juu kabisa ya post()):

    from .reauth import require_reauth
    require_reauth(request.user, request.data)
"""
import hashlib
import hmac
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException

from .models import OTPVerification
from .totp import (
    clear_failures,
    is_locked,
    register_failure,
    verify_recovery_code,
    verify_totp,
)

OTP_TYPE = OTPVerification.VerificationType.DELETE_ACCOUNT_EMAIL
OTP_TTL = timedelta(minutes=10)
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_SECONDS = 60

LOCKED_MSG = "Majaribio mengi yameshindwa. Subiri dakika 10 kisha ujaribu tena."


class ReauthError(APIException):
    """Jibu: {"detail": "...", "code": "..."} — web/mobile zinasoma `code`."""
    status_code = 400
    default_code = "reauth_failed"

    def __init__(self, detail, code, status_code=400):
        super().__init__(detail={"detail": detail, "code": code})
        self.status_code = status_code


def reauth_requirements(user):
    totp = getattr(user, "totp", None)
    return {
        "has_password": user.has_usable_password(),
        "two_factor_enabled": bool(totp and totp.enabled),
    }


def mask_email(email):
    if not email or "@" not in email:
        return ""
    name, _, domain = email.partition("@")
    return f"{name[:2]}***@{domain}"


def _hash(otp):
    return hashlib.sha256(otp.encode("utf-8")).hexdigest()


def issue_delete_otp(user):
    """Tengeneza na utume OTP ya kufuta akaunti kwa barua pepe ya mtumiaji."""
    if not user.email:
        raise ReauthError("Akaunti hii haina barua pepe.", "no_email")

    now = timezone.now()
    last = (
        OTPVerification.objects
        .filter(identifier=user.email, verification_type=OTP_TYPE)
        .order_by("-created_at")
        .first()
    )
    if last and (now - last.created_at).total_seconds() < OTP_RESEND_SECONDS:
        raise ReauthError(
            "Subiri dakika moja kabla ya kuomba msimbo mpya.",
            "otp_too_soon",
            429,
        )

    # Futa uhalali wa msimbo wowote wa zamani ambao haujatumika
    OTPVerification.objects.filter(
        identifier=user.email, verification_type=OTP_TYPE, is_used=False,
    ).update(is_used=True)

    otp = f"{secrets.randbelow(1_000_000):06d}"
    OTPVerification.objects.create(
        identifier=user.email,
        verification_type=OTP_TYPE,
        otp_code=_hash(otp),
        expires_at=now + OTP_TTL,
    )

    from .email_service import send_otp_email

    result = send_otp_email(user=user, otp=otp, purpose="delete_account")
    if not result.ok:
        raise ReauthError(
            "Imeshindwa kutuma barua pepe. Jaribu tena.", "email_failed", 503,
        )


def _verify_delete_otp(user, otp):
    otp = str(otp or "").strip()
    with transaction.atomic():
        rec = (
            OTPVerification.objects
            .select_for_update()
            .filter(
                identifier=user.email,
                verification_type=OTP_TYPE,
                is_used=False,
            )
            .order_by("-created_at")
            .first()
        )
        if not rec or rec.is_expired or rec.attempts >= OTP_MAX_ATTEMPTS:
            return False
        rec.attempts += 1
        ok = (
            otp.isdigit()
            and len(otp) == 6
            and hmac.compare_digest(rec.otp_code, _hash(otp))
        )
        if ok:
            rec.is_used = True
            rec.verified_at = timezone.now()
            rec.save(update_fields=["attempts", "is_used", "verified_at"])
        else:
            rec.save(update_fields=["attempts"])
        return ok


def require_reauth(user, data):
    """
    Thibitisha mtumiaji kabla ya kitendo nyeti. Inatupa `ReauthError`
    ikishindwa; haina cha kurudisha ikifaulu.
    """
    if is_locked(user):
        raise ReauthError(LOCKED_MSG, "locked", 429)

    req = reauth_requirements(user)
    password = data.get("password") or ""
    otp = str(data.get("otp") or "").strip()
    code = str(data.get("code") or "").strip()

    # 1) Hakikisha kila kinachohitajika kimetumwa (kabla ya kutumia chochote)
    if req["has_password"]:
        if not password:
            raise ReauthError("Nenosiri linahitajika.", "password_required")
    elif not otp:
        raise ReauthError(
            "Msimbo wa barua pepe unahitajika.", "otp_required",
        )
    if req["two_factor_enabled"] and not code:
        raise ReauthError("Msimbo wa 2FA unahitajika.", "two_factor_required")

    # 2) Nenosiri
    if req["has_password"] and not user.check_password(password):
        register_failure(user)
        raise ReauthError("Nenosiri si sahihi.", "invalid_password")

    # 3) 2FA (kabla ya OTP, ili OTP isitumike bure ikiwa code ni mbaya)
    if req["two_factor_enabled"]:
        if not (verify_totp(user, code) or verify_recovery_code(user, code)):
            register_failure(user)
            raise ReauthError("Msimbo wa 2FA si sahihi.", "invalid_2fa_code")

    # 4) OTP ya barua pepe (kwa wasio na nenosiri)
    if not req["has_password"] and not _verify_delete_otp(user, otp):
        register_failure(user)
        raise ReauthError(
            "Msimbo si sahihi au umeisha muda.", "invalid_otp",
        )

    clear_failures(user)
