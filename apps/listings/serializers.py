from decimal import Decimal

from django.db.models import Q
from rest_framework import serializers

from apps.categories.models import Category

from .models import (
    BusinessDetails,
    EquipmentDetails,
    LandDetails,
    Listing,
    ListingFee,
    ListingImage,
    PropertyDetails,
    VehicleDetails,
)
from .serializers_location import CoordField
from .services.listing_fee import calculate_listing_fee


# ============================================================================
# RESERVATION COUNT & TIME
# ============================================================================
def _reserved_times(obj):
    cached = getattr(obj, "reserved_times_annot", None)
    if cached is not None:
        return cached

    from apps.transactions.models import Reservation

    return (
        Reservation.objects
        .filter(transaction__listing_id=obj.pk)
        .filter(
            Q(payment_status__in=[
                Reservation.PaymentStatus.PAID,
                Reservation.PaymentStatus.REFUNDED,
            ])
            | Q(status__in=[
                Reservation.Status.ACTIVE,
                Reservation.Status.EXPIRED,
                Reservation.Status.COMPLETED,
            ])
        )
        .count()
    )

def _get_time_left(obj):
    """Hesabu sekunde zilizobaki kwa reservation active."""
    if obj.status != "RESERVED":
        return None

    from apps.transactions.models import Reservation
    from django.utils import timezone

    reservation = Reservation.objects.filter(
        transaction__listing_id=obj.pk,
        status=Reservation.Status.ACTIVE,
    ).order_by("-created_at").first()

    if not reservation or not reservation.expires_at:
        return None

    now = timezone.now()
    if reservation.expires_at > now:
        delta = reservation.expires_at - now
        return int(delta.total_seconds())
    return 0


# ============================================================================
# LISTING IMAGE
# ============================================================================
class ListingImageSerializer(serializers.ModelSerializer):
    image_url = serializers.SerializerMethodField()
    thumb = serializers.SerializerMethodField()
    card = serializers.SerializerMethodField()
    detail = serializers.SerializerMethodField()
    large = serializers.SerializerMethodField()

    class Meta:
        model = ListingImage
        fields = [
            "id", "image", "image_url",
            "thumb", "card", "detail", "large",
            "is_primary", "ordering", "created_at",
        ]
        read_only_fields = [
            "id", "image", "image_url",
            "thumb", "card", "detail", "large",
            "created_at",
        ]

    def _abs(self, url):
        if not url:
            return None
        request = self.context.get("request")
        try:
            return request.build_absolute_uri(url) if request else url
        except Exception:
            return url

    def _url(self, field):
        if not field:
            return None
        try:
            return self._abs(field.url)
        except Exception:
            return None

    def get_image_url(self, obj):
        return self._url(obj.detail) or self._url(obj.image)
    def get_thumb(self, obj):  return self._url(obj.thumb)
    def get_card(self, obj):   return self._url(obj.card)
    def get_detail(self, obj): return self._url(obj.detail)
    def get_large(self, obj):  return self._url(obj.large)

    def validate_ordering(self, value):
        if value < 0:
            raise serializers.ValidationError(
                "Mpangilio hauwezi kuwa chini ya sifuri."
            )
        return value


class ListingCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "name", "slug"]


# ============================================================================
# HELPER — seller contact visibility
# ============================================================================
def _seller_contact_visible(request, seller, field_name):
    if not seller:
        return False

    if request and request.user.is_authenticated:
        if request.user.id == seller.id or request.user.is_staff:
            return True

    # Faragha kwa chaguo-msingi: kama muuzaji hana preferences (au zimeshindwa
    # kusomwa), usionyeshe simu/email hadharani. Awali ilirudisha True na
    # kufichua mawasiliano ya kila muuzaji asiye na preferences.
    try:
        prefs = seller.preferences
    except Exception:
        return False
    if field_name == "phone":
        return bool(getattr(prefs, "show_phone", False))
    if field_name == "email":
        return bool(getattr(prefs, "show_email", False))
    return False


PRIVATE_LISTING_FIELDS = (
    "approved_by", "rejected_by", "rejected_at", "rejection_reason",
    "payment_status", "payment_label", "fee_status", "fee_amount", "is_paid",
)


def _hide_private_fields(data, request, obj):
    """Taarifa za malipo na moderation ni za mmiliki na admin tu."""
    user = getattr(request, "user", None)
    if user and user.is_authenticated and (
        user.id == obj.seller_id or user.is_staff
    ):
        return data
    for field in PRIVATE_LISTING_FIELDS:
        if field in data:
            data[field] = None
    return data


def _pick_primary_image(obj):
    """
    Chagua picha kuu kutoka `obj.images` iliyo-prefetch-iwa (hakuna query
    ya ziada kwa kila listing). `.filter()/.order_by()` kwenye prefetched
    manager ingerudia DB kila mara (N+1).
    """
    images = list(obj.images.all())
    if not images:
        return None
    for img in images:
        if img.is_primary:
            return img
    return sorted(
        images, key=lambda i: (i.ordering, i.created_at),
    )[0]


# ============================================================================
# LISTING LIST
# ============================================================================
class ListingListSerializer(serializers.ModelSerializer):
    seller_id = serializers.IntegerField(read_only=True)
    seller_name = serializers.CharField(source="seller.name", read_only=True)
    seller_phone = serializers.SerializerMethodField()
    seller_email = serializers.SerializerMethodField()

    category = serializers.SlugRelatedField(
        slug_field="slug",
        read_only=True,
    )
    category_id = serializers.IntegerField(
        source="category.id", read_only=True,
    )
    category_name = serializers.CharField(
        source="category.name", read_only=True,
    )

    primary_image = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    payment_label = serializers.SerializerMethodField()
    fee_amount = serializers.SerializerMethodField()
    is_paid = serializers.SerializerMethodField()
    leading_expires_at = serializers.DateTimeField(
        source="leading_until", read_only=True,
    )
    reservation_count = serializers.SerializerMethodField()

    # ✅ MPYA
    time_left_seconds = serializers.SerializerMethodField()

    class Meta:
        model = Listing
        fields = [
            "id",
            "seller_id",
            "title",
            "price",
            "location",
            "latitude",
            "longitude",
            "address_text",
            "attributes",
            "status",
            "status_label",
            "approved_at",
            "payment_status",
            "payment_label",
            "fee_amount",
            "is_paid",
            "leading_expires_at",
            "is_featured",
            "is_boosted",
            "boosted_until",
            # ✅ MPYA — admin pause flags
            "boost_paused_by_admin",
            "leading_paused_by_admin",
            "banner_paused_by_admin",
            "views_count",
            "reservation_count",
            "time_left_seconds",  # ✅ MPYA
            "seller_name",
            "seller_phone",
            "seller_email",
            "category",
            "category_id",
            "category_name",
            "primary_image",
            "created_at",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        return _hide_private_fields(data, self.context.get("request"), instance)

    def get_time_left_seconds(self, obj):
        return _get_time_left(obj)

    def get_reservation_count(self, obj):
        return _reserved_times(obj)

    def get_seller_phone(self, obj):
        request = self.context.get("request")
        if not _seller_contact_visible(request, obj.seller, "phone"):
            return None
        return getattr(obj.seller, "phone", None)

    def get_seller_email(self, obj):
        request = self.context.get("request")
        if not _seller_contact_visible(request, obj.seller, "email"):
            return None
        return getattr(obj.seller, "email", None)

    def get_status_label(self, obj):
        labels = {
            "DRAFT": "Rasimu",
            "PENDING_PAYMENT": "Haijalipwa",
            "PENDING_APPROVAL": "Inasubiri idhini",
            "NEEDS_EDIT": "Inahitaji marekebisho",
            "APPROVED_PENDING_PAYMENT": "Imekubaliwa, inasubiri malipo",
            "PAID_PENDING_APPROVAL": "Imelipwa, inasubiri idhini ya mwisho",
            "LIVE": "Hai",
            "RESERVED": "Imehifadhiwa",
            "SOLD": "Imeuzwa",
            "PAUSED": "Imesimamishwa",
            "REJECTED": "Imekataliwa",
            "EXPIRED": "Imeisha muda",
            "ARCHIVED": "Kumbukumbu",
        }
        return labels.get(obj.status, obj.status)

    def get_payment_status(self, obj):
        fee = getattr(obj, "listing_fee", None)
        return fee.payment_status if fee else "PENDING"

    def get_payment_label(self, obj):
        fee = getattr(obj, "listing_fee", None)
        if fee is None:
            return "Haijalipwa"
        labels = {
            "PENDING": "Haijalipwa",
            "PAID": "Imelipwa",
            "FAILED": "Imeshindikana",
            "REFUNDED": "Imerejeshwa",
        }
        return labels.get(fee.payment_status, fee.payment_status)

    def get_fee_amount(self, obj):
        fee = getattr(obj, "listing_fee", None)
        return str(fee.amount) if fee else None

    def get_is_paid(self, obj):
        fee = getattr(obj, "listing_fee", None)
        if fee is None:
            return False
        return fee.payment_status == "PAID"

    def get_primary_image(self, obj):
        image = _pick_primary_image(obj)
        if not image:
            return None
        for attr in ("card", "detail", "image"):
            f = getattr(image, attr, None)
            if f:
                try:
                    url = f.url
                    request = self.context.get("request")
                    return request.build_absolute_uri(url) if request else url
                except Exception:
                    continue
        return None


# ============================================================================
# PROPERTY / LAND / VEHICLE / BUSINESS / EQUIPMENT DETAILS
# ============================================================================
class PropertyDetailsSerializer(serializers.ModelSerializer):
    class Meta:
        model = PropertyDetails
        fields = [
            "id", "listing", "property_type", "bedrooms", "bathrooms",
            "floors", "area_sqm", "furnished", "has_electricity",
            "has_water", "has_parking", "ownership_document",
        ]
        read_only_fields = ["id", "listing"]


class LandDetailsSerializer(serializers.ModelSerializer):
    class Meta:
        model = LandDetails
        fields = [
            "id", "listing", "land_type", "size", "size_unit",
            "region", "district", "ward", "village_or_street",
            "title_document", "surveyed", "road_access",
            "electricity_nearby", "water_nearby",
        ]
        read_only_fields = ["id", "listing"]


class VehicleDetailsSerializer(serializers.ModelSerializer):
    class Meta:
        model = VehicleDetails
        fields = [
            "id", "listing", "make", "model", "year", "vehicle_type",
            "fuel_type", "transmission", "mileage_km", "engine_capacity_cc",
            "color", "seats", "registration_number",
            "has_logbook", "has_valid_insurance",
        ]
        read_only_fields = ["id", "listing"]


class BusinessDetailsSerializer(serializers.ModelSerializer):
    class Meta:
        model = BusinessDetails
        fields = [
            "id", "listing", "business_type", "years_operating",
            "number_of_employees", "monthly_revenue", "monthly_expenses",
            "has_business_license", "has_tin", "premises_included",
            "stock_included", "reason_for_sale",
        ]
        read_only_fields = ["id", "listing"]


class EquipmentDetailsSerializer(serializers.ModelSerializer):
    class Meta:
        model = EquipmentDetails
        fields = [
            "id", "listing", "equipment_type", "manufacturer", "model",
            "year", "condition", "operating_hours", "fuel_type",
            "engine_capacity", "weight_kg", "serial_number",
            "country_of_origin",
        ]
        read_only_fields = ["id", "listing"]


# ============================================================================
# LISTING DETAIL
# ============================================================================
class ListingDetailSerializer(serializers.ModelSerializer):
    seller_name = serializers.CharField(source="seller.name", read_only=True)
    seller_phone = serializers.SerializerMethodField()
    seller_email = serializers.SerializerMethodField()

    category = serializers.SlugRelatedField(
        slug_field="slug",
        read_only=True,
    )
    category_id = serializers.IntegerField(
        source="category.id", read_only=True,
    )
    category_name = serializers.CharField(
        source="category.name", read_only=True,
    )

    images = ListingImageSerializer(many=True, read_only=True)
    property_details = PropertyDetailsSerializer(read_only=True)
    land_details = LandDetailsSerializer(read_only=True)
    vehicle_details = VehicleDetailsSerializer(read_only=True)
    business_details = BusinessDetailsSerializer(read_only=True)
    equipment_details = EquipmentDetailsSerializer(read_only=True)

    fee_amount = serializers.SerializerMethodField()
    fee_status = serializers.SerializerMethodField()
    is_paid = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    seller = serializers.SerializerMethodField()
    leading_expires_at = serializers.DateTimeField(
        source="leading_until", read_only=True,
    )
    reservation_count = serializers.SerializerMethodField()

    # ✅ MPYA
    time_left_seconds = serializers.SerializerMethodField()

    class Meta:
        model = Listing
        fields = [
            "id",
            "seller",
            "seller_name",
            "seller_phone",
            "seller_email",
            "category",
            "category_id",
            "category_name",
            "title",
            "description",
            "price",
            "location",
            "latitude",
            "longitude",
            "address_text",
            "attributes",
            "fee_amount",
            "fee_status",
            "is_paid",
            "payment_status",
            "leading_expires_at",
            "status",
            "is_featured",
            "is_boosted",
            "boosted_until",
            # ✅ MPYA — admin pause flags
            "boost_paused_by_admin",
            "leading_paused_by_admin",
            "banner_paused_by_admin",
            "views_count",
            "reservation_count",
            "time_left_seconds",  # ✅ MPYA
            "approved_by",
            "approved_at",
            "rejected_by",
            "rejected_at",
            "rejection_reason",
            "images",
            "property_details",
            "land_details",
            "vehicle_details",
            "business_details",
            "equipment_details",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        return _hide_private_fields(data, self.context.get("request"), instance)

    def get_time_left_seconds(self, obj):
        return _get_time_left(obj)

    def get_reservation_count(self, obj):
        return _reserved_times(obj)

    def get_seller_phone(self, obj):
        request = self.context.get("request")
        if not _seller_contact_visible(request, obj.seller, "phone"):
            return None
        return getattr(obj.seller, "phone", None)

    def get_seller_email(self, obj):
        request = self.context.get("request")
        if not _seller_contact_visible(request, obj.seller, "email"):
            return None
        return getattr(obj.seller, "email", None)

    def get_fee_amount(self, obj):
        try:
            fee = getattr(obj, "listing_fee", None)
            if fee is None:
                cat = obj.category if obj.category_id else None
                slug = getattr(cat, "slug", None)
                result = calculate_listing_fee(
                    obj.price, category_slug=slug, category=cat,
                )
                return str(result["fee_amount"])
            return str(fee.amount)
        except Exception:
            return None

    def get_fee_status(self, obj):
        fee = getattr(obj, "listing_fee", None)
        return fee.payment_status if fee else "PENDING"

    def get_is_paid(self, obj):
        fee = getattr(obj, "listing_fee", None)
        return bool(fee and fee.payment_status == "PAID")

    def get_payment_status(self, obj):
        fee = getattr(obj, "listing_fee", None)
        return fee.payment_status if fee else "PENDING"

    def get_seller(self, obj):
        s = getattr(obj, "seller", None)
        if not s:
            return None
        return {"id": s.id, "name": getattr(s, "name", "") or ""}


# ============================================================================
# LISTING WRITE
# ============================================================================
class ListingWriteSerializer(serializers.ModelSerializer):
    category = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.filter(is_active=True),
        required=True,
        write_only=True,
    )

    latitude = CoordField(min_value=Decimal("-90"), max_value=Decimal("90"))
    longitude = CoordField(min_value=Decimal("-180"), max_value=Decimal("180"))

    class Meta:
        model = Listing
        fields = [
            "category", "title", "description", "price", "location",
            "latitude", "longitude", "address_text", "attributes",
        ]

    def to_internal_value(self, data):
        try:
            normalized = data.copy()
        except AttributeError:
            normalized = dict(data)

        if "category_id" in normalized and "category" not in normalized:
            normalized["category"] = normalized["category_id"]

        normalized.pop("category_id", None)

        return super().to_internal_value(normalized)

    def validate_title(self, value):
        value = value.strip()
        if len(value) < 5:
            raise serializers.ValidationError(
                "Jina la tangazo lazima liwe na angalau herufi 5."
            )
        return value

    def validate_description(self, value):
        value = value.strip()
        if len(value) < 20:
            raise serializers.ValidationError(
                "Maelezo ya tangazo lazima yawe na angalau herufi 20."
            )
        return value

    def validate_price(self, value):
        if value < 0:
            raise serializers.ValidationError(
                "Bei haiwezi kuwa chini ya sifuri."
            )
        return value

    def validate_location(self, value):
        value = value.strip()
        if len(value) < 2:
            raise serializers.ValidationError(
                "Tafadhali weka eneo sahihi."
            )
        return value

    def validate_attributes(self, value):
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError(
                "Attributes lazima iwe JSON object."
            )
        return value


# ============================================================================
# LISTING FEE
# ============================================================================
class ListingFeeSerializer(serializers.ModelSerializer):
    listing_id = serializers.IntegerField(source="listing.id", read_only=True)
    currency = serializers.SerializerMethodField()
    is_disabled = serializers.SerializerMethodField()
    amount_display = serializers.SerializerMethodField()
    pay_endpoint = serializers.SerializerMethodField()
    fee_amount = serializers.DecimalField(
        source="amount",
        max_digits=15,
        decimal_places=2,
        read_only=True,
    )
    listing_title = serializers.CharField(source="listing.title", read_only=True)
    listing_price = serializers.DecimalField(
        source="listing.price",
        max_digits=15,
        decimal_places=2,
        read_only=True,
    )
    fee_percentage = serializers.SerializerMethodField()

    class Meta:
        model = ListingFee
        fields = [
            "id", "listing_id", "listing_title", "listing_price",
            "fee_percentage", "amount", "fee_amount", "amount_display",
            "currency", "is_disabled", "pay_endpoint",
            "payment_status", "payment_reference", "paid_at",
            "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_fee_percentage(self, obj):
        return obj.percentage

    def get_currency(self, obj):
        return "TZS"

    def get_amount_display(self, obj):
        try:
            return f"TZS {obj.amount:,.0f}"
        except Exception:
            return f"TZS {obj.amount}"

    def get_pay_endpoint(self, obj):
        return f"/api/listings/{obj.listing_id}/fee/pay/"

    def get_is_disabled(self, obj):
        return False


# ============================================================================
# LISTING FEE PAYMENT
# ============================================================================
class ListingFeePaymentSerializer(serializers.Serializer):
    payment_reference = serializers.CharField(
        max_length=150,
        required=True,
        help_text="Namba ya kumbukumbu ya malipo.",
    )

    def validate_payment_reference(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError(
                "Payment reference inahitajika."
            )
        return value


# ============================================================================
# LISTING MODERATION — REJECTION
# ============================================================================
class ListingRejectionSerializer(serializers.Serializer):
    rejection_reason = serializers.CharField(
        required=True,
        allow_blank=False,
        trim_whitespace=True,
    )

    def validate_rejection_reason(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError(
                "Sababu ya kukataa tangazo inahitajika."
            )
        if len(value) < 5:
            raise serializers.ValidationError(
                "Sababu ya kukataa lazima iwe na angalau herufi 5."
            )
        return value


# ============================================================================
# ADMIN PENDING LISTING
# ============================================================================
class AdminPendingListingSerializer(serializers.ModelSerializer):
    seller_name = serializers.CharField(source="seller.name", read_only=True)
    seller_email = serializers.CharField(source="seller.email", read_only=True)

    category = serializers.SlugRelatedField(
        slug_field="slug",
        read_only=True,
    )
    category_id = serializers.IntegerField(
        source="category.id", read_only=True,
    )
    category_name = serializers.CharField(
        source="category.name", read_only=True,
    )

    primary_image = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    payment_label = serializers.SerializerMethodField()
    fee_status = serializers.SerializerMethodField()
    fee_amount = serializers.SerializerMethodField()
    is_paid = serializers.SerializerMethodField()

    class Meta:
        model = Listing
        fields = [
            "id", "title", "description", "price", "location",
            "latitude", "longitude", "address_text", "attributes",
            "status", "status_label", "seller", "seller_name",
            "seller_email",
            "category", "category_id", "category_name",
            "primary_image",
            "payment_status", "payment_label", "fee_status",
            "fee_amount", "is_paid",
            # ✅ MPYA — admin pause flags (muhimu kwa admin panel)
            "is_boosted",
            "boosted_until",
            "leading_until",
            "boost_paused_by_admin",
            "leading_paused_by_admin",
            "banner_paused_by_admin",
            "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_status_label(self, obj):
        labels = {
            "DRAFT": "Rasimu",
            "PENDING_PAYMENT": "Haijalipwa",
            "PENDING_APPROVAL": "Inasubiri idhini",
            "NEEDS_EDIT": "Inahitaji marekebisho",
            "APPROVED_PENDING_PAYMENT": "Imekubaliwa, inasubiri malipo",
            "PAID_PENDING_APPROVAL": "Imelipwa, inasubiri idhini ya mwisho",
            "LIVE": "Hai",
            "RESERVED": "Imehifadhiwa",
            "SOLD": "Imeuzwa",
            "PAUSED": "Imesimamishwa",
            "REJECTED": "Imekataliwa",
            "EXPIRED": "Imeisha muda",
            "ARCHIVED": "Kumbukumbu",
        }
        return labels.get(obj.status, obj.status)

    def get_payment_status(self, obj):
        fee = getattr(obj, "listing_fee", None)
        return fee.payment_status if fee else "PENDING"

    def get_payment_label(self, obj):
        fee = getattr(obj, "listing_fee", None)
        if fee is None:
            return "Haijalipwa"
        labels = {
            "PENDING": "Haijalipwa",
            "PAID": "Imelipwa",
            "FAILED": "Imeshindikana",
            "REFUNDED": "Imerejeshwa",
        }
        return labels.get(fee.payment_status, fee.payment_status)

    def get_fee_status(self, obj):
        fee = getattr(obj, "listing_fee", None)
        return fee.payment_status if fee else None

    def get_fee_amount(self, obj):
        fee = getattr(obj, "listing_fee", None)
        return fee.amount if fee else None

    def get_is_paid(self, obj):
        fee = getattr(obj, "listing_fee", None)
        if fee is None:
            return False
        return fee.payment_status == "PAID"

    def get_primary_image(self, obj):
        image = _pick_primary_image(obj)
        if not image:
            return None
        for attr in ("card", "detail", "image"):
            f = getattr(image, attr, None)
            if f:
                try:
                    url = f.url
                    request = self.context.get("request")
                    return request.build_absolute_uri(url) if request else url
                except Exception:
                    continue
        return None