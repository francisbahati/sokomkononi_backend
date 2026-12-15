# apps/listings/filters.py
from django_filters import rest_framework as df

from .models import Listing

MAX_IDS = 200


class NumberInFilter(df.BaseInFilter, df.NumberFilter):
    """`?ids=1,2,3` -> id IN (1,2,3)."""


class ListingFilter(df.FilterSet):
    ids = NumberInFilter(method="filter_ids")

    class Meta:
        model = Listing
        fields = [
            "category",
            "status",
            "is_featured",
            "seller",
            "is_boosted",
        ]

    def filter_ids(self, queryset, name, value):
        if not value:
            return queryset
        return queryset.filter(pk__in=list(value)[:MAX_IDS])
