# apps/payments/migrations/00XX_refund_listing_id.py
# Badilisha jina la faili na `dependencies` ziendane na migration ya mwisho ya payments.
from django.db import migrations, models


def backfill_listing_id(apps, schema_editor):
    Refund = apps.get_model("payments", "Refund")
    sources = {
        "BOOST": ("boosting", "ListingBoost"),
        "LEADING": ("leading_fees", "ListingLeading"),
        "ADVERTISE": ("banners", "BannerAd"),
    }
    for ptype, (app_label, model_name) in sources.items():
        try:
            Model = apps.get_model(app_label, model_name)
            listing_by_pk = dict(Model.objects.values_list("pk", "listing_id"))
        except Exception as exc:  # model/app label tofauti: ruka, usivunje migration
            print(f"[refund backfill] imeruka {ptype}: {exc}")
            continue
        for r in Refund.objects.filter(promotion_type=ptype, listing_id__isnull=True):
            lid = listing_by_pk.get(r.promotion_id)
            if lid:
                r.listing_id = lid
                r.save(update_fields=["listing_id"])
    # RESERVATION na EXTENSION: jaza vivyo hivyo kupitia transaction.listing_id
    # (ongeza hapa kama unataka historia yao ijazwe pia).


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0006_payout_cancelled"),
    ]
    operations = [
        migrations.AddField(
            model_name="refund",
            name="listing_id",
            field=models.PositiveBigIntegerField(null=True, blank=True, db_index=True),
        ),
        migrations.RunPython(backfill_listing_id, migrations.RunPython.noop),
    ]
