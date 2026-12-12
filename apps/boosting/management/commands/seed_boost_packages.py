from django.core.management.base import BaseCommand
from django.db import transaction

from apps.boosting.models import BoostPackage


class Command(BaseCommand):
    help = "Seeds the default SokoMkononi boost packages into an empty table."

    PACKAGES = [
        {
            "name": "Starter Boost",
            "duration_hours": 24,
            "price": 5000,
            "description": "Boost tangazo lako kwa siku 1.",
            "ordering": 1,
        },
        {
            "name": "Standard Boost",
            "duration_hours": 72,
            "price": 12000,
            "description": "Boost tangazo lako kwa siku 3.",
            "ordering": 2,
        },
        {
            "name": "Premium Boost",
            "duration_hours": 168,
            "price": 25000,
            "description": "Boost tangazo lako kwa siku 7.",
            "ordering": 3,
        },
        {
            "name": "Ultra Boost",
            "duration_hours": 336,
            "price": 40000,
            "description": "Boost tangazo lako kwa siku 14.",
            "ordering": 4,
        },
    ]

    @transaction.atomic
    def handle(self, *args, **options):
        # Entrypoint inaendesha command hii kila server inapowaka, kwa hiyo
        # isiguse chochote kama packages zipo (hata zilizofutwa kwa soft delete).
        # Mabadiliko ya admin (is_active, bei, jina n.k.) yanabaki.
        if BoostPackage.all_objects.exists():
            self.stdout.write("Boost packages zipo tayari, seed imerukwa.")
            return

        for package_data in self.PACKAGES:
            package = BoostPackage.objects.create(is_active=True, **package_data)
            self.stdout.write(self.style.SUCCESS(f"Created: {package.name}"))

        self.stdout.write(
            self.style.SUCCESS("Boost packages seeded successfully.")
        )
