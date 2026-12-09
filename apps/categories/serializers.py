from rest_framework import serializers

from .models import Category
from . import stats


class CategorySerializer(serializers.ModelSerializer):
    # A normal URL. Binary uploads use POST /api/categories/upload-image/.
    # allow_null=True: mobile/web mara nyingine inatuma null (hasa picha
    # ikiwa imeondolewa). Tunabadilisha None -> "" kwenye validate_image_url.
    image_url = serializers.URLField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=2000,
    )

    # Idadi ya listings (zisizofutwa, status zote). Staff pekee.
    listings_count = serializers.SerializerMethodField()

    def get_listings_count(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not (user and user.is_authenticated and user.is_staff):
            return None
        annotated = getattr(obj, "listings_count_annotated", None)
        if annotated is None:
            annotated = obj.__dict__.get("listings_count")
        if annotated is not None:
            return annotated
        return stats.count_for(obj.pk)

    # ── VALIDATORS ──────────────────────────────────────────
    def validate_image_url(self, value):
        # null -> "" (URLField haina null; model haina null=True)
        return value or ""

    def validate_extra(self, value):
        # extra ni object kila mara. Kamwe null wala string.
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError("extra lazima iwe object.")
        return value

    def validate_name(self, value):
        # Ziba 500 IntegrityError kwa jina lililopo tayari.
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Jina haliwezi kuwa tupu.")
        qs = Category.all_objects.filter(
            name__iexact=value, is_deleted=False,
        )
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                f"Kundi lingine lenye jina '{value}' lipo."
            )
        return value

    # ── UPDATE: unganisha extra badala ya kuifuta ───────────
    def update(self, instance, validated_data):
        # Hii inalinda name_en, description_en, fields_config na funguo
        # nyingine za extra ambazo mobile/web haikutuma kwenye PATCH.
        if "extra" in validated_data:
            validated_data["extra"] = {
                **(instance.extra or {}),
                **(validated_data["extra"] or {}),
            }
        return super().update(instance, validated_data)

    class Meta:
        model = Category
        fields = [
            "id",
            "name",
            "slug",
            "description",
            "icon_key",
            "image_url",
            "is_popular",
            "extra",
            "is_active",
            "ordering",
            "listings_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "slug", "created_at", "updated_at"]