"""
Makosa ya malipo yanayojulikana kuwa ya KUDUMU: kujaribu tena hakutasaidia.

Ni subclass ya DRF ValidationError, kwa hiyo API (mfano initiate_purchase_payment
-> HTTP 400) inaendelea kufanya kazi kama kawaida. Webhook inayatambua na
kuyajibu kama IGNORED (si RETRY) ili FimiPay isirudie bila mwisho.
"""
from rest_framework.exceptions import ValidationError


class PermanentPaymentRejection(ValidationError):
    """Malipo yamekataliwa kwa sababu ya kudumu (mfano reference imetumika)."""
