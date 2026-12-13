# apps/listings/management/commands/cleanup_expired_boosts.py
"""
Management command: cleanup_expired_boosts

Inaweka `is_boosted=False` kwa listings zenye boost zilizoisha muda
(`boosted_until < now`). Hii inasaidia:
  - Admin panel isionyeshe boost za zamani.
  - `cancel` isirudishe 404 kwa boost zilizoisha muda.

Matumizi:
    python manage.py cleanup_expired_boosts
    python manage.py cleanup_expired_boosts --dry-run
    python manage.py cleanup_expired_boosts --batch-size 500
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.listings.models import Listing


class Command(BaseCommand):
    help = "Weka is_boosted=False kwa listings zenye boost zilizoisha muda."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Onyesha idadi bila kubadilisha database.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=1000,
            help="Idadi ya listings kwa batch (default: 1000).",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        batch_size = options["batch_size"]
        now = timezone.now()

        qs = Listing.objects.filter(
            is_boosted=True,
            boosted_until__lt=now,
        )

        total = qs.count()
        if total == 0:
            self.stdout.write(
                self.style.SUCCESS(
                    "Hakuna boost zilizoisha muda. Hakuna kitu cha kufanya."
                )
            )
            return

        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY-RUN] Listings {total} zina boost zilizoisha muda. "
                    "Hakuna mabadiliko yaliyofanywa."
                )
            )
            sample = qs.values_list("id", "title", "boosted_until")[:10]
            for pk, title, until in sample:
                self.stdout.write(
                    f"  - #{pk} {title!r} (boosted_until={until})"
                )
            return

        updated_total = 0
        while True:
            batch_ids = list(qs.values_list("id", flat=True)[:batch_size])
            if not batch_ids:
                break

            updated = Listing.objects.filter(
                id__in=batch_ids,
            ).update(
                is_boosted=False,
                updated_at=now,
            )
            updated_total += updated

            self.stdout.write(
                f"  Batch: {updated} listings zimewekwa is_boosted=False."
            )

            if len(batch_ids) < batch_size:
                break

        self.stdout.write(
            self.style.SUCCESS(
                f"Jumla: {updated_total} listings zimewekwa is_boosted=False."
            )
        )