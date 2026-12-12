from django.contrib import admin
from django.utils import timezone
from .models import (
    ArtworkImage,
    Category,
    Artwork,
    AboutSection,
    PastCommission,
    Order,
    OrderItem,
    StockReservation,
    StripeWebhookEvent,
)

admin.site.register(Category)
admin.site.register(AboutSection)


class ArtworkImageInline(admin.TabularInline):
    model = ArtworkImage
    extra = 1

class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ("artwork", "artwork_title", "quantity", "unit_price")
    can_delete = False


class StockReservationInline(admin.TabularInline):
    model = StockReservation
    extra = 0
    readonly_fields = (
        "artwork",
        "quantity",
        "status",
        "created_at",
        "expires_at",
        "consumed_at",
        "released_at",
    )
    can_delete = False


@admin.register(Artwork)
class ArtworkAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "category",
        "price",
        "available",
        "stock",
        "display_order",
    )
    list_editable = ("available", "stock", "display_order")
    list_filter = ("category", "available")
    search_fields = ("title",)
    ordering = ("display_order", "-created_at", "pk")
    inlines = (ArtworkImageInline,)


@admin.register(PastCommission)
class PastCommissionAdmin(admin.ModelAdmin):
    list_display = ("commission_title", "is_visible", "display_order")
    list_filter = ("is_visible",)
    search_fields = ("title", "description")
    ordering = ("display_order", "title")

    @admin.display(description="Title")
    def commission_title(self, commission):
        return commission.title or "Untitled commission"

@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "customer_name",
        "customer_email",
        "created_at",
        "total",
        "payment_status",
        "fulfillment_status",
        "tracking_number",
    )
    list_editable = ("fulfillment_status", "tracking_number")
    list_filter = ("payment_status", "fulfillment_status", "created_at")
    search_fields = (
        "id",
        "customer_name",
        "customer_email",
        "shipping_address",
        "shipping_postcode",
        "tracking_number",
        "stripe_session_id",
    )
    readonly_fields = (
        "created_at",
        "subtotal",
        "shipping_cost",
        "total",
        "stripe_session_id",
        "stripe_payment_intent_id",
    )
    fieldsets = (
        (
            "Order & Status",
            {
                "fields": (
                    "payment_status",
                    "fulfillment_status",
                    "created_at",
                )
            },
        ),
        (
            "Customer & Delivery Address",
            {
                "fields": (
                    "customer_name",
                    "customer_email",
                    "customer_phone",
                    "shipping_address",
                    "shipping_address_2",
                    "shipping_city",
                    "shipping_postcode",
                    "shipping_country",
                )
            },
        ),
        (
            "Fulfilment & Tracking",
            {
                "fields": (
                    "tracking_number",
                    "tracking_url",
                    "shipped_at",
                    "admin_notes",
                )
            },
        ),
        (
            "Payment & Stripe References",
            {
                "fields": (
                    "subtotal",
                    "shipping_cost",
                    "total",
                    "stripe_session_id",
                    "stripe_payment_intent_id",
                )
            },
        ),
    )
    ordering = ("-created_at",)
    inlines = (OrderItemInline, StockReservationInline)
    actions = ("mark_as_shipped", "mark_as_delivered")

    @admin.action(description="Mark selected orders as shipped")
    def mark_as_shipped(self, request, queryset):
        shipped_at = timezone.now()
        queryset.update(fulfillment_status="shipped")
        queryset.filter(shipped_at__isnull=True).update(shipped_at=shipped_at)

    @admin.action(description="Mark selected orders as delivered")
    def mark_as_delivered(self, request, queryset):
        queryset.update(fulfillment_status="delivered")


@admin.register(StripeWebhookEvent)
class StripeWebhookEventAdmin(admin.ModelAdmin):
    list_display = ("event_id", "event_type", "processed_at")
    list_filter = ("event_type",)
    search_fields = ("event_id",)
    readonly_fields = ("event_id", "event_type", "processed_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
