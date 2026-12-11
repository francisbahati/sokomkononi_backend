# apps/deals/serializers.py
import re
from decimal import Decimal

from rest_framework import serializers

from apps.accounts.models import User
from apps.listings.models import Listing

from .models import DealMessage, DealRoom, NegotiationOffer


# ============================================================
# PHONE / EMAIL DETECTION
# ============================================================
_PHONE_PATTERNS = [
    re.compile(r"\b0[4-9]\d{7,8}\b"),
    re.compile(r"\+255\d{7,9}\b"),
    re.compile(r"\b255\d{7,9}\b"),
    re.compile(r"\+254\d{7,9}\b"),
    re.compile(r"\b254\d{7,9}\b"),
    re.compile(r"\+256\d{7,9}\b"),
    re.compile(r"\b256\d{7,9}\b"),
    re.compile(r"\+\d{8,15}\b"),
]

_EMAIL_PATTERN = re.compile(
    r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",
    re.IGNORECASE,
)


def contains_contact_info(text):
    if not text:
        return False
    t = str(text).strip()
    if not t:
        return False
    if _EMAIL_PATTERN.search(t):
        return True
    return any(p.search(t) for p in _PHONE_PATTERNS)


# ============================================================
# LISTING
# ============================================================
class DealListingSerializer(serializers.ModelSerializer):
    category_name = serializers.SerializerMethodField()
    category_slug = serializers.SerializerMethodField()

    class Meta:
        model = Listing
        fields = [
            "id", "title", "description", "price", "location",
            "status", "category_name", "category_slug",
        ]
        read_only_fields = fields

    def get_category_name(self, obj):
        try:
            return obj.category.name if obj.category else ""
        except Exception:
            return ""

    def get_category_slug(self, obj):
        try:
            return obj.category.slug if obj.category else ""
        except Exception:
            return ""


# ============================================================
# USER
# ============================================================
class DealUserSerializer(serializers.ModelSerializer):
    phone = serializers.SerializerMethodField()
    email = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "name", "phone", "email"]
        read_only_fields = fields

    def _is_participant(self):
        request = self.context.get("request")
        deal_room = self.context.get("deal_room")
        if not request or not request.user.is_authenticated:
            return False
        if not deal_room:
            return False
        return request.user.id in [deal_room.buyer_id, deal_room.seller_id]

    def _is_self_or_staff(self, obj):
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return False
        return request.user.id == obj.id or request.user.is_staff

    def _prefs(self, obj):
        try:
            return obj.preferences
        except Exception:
            return None

    def get_phone(self, obj):
        if self._is_self_or_staff(obj):
            return getattr(obj, "phone", None)
        if not self._is_participant():
            return None
        prefs = self._prefs(obj)
        if prefs is not None and not prefs.show_phone:
            return None
        return getattr(obj, "phone", None)

    def get_email(self, obj):
        if self._is_self_or_staff(obj):
            return getattr(obj, "email", None)
        if not self._is_participant():
            return None
        prefs = self._prefs(obj)
        if prefs is not None and not prefs.show_email:
            return None
        return getattr(obj, "email", None)


# ============================================================
# OFFERS
# ============================================================
class NegotiationOfferSerializer(serializers.ModelSerializer):
    offered_by_name = serializers.CharField(
        source="offered_by.name", read_only=True,
    )
    offered_by_role = serializers.SerializerMethodField()
    responded_to_id = serializers.IntegerField(
        source="responded_to.id", read_only=True,
    )

    class Meta:
        model = NegotiationOffer
        fields = [
            "id", "deal_room", "offered_by", "offered_by_name",
            "offered_by_role", "amount", "message", "status",
            "responded_to_id", "created_at", "updated_at",
        ]
        read_only_fields = [
            "id", "deal_room", "offered_by", "offered_by_name",
            "offered_by_role", "status", "responded_to_id",
            "created_at", "updated_at",
        ]

    def get_offered_by_role(self, obj):
        room = self.context.get("deal_room")
        if room is None:
            room = obj.deal_room
        if obj.offered_by_id == room.buyer_id:
            return "BUYER"
        if obj.offered_by_id == room.seller_id:
            return "SELLER"
        return None


class NegotiationOfferCreateSerializer(serializers.Serializer):
    amount = serializers.DecimalField(
        max_digits=15, decimal_places=2, min_value=Decimal("0.01"),
    )
    message = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=True,
    )
    responded_to = serializers.IntegerField(required=False, allow_null=True)

    def validate_amount(self, value):
        if value <= Decimal("0"):
            raise serializers.ValidationError(
                "Kiasi cha offer lazima kiwe zaidi ya sifuri."
            )
        return value

    def validate_message(self, value):
        value = (value or "").strip()
        if not value:
            return value
        deal_room = self.context.get("deal_room")
        request = self.context.get("request")
        if not deal_room or not request or not request.user.is_authenticated:
            return value
        return value

    def validate(self, attrs):
        deal_room = self.context.get("deal_room")
        request = self.context.get("request")
        if not deal_room:
            raise serializers.ValidationError("Deal Room haijapatikana.")
        if not request or not request.user.is_authenticated:
            raise serializers.ValidationError(
                "Ni lazima uwe umeingia kwenye akaunti."
            )
        # ── room iliyosimamishwa haipokei offers ──
        if deal_room.admin_locked:
            raise serializers.ValidationError(
                "Deal Room hii imesimamishwa na admin — haiwezi kupokea "
                "offers mpya kwa sasa."
            )
        if deal_room.status not in [
            DealRoom.Status.OPEN, DealRoom.Status.NEGOTIATING,
        ]:
            raise serializers.ValidationError(
                "Deal Room hii haipokei offers mpya."
            )
        if request.user.id not in [deal_room.buyer_id, deal_room.seller_id]:
            raise serializers.ValidationError(
                "Huruhusiwi kutuma offer kwenye Deal Room hii."
            )
        responded_to_id = attrs.get("responded_to")
        if responded_to_id:
            try:
                offer = NegotiationOffer.objects.get(
                    pk=responded_to_id, deal_room=deal_room,
                )
            except NegotiationOffer.DoesNotExist:
                raise serializers.ValidationError({
                    "responded_to": "Offer uliyochagua haipo kwenye Deal Room hii."
                })
            if offer.offered_by_id == request.user.id:
                raise serializers.ValidationError({
                    "responded_to": "Huwezi kujibu offer yako mwenyewe."
                })
            if offer.status in [
                NegotiationOffer.Status.ACCEPTED,
                NegotiationOffer.Status.REJECTED,
                NegotiationOffer.Status.CANCELLED,
            ]:
                raise serializers.ValidationError({
                    "responded_to": "Offer hii haiwezi kujibiwa tena."
                })
        return attrs


# ============================================================
# MESSAGES
# ============================================================
class DealMessageSerializer(serializers.ModelSerializer):
    """
    Ujumbe wa chat ndani ya Deal Room (hauhusiani na Messaging app).

    `kind` inarudishwa ili frontend ijue kama ni ujumbe wa mtumiaji
    au wa admin. Ujumbe uliofichwa (`is_hidden`) haufiki kwa watumiaji:
    views/serializers zinazowahudumia zinachuja `is_hidden=False`.
    (Admin anaona zote kupitia `AdminDealMessageSerializer`.)
    """
    sender_id = serializers.IntegerField(source="sender.id", read_only=True)
    sender_name = serializers.SerializerMethodField()
    kind = serializers.CharField(read_only=True)
    is_read = serializers.SerializerMethodField()
    attachment_url = serializers.SerializerMethodField()
    system_code = serializers.CharField(read_only=True)
    system_data = serializers.JSONField(read_only=True)

    class Meta:
        model = DealMessage
        fields = [
            "id", "sender_id", "sender_name", "text",
            "kind", "created_at", "read_at", "is_read",
            "attachment_url", "system_code", "system_data",
        ]
        read_only_fields = fields

    def get_attachment_url(self, obj):
        if not obj.attachment:
            return None
        request = self.context.get("request")
        try:
            return (
                request.build_absolute_uri(obj.attachment.url)
                if request else obj.attachment.url
            )
        except Exception:
            return None

    def get_sender_name(self, obj):
        return getattr(obj.sender, "name", "")

    def get_is_read(self, obj):
        return obj.read_at is not None


class DealMessageCreateSerializer(serializers.Serializer):
    text = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=True,
        max_length=2000,
    )
    attachment = serializers.ImageField(required=False, allow_null=True)

    def validate_attachment(self, value):
        if value and value.size > 8 * 1024 * 1024:
            raise serializers.ValidationError(
                "Picha ni kubwa mno (kiwango ni MB 8)."
            )
        return value

    def validate(self, attrs):
        attrs["text"] = (attrs.get("text") or "").strip()
        if not attrs["text"] and not attrs.get("attachment"):
            raise serializers.ValidationError(
                "Andika ujumbe au ambatanisha picha."
            )
        deal_room = self.context.get("deal_room")
        request = self.context.get("request")
        if not deal_room:
            raise serializers.ValidationError("Deal Room haijapatikana.")
        if not request or not request.user.is_authenticated:
            raise serializers.ValidationError(
                "Ni lazima uwe umeingia kwenye akaunti."
            )
        if deal_room.admin_locked:
            raise serializers.ValidationError(
                "Deal Room hii imesimamishwa na admin — huwezi kutuma "
                "ujumbe kwa sasa."
            )
        if request.user.id not in [deal_room.buyer_id, deal_room.seller_id]:
            raise serializers.ValidationError(
                "Huruhusiwi kutuma ujumbe kwenye Deal Room hii."
            )
        return attrs


# ============================================================
# DEAL ROOM LIST
# ============================================================
class DealRoomListSerializer(serializers.ModelSerializer):
    listing = DealListingSerializer(read_only=True)
    buyer = DealUserSerializer(read_only=True)
    seller = DealUserSerializer(read_only=True)

    listing_title = serializers.CharField(source="listing.title", read_only=True)
    listing_price = serializers.DecimalField(
        source="listing.price", max_digits=15, decimal_places=2, read_only=True,
    )
    category = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()
    latest_offer = serializers.SerializerMethodField()

    transaction_id = serializers.SerializerMethodField()

    reservation_fee = serializers.SerializerMethodField()
    reservation_hours = serializers.SerializerMethodField()
    reservation_method = serializers.SerializerMethodField()
    reservation_paid_at = serializers.SerializerMethodField()
    reservation_expires_at = serializers.SerializerMethodField()
    # FIX (B10): free mode — deposit_amount == 0. Frontend (DealRoomViewer,
    # DealBanners) inatumia hii badala ya reservationPaidAt.
    fee_waived = serializers.SerializerMethodField()

    can_see_contact = serializers.SerializerMethodField()
    inspection_started_at = serializers.SerializerMethodField()
    inspection_expires_at = serializers.SerializerMethodField()
    inspection_status = serializers.SerializerMethodField()

    admin_locked = serializers.BooleanField(read_only=True)
    locked_reason = serializers.CharField(read_only=True)
    cancelled_by_admin = serializers.BooleanField(read_only=True)
    adminLocked = serializers.BooleanField(source="admin_locked", read_only=True)
    lockedReason = serializers.CharField(source="locked_reason", read_only=True)
    cancelledByAdmin = serializers.BooleanField(
        source="cancelled_by_admin", read_only=True,
    )

    class Meta:
        model = DealRoom
        fields = [
            "id", "listing", "listing_title", "listing_price",
            "category", "location",
            "buyer", "seller",
            "status", "agreed_price", "agreed_at", "latest_offer",
            "reopened_at", "reopened_count",
            "transaction_id",
            "reservation_fee", "reservation_hours",
            "reservation_method", "reservation_paid_at",
            "reservation_expires_at", "fee_waived",
            "can_see_contact",
            "inspection_started_at", "inspection_expires_at",
            "inspection_status",
            "admin_locked", "locked_reason", "cancelled_by_admin",
            "adminLocked", "lockedReason", "cancelledByAdmin",
            "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_transaction_id(self, obj):
        try:
            txn = obj.transaction
            return txn.id if txn else None
        except Exception:
            return None

    def get_reservation_fee(self, obj):
        try:
            r = obj.transaction.reservation
            return str(r.deposit_amount) if r else None
        except Exception:
            return None

    def get_reservation_hours(self, obj):
        try:
            r = obj.transaction.reservation
            return getattr(r, "duration_hours", None) if r else None
        except Exception:
            return None

    def get_reservation_method(self, obj):
        try:
            r = obj.transaction.reservation
            return getattr(r, "payment_method", None) if r else None
        except Exception:
            return None

    def get_reservation_paid_at(self, obj):
        # FIX (B10): free mode (deposit_amount=0) haipaswi kuonekana
        # "imelipwa". DealRoomViewer (admin) inatumia hii kwa
        # hasReservation — free haipaswi kuhesabiwa kama malipo.
        try:
            r = obj.transaction.reservation
            if not r:
                return None
            if r.deposit_amount == 0:
                return None
            return getattr(r, "paid_at", None)
        except Exception:
            return None

    def get_reservation_expires_at(self, obj):
        try:
            r = obj.transaction.reservation
            return getattr(r, "expires_at", None) if r else None
        except Exception:
            return None

    def get_fee_waived(self, obj):
        # FIX (B10): free mode — deposit_amount == 0.
        try:
            r = obj.transaction.reservation
            return bool(r and r.deposit_amount == 0)
        except Exception:
            return False

    def get_can_see_contact(self, obj):
        return True

    def get_inspection_started_at(self, obj):
        try:
            i = obj.transaction.inspection_period
            return getattr(i, "starts_at", None) if i else None
        except Exception:
            return None

    def get_inspection_expires_at(self, obj):
        try:
            i = obj.transaction.inspection_period
            return getattr(i, "expires_at", None) if i else None
        except Exception:
            return None

    def get_inspection_status(self, obj):
        try:
            i = obj.transaction.inspection_period
            return getattr(i, "status", None) if i else None
        except Exception:
            return None

    def get_category(self, obj):
        try:
            return obj.listing.category.name if obj.listing and obj.listing.category else ""
        except Exception:
            return ""

    def get_location(self, obj):
        try:
            return obj.listing.location if obj.listing else ""
        except Exception:
            return ""

    def get_latest_offer(self, obj):
        try:
            offers = list(obj.offers.all())
        except Exception:
            return None
        if not offers:
            return None
        offers.sort(key=lambda o: o.created_at, reverse=True)
        return NegotiationOfferSerializer(
            offers[0], context={**self.context, "deal_room": obj},
        ).data


# ============================================================
# DEAL ROOM DETAIL
# ============================================================
class DealRoomDetailSerializer(serializers.ModelSerializer):
    listing = DealListingSerializer(read_only=True)
    buyer = DealUserSerializer(read_only=True)
    seller = DealUserSerializer(read_only=True)
    offers = NegotiationOfferSerializer(many=True, read_only=True)
    messages = serializers.SerializerMethodField()
    offer_count = serializers.SerializerMethodField()
    latest_offer = serializers.SerializerMethodField()
    deal_room_id = serializers.IntegerField(source="id", read_only=True)
    transaction_id = serializers.SerializerMethodField()
    payment_state = serializers.SerializerMethodField()
    payment_proof = serializers.SerializerMethodField()
    reservation_fee = serializers.SerializerMethodField()
    reservation_hours = serializers.SerializerMethodField()
    reservation_method = serializers.SerializerMethodField()
    reservation_expires_at = serializers.SerializerMethodField()
    # FIX (B10): free mode — deposit_amount == 0.
    fee_waived = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()

    can_see_contact = serializers.SerializerMethodField()
    inspection_started_at = serializers.SerializerMethodField()
    inspection_expires_at = serializers.SerializerMethodField()
    inspection_status = serializers.SerializerMethodField()

    admin_locked = serializers.BooleanField(read_only=True)
    locked_reason = serializers.CharField(read_only=True)
    cancelled_by_admin = serializers.BooleanField(read_only=True)
    adminLocked = serializers.BooleanField(source="admin_locked", read_only=True)
    lockedReason = serializers.CharField(source="locked_reason", read_only=True)
    cancelledByAdmin = serializers.BooleanField(
        source="cancelled_by_admin", read_only=True,
    )

    class Meta:
        model = DealRoom
        fields = [
            "id", "deal_room_id",
            "listing", "buyer", "seller",
            "category", "location",
            "status", "agreed_price", "agreed_at",
            "reopened_at", "reopened_count",
            "offers", "messages", "offer_count", "latest_offer",
            "transaction_id", "payment_proof", "payment_state",
            "reservation_fee", "reservation_hours",
            "reservation_method", "reservation_expires_at",
            "fee_waived",
            "can_see_contact",
            "inspection_started_at", "inspection_expires_at",
            "inspection_status",
            "admin_locked", "locked_reason", "cancelled_by_admin",
            "adminLocked", "lockedReason", "cancelledByAdmin",
            "created_at", "updated_at",
        ]
        read_only_fields = fields

    def _txn(self, obj):
        return getattr(obj, "transaction", None)

    def _reservation(self, obj):
        txn = self._txn(obj)
        return getattr(txn, "reservation", None) if txn else None

    def _inspection(self, obj):
        txn = self._txn(obj)
        return getattr(txn, "inspection_period", None) if txn else None

    def get_category(self, obj):
        try:
            return obj.listing.category.name if obj.listing and obj.listing.category else ""
        except Exception:
            return ""

    def get_location(self, obj):
        try:
            return obj.listing.location if obj.listing else ""
        except Exception:
            return ""

    def get_transaction_id(self, obj):
        txn = self._txn(obj)
        return txn.id if txn else None

    def get_payment_state(self, obj):
        from apps.transactions.services.payment_rules import (
            compute_payment_state,
        )
        return compute_payment_state(self._txn(obj), obj)

    def get_payment_proof(self, obj):
        txn = self._txn(obj)
        if not txn:
            return None
        proof = getattr(txn, "final_payment_proof", None)
        if not proof:
            return None
        request = self.context.get("request")
        try:
            url = request.build_absolute_uri(proof.url) if request else proof.url
        except Exception:
            url = None
        return {
            "url": url,
            "data_url": url,
            "method": "",
            "reference": txn.final_payment_reference or "",
            "submitted_at": txn.final_payment_uploaded_at,
            "uploaded_at": txn.final_payment_uploaded_at,
            "confirmed": txn.seller_confirmed_payment,
            "confirmed_at": txn.seller_confirmed_at,
        }

    def get_reservation_fee(self, obj):
        r = self._reservation(obj)
        try:
            return str(r.deposit_amount) if r else None
        except Exception:
            return None

    def get_reservation_hours(self, obj):
        r = self._reservation(obj)
        return getattr(r, "duration_hours", None) if r else None

    def get_reservation_method(self, obj):
        r = self._reservation(obj)
        return getattr(r, "payment_method", None) if r else None

    def get_reservation_expires_at(self, obj):
        r = self._reservation(obj)
        return getattr(r, "expires_at", None) if r else None

    def get_fee_waived(self, obj):
        # FIX (B10): free mode — deposit_amount == 0.
        r = self._reservation(obj)
        return bool(r and r.deposit_amount == 0)

    def get_can_see_contact(self, obj):
        return True

    def get_inspection_started_at(self, obj):
        i = self._inspection(obj)
        return getattr(i, "starts_at", None) if i else None

    def get_inspection_expires_at(self, obj):
        i = self._inspection(obj)
        return getattr(i, "expires_at", None) if i else None

    def get_inspection_status(self, obj):
        i = self._inspection(obj)
        return getattr(i, "status", None) if i else None

    def get_messages(self, obj):
        """
        Mtumiaji anaona ujumbe wake + wa mwenzake + wa admin.
        Ujumbe uliofichwa (is_hidden=True) HAUONEKANI kwa mtumiaji —
        unabaki kama ushahidi kwa admin tu.
        """
        qs = (
            obj.messages
            .filter(is_hidden=False)
            .select_related("sender")
            .order_by("created_at")
        )
        return DealMessageSerializer(
            qs, many=True, context=self.context
        ).data

    def get_offer_count(self, obj):
        try:
            return len(obj.offers.all())
        except Exception:
            return 0

    def get_latest_offer(self, obj):
        try:
            offers = list(obj.offers.all())
        except Exception:
            return None
        if not offers:
            return None
        offers.sort(key=lambda o: o.created_at, reverse=True)
        return NegotiationOfferSerializer(
            offers[0], context={**self.context, "deal_room": obj},
        ).data


# ============================================================
# DEAL ROOM CREATE
# ============================================================
class DealRoomCreateSerializer(serializers.Serializer):
    listing_id = serializers.IntegerField(required=True)

    def validate_listing_id(self, value):
        try:
            listing = (
                Listing.objects
                .select_related("seller", "category")
                .get(pk=value)
            )
        except Listing.DoesNotExist:
            raise serializers.ValidationError("Tangazo halijapatikana.")

        if listing.status != Listing.Status.LIVE:
            raise serializers.ValidationError(
                "Deal Room inaweza kuanzishwa kwa tangazo lililo AVAILABLE pekee."
            )

        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            raise serializers.ValidationError(
                "Ni lazima uwe umeingia kwenye akaunti."
            )
        if listing.seller_id == request.user.id:
            raise serializers.ValidationError(
                "Huwezi kuanzisha Deal Room kwenye tangazo lako mwenyewe."
            )

        existing = DealRoom.objects.filter(
            listing=listing, buyer=request.user,
        ).first()
        self._existing_deal_room = existing
        return value

    def create(self, validated_data):
        request = self.context["request"]
        listing = Listing.objects.select_related("seller").get(
            pk=validated_data["listing_id"],
        )
        return DealRoom.objects.create(
            listing=listing,
            seller=listing.seller,
            buyer=request.user,
            status=DealRoom.Status.OPEN,
        )


# ============================================================
# CANCEL
# ============================================================
class DealRoomCancelSerializer(serializers.Serializer):
    reason = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=True, max_length=500,
    )

    def validate_reason(self, value):
        return value.strip()


# ============================================================
# REOPEN
# ============================================================
class DealRoomReopenSerializer(serializers.Serializer):
    """Ujumbe mfupi wa hiari unaoambatana na kufufua mazungumzo."""
    note = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=True, max_length=500,
    )

    def validate_note(self, value):
        return value.strip()

    def validate(self, attrs):
        deal_room = self.context.get("deal_room")
        if deal_room and deal_room.cancelled_by_admin:
            raise serializers.ValidationError(
                "Deal hii ilighairiwa na admin — haiwezi kufufuliwa na "
                "watumiaji. Wasiliana na support."
            )
        return attrs


# ============================================================
# ACCEPT OFFER
# ============================================================
class DealRoomAcceptOfferSerializer(serializers.Serializer):
    offer_id = serializers.IntegerField(required=True)

    def validate_offer_id(self, value):
        deal_room = self.context.get("deal_room")
        if not deal_room:
            raise serializers.ValidationError("Deal Room haijapatikana.")
        if deal_room.admin_locked:
            raise serializers.ValidationError(
                "Deal Room hii imesimamishwa na admin — haiwezi kukubali "
                "offer kwa sasa."
            )
        try:
            offer = NegotiationOffer.objects.get(pk=value, deal_room=deal_room)
        except NegotiationOffer.DoesNotExist:
            raise serializers.ValidationError(
                "Offer haijapatikana kwenye Deal Room hii."
            )
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            raise serializers.ValidationError(
                "Ni lazima uwe umeingia kwenye akaunti."
            )
        if request.user.id not in [deal_room.buyer_id, deal_room.seller_id]:
            raise serializers.ValidationError(
                "Huruhusiwi kukubali offer kwenye Deal Room hii."
            )
        if offer.offered_by_id == request.user.id:
            raise serializers.ValidationError(
                "Huwezi kukubali offer yako mwenyewe."
            )
        if offer.status != NegotiationOffer.Status.PENDING:
            raise serializers.ValidationError(
                "Offer hii haiwezi kukubaliwa kwa sababu hali yake si PENDING."
            )
        if deal_room.status not in [
            DealRoom.Status.OPEN, DealRoom.Status.NEGOTIATING,
        ]:
            raise serializers.ValidationError(
                "Deal Room hii haiwezi kukubali offer."
            )
        return value