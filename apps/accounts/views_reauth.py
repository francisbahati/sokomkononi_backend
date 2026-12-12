# apps/accounts/views_reauth.py
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .reauth import (
    OTP_TTL,
    ReauthError,
    issue_delete_otp,
    mask_email,
    reauth_requirements,
)


class DeleteAccountOTPView(APIView):
    """
    POST /api/auth/delete-account/request-otp/

    Kwa watumiaji WASIO na nenosiri (Google/Apple): tuma msimbo wa
    tarakimu 6 kwa barua pepe yao. Wenye nenosiri wanatumia nenosiri.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user

        if user.is_staff or user.is_superuser:
            raise ReauthError(
                "Akaunti za Admin haziwezi kufutwa kupitia UI.",
                "admin_not_allowed",
                status.HTTP_403_FORBIDDEN,
            )

        if reauth_requirements(user)["has_password"]:
            raise ReauthError(
                "Akaunti hii ina nenosiri. Tumia nenosiri lako kuthibitisha.",
                "use_password",
            )

        issue_delete_otp(user)
        return Response({
            "sent": True,
            "email": mask_email(user.email),
            "expires_in": int(OTP_TTL.total_seconds()),
        })
