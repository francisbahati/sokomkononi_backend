from rest_framework import serializers

from .models import Bundle, BundlePurchase


# ============================================================================
# BUNDLE
# ============================================================================

class BundleSerializer(serializers.ModelSerializer):
    # Output: {sw, en}. Input: web inatuma name/description kama {sw, en};
    # to_internal_value inazibadilisha kuwa name_sw/name_en n.k. (write-only).
    name = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()

    # camelCase kwa input na output (jina la field = jina la API).
    validityDays = serializers.IntegerField(
        source="validity_days", required=False, min_value=1,
    )
    discountPercent = serializers.IntegerField(
        source="discount_percent", required=False, min_value=0, max_value=100,
    )

    class Meta:
        model = Bundle
        fields = [
            "id", "code", "type",
            "name", "description",
            "name_sw", "name_en", "description_sw", "description_en",
            "price", "credits",
            "validityDays", "services", "discountPercent",
            "icon", "color", "active", "featured", "ordering",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]
        extra_kwargs = {
            "name_sw": {"write_only": True, "required": False},
            "name_en": {"write_only": True, "required": False},
            "description_sw": {"write_only": True, "required": False},
            "description_en": {"write_only": True, "required": False},
        }

    # ---------------------------------------------------------------
    # NORMALIZE INPUT
    #  - validity_days / discount_percent -> validityDays / discountPercent
    #  - name/description {sw, en} -> name_sw/name_en, description_sw/_en
    # ---------------------------------------------------------------
    def to_internal_value(self, data):
        try:
            d = data.copy()
        except AttributeError:
            d = dict(data)

        if "validity_days" in d and "validityDays" not in d:
            d["validityDays"] = d.pop("validity_days")
        if "discount_percent" in d and "discountPercent" not in d:
            d["discountPercent"] = d.pop("discount_percent")

        for key in ("name", "description"):
            val = d.get(key)
            if isinstance(val, dict):
                if "sw" in val:
                    d[f"{key}_sw"] = (val.get("sw") or "").strip()
                if "en" in val:
                    d[f"{key}_en"] = (val.get("en") or "").strip()
                d.pop(key, None)
        return super().to_internal_value(d)

    def validate_credits(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Credits lazima ziwe {huduma: idadi}.")
        clean = {}
        for k, v in value.items():
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise serializers.ValidationError(f"Idadi ya '{k}' si sahihi.")
            if v > 0:
                clean[str(k)] = v
        if not clean:
            raise serializers.ValidationError("Weka angalau credit moja.")
        return clean

    def validate(self, attrs):
        if not self.partial and not (attrs.get("name_sw") or "").strip():
            raise serializers.ValidationError({"name": ["Jina la SW linahitajika."]})
        return attrs

    # ---------------------------------------------------------------
    # NORMALIZE OUTPUT — canonical credits shape: {service_key: count}
    # ---------------------------------------------------------------
    def to_representation(self, instance):
        data = super().to_representation(instance)

        credits = data.get("credits")
        if isinstance(credits, list):
            normalized = {}
            for item in credits:
                if isinstance(item, dict):
                    key = (
                        item.get("service")
                        or item.get("service_key")
                        or item.get("key")
                    )
                    count = item.get("count")
                    if count is None:
                        count = item.get("amount")
                    if count is None:
                        count = 1
                    if key:
                        normalized[str(key)] = int(count)
            data["credits"] = normalized
        elif not isinstance(credits, dict):
            data["credits"] = {}

        return data

    def get_name(self, obj):
        return {"sw": obj.name_sw, "en": obj.name_en}

    def get_description(self, obj):
        return {"sw": obj.description_sw, "en": obj.description_en}


# ============================================================================
# BUNDLE PURCHASE
# ============================================================================

class BundlePurchaseSerializer(serializers.ModelSerializer):
    bundle_code = serializers.CharField(source="bundle.code", read_only=True)
    bundle_name = serializers.CharField(source="bundle.name_sw", read_only=True)

    credits = serializers.JSONField(source="credits_snapshot", read_only=True)
    services = serializers.JSONField(source="services_snapshot", read_only=True)
    payment_status = serializers.CharField(source="status", read_only=True)

    class Meta:
        model = BundlePurchase
        fields = [
            "id", "bundle", "bundle_code", "bundle_name",
            "amount", "credits", "credits_snapshot",
            "services", "services_snapshot",
            "status", "payment_reference", "payment_status",
            "paid_at", "expires_at", "created_at",
        ]
        read_only_fields = fields


# ============================================================================
# BUNDLE PURCHASE — CREATE
# USALAMA: client haitumi payment_reference wala amount. Bei inatoka DB,
# na reference inawekwa na server tu (BND-<pk>-...).
# ============================================================================

class BundlePurchaseCreateSerializer(serializers.Serializer):
    bundle = serializers.PrimaryKeyRelatedField(
        queryset=Bundle.objects.filter(active=True),
    )
