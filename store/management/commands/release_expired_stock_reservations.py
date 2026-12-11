from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from store.models import Order, StockReservation


class Command(BaseCommand):
    help = "Release expired active stock reservations."

    def handle(self, *args, **options):
        now = timezone.now()
        released_count = 0

        with transaction.atomic():
            reservations = list(
                StockReservation.objects.select_for_update()
                .filter(
                    status=StockReservation.ACTIVE,
                    expires_at__lte=now,
                )
                .select_related("order")
                .order_by("order_id", "artwork_id")
            )

            order_ids = sorted({reservation.order_id for reservation in reservations})
            orders = {
                order.pk: order
                for order in Order.objects.select_for_update()
                .filter(pk__in=order_ids)
                .order_by("pk")
            }

            for reservation in reservations:
                order = orders[reservation.order_id]
                if order.payment_status == "paid":
                    continue

                reservation.status = StockReservation.RELEASED
                reservation.released_at = now
                reservation.save(update_fields=["status", "released_at"])
                released_count += 1

                if order.payment_status == "pending":
                    order.payment_status = "expired"
                    order.fulfillment_status = "cancelled"
                    order.save(
                        update_fields=[
                            "payment_status",
                            "fulfillment_status",
                        ]
                    )

        self.stdout.write(
            self.style.SUCCESS(
                f"Released {released_count} expired stock reservation(s)."
            )
        )
