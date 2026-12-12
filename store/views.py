import hashlib
import hmac
import logging
import secrets
import smtplib

from django.core import signing
from django.core.cache import caches
from django.core.mail import BadHeaderError, send_mail
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from .models import (
    Artwork,
    AboutSection,
    Category,
    PastCommission,
    Order,
    OrderItem,
    StockReservation,
    StripeWebhookEvent,
)
from django.http import JsonResponse
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from datetime import timedelta
from django.conf import settings
from decimal import Decimal
from django.views.decorators.http import require_POST
from django.urls import reverse
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.db import IntegrityError
import stripe
from .forms import ContactForm


contact_logger = logging.getLogger("store.contact")

def index(request):
    featured = Artwork.objects.filter(featured=True).first()
    about = AboutSection.objects.first()
    return render(
        request,
        "store/index.html",
        {
            "featured": featured,
            "about": about,
        },
    )

def store(request):
    artworks = Artwork.objects.select_related('category').prefetch_related(
        'additional_images'
    )
    active_reservations = {
        row["artwork_id"]: row["quantity"]
        for row in StockReservation.objects.filter(
            status=StockReservation.ACTIVE,
            expires_at__gt=timezone.now(),
        ).values("artwork_id").annotate(quantity=Sum("quantity"))
    }
    available_artworks = []
    sold_out_artworks = []
    not_offered_artworks = []

    for artwork in artworks:
        artwork.available_stock = max(
            0,
            artwork.stock - active_reservations.get(artwork.pk, 0),
        )
        if not artwork.available:
            not_offered_artworks.append(artwork)
        elif artwork.available_stock > 0:
            available_artworks.append(artwork)
        else:
            sold_out_artworks.append(artwork)

    artwork_sections = [
        {
            'id': 'available-artworks',
            'heading': 'Available Artwork',
            'artworks': sorted(
                available_artworks,
                key=lambda artwork: (
                    artwork.display_order,
                    -artwork.created_at.timestamp(),
                    -artwork.pk,
                ),
            ),
        },
        {
            'id': 'sold-out-artworks',
            'heading': 'Sold Out',
            'artworks': sorted(
                sold_out_artworks,
                key=lambda artwork: (
                    artwork.display_order,
                    -artwork.created_at.timestamp(),
                    -artwork.pk,
                ),
            ),
        },
        {
            'id': 'not-offered-artworks',
            'heading': 'Not Currently Offered',
            'artworks': sorted(
                not_offered_artworks,
                key=lambda artwork: (
                    artwork.display_order,
                    -artwork.created_at.timestamp(),
                    -artwork.pk,
                ),
            ),
        },
    ]
    categories = Category.objects.filter(
        artworks__isnull=False
    ).distinct().order_by('name', 'pk')
    return render(
        request,
        'store/store.html',
        {
            'artworks': artworks,
            'artwork_sections': artwork_sections,
            'categories': categories,
        },
    )

CONTACT_FORM_TOKEN_SALT = "store.contact.form"


def _new_contact_form_token():
    return signing.dumps(
        {"issued_at": timezone.now().timestamp()},
        salt=CONTACT_FORM_TOKEN_SALT,
    )


def _contact_token_rejection_reason(token):
    if not isinstance(token, str) or not token:
        return "missing_form_token"

    try:
        payload = signing.loads(
            token,
            salt=CONTACT_FORM_TOKEN_SALT,
            max_age=settings.CONTACT_FORM_TOKEN_MAX_AGE_SECONDS,
        )
    except signing.BadSignature:
        return "invalid_or_expired_form_token"

    if not isinstance(payload, dict):
        return "invalid_form_token_payload"

    issued_at = payload.get("issued_at")
    if isinstance(issued_at, bool) or not isinstance(issued_at, (int, float)):
        return "invalid_form_token_payload"

    age = timezone.now().timestamp() - issued_at
    if age < settings.CONTACT_FORM_MIN_SUBMISSION_SECONDS:
        return "submitted_too_fast"

    return None


def _contact_rate_limited(request):
    window_seconds = settings.CONTACT_FORM_RATE_WINDOW_SECONDS
    window_id = int(timezone.now().timestamp() // window_seconds)
    remote_address = request.META.get("REMOTE_ADDR") or "unknown"
    fingerprint = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        remote_address.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    key = f"contact-form:{fingerprint}:{window_id}"
    rate_cache = caches["contact_rate_limit"]
    lock_key = f"{key}:lock"
    lock_token = secrets.token_hex(16)
    if not rate_cache.add(lock_key, lock_token, timeout=5):
        return True

    # DatabaseCache increments are read-modify-write, so serialize each IP's counter.
    try:
        attempts = rate_cache.get(key, 0) + 1
        rate_cache.set(key, attempts, timeout=window_seconds + 1)
    finally:
        if rate_cache.get(lock_key) == lock_token:
            rate_cache.delete(lock_key)

    return attempts > settings.CONTACT_FORM_RATE_LIMIT


def _render_contact(request, form, sent=False, status=200):
    return render(
        request,
        "store/contact.html",
        {
            "form": form,
            "sent": sent,
            "contact_form_token": None if sent else _new_contact_form_token(),
            "past_commissions": PastCommission.objects.filter(is_visible=True),
        },
        status=status,
    )


def _reject_contact_submission(request, form, reason, status=400):
    contact_logger.warning("contact_submission_rejected reason=%s", reason)
    form.add_error(
        None,
        "We couldn't process this enquiry. Please reload the form and try again.",
    )
    return _render_contact(request, form, status=status)


def contact(request):
    if request.method != "POST":
        initial = {}
        inquiry_type = request.GET.get("enquiry_type")
        allowed_types = {choice[0] for choice in ContactForm.INQUIRY_CHOICES}
        if inquiry_type in allowed_types:
            initial["inquiry_type"] = inquiry_type
        return _render_contact(request, ContactForm(initial=initial))

    form = ContactForm(request.POST)

    if _contact_rate_limited(request):
        contact_logger.warning("contact_submission_rejected reason=rate_limited")
        form.add_error(
            None,
            "Too many enquiries have been sent recently. Please wait and try again.",
        )
        return _render_contact(request, form, status=429)

    if request.POST.get("company_website", "").strip():
        return _reject_contact_submission(request, form, "honeypot")

    token_error = _contact_token_rejection_reason(
        request.POST.get("contact_form_token", "")
    )
    if token_error:
        return _reject_contact_submission(request, form, token_error)

    if not form.is_valid():
        contact_logger.warning("contact_submission_rejected reason=invalid_form")
        return _render_contact(request, form)

    data = form.cleaned_data
    inquiry_label = dict(ContactForm.INQUIRY_CHOICES)[data["inquiry_type"]]
    message_parts = [
        f"Enquiry type: {inquiry_label}",
        f"From: {data['name']} ({data['email']})",
    ]
    for label, field in (
        ("Preferred size or format", "project_size"),
        ("Approximate budget", "budget"),
        ("Ideal timeframe", "timeframe"),
    ):
        if data[field]:
            message_parts.append(f"{label}: {data[field]}")
    message_parts.extend(("", data["message"]))

    if not settings.CONTACT_EMAIL or not settings.DEFAULT_FROM_EMAIL:
        contact_logger.error(
            "contact_email_delivery_failed reason=missing_mail_configuration"
        )
        form.add_error(
            None,
            "Your enquiry could not be sent right now. Please try again later.",
        )
        return _render_contact(request, form, status=503)

    try:
        sent_count = send_mail(
            subject=f"{inquiry_label} from {data['name']}",
            message="\n".join(message_parts),
            from_email=None,
            recipient_list=[settings.CONTACT_EMAIL],
        )
    except (BadHeaderError, OSError, smtplib.SMTPException) as error:
        contact_logger.error(
            "contact_email_delivery_failed exception_type=%s",
            type(error).__name__,
        )
        form.add_error(
            None,
            "Your enquiry could not be sent right now. Please try again later.",
        )
        return _render_contact(request, form, status=503)

    if sent_count != 1:
        contact_logger.error(
            "contact_email_delivery_failed reason=no_message_accepted"
        )
        form.add_error(
            None,
            "Your enquiry could not be sent right now. Please try again later.",
        )
        return _render_contact(request, form, status=503)

    return _render_contact(request, ContactForm(), sent=True)

def _parse_cart_quantity(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def cart(request):
    cart = request.session.get('cart', {})
    if not isinstance(cart, dict):
        cart = {}
        request.session["cart"] = cart
        request.session.modified = True

    cleaned_cart = {}
    active_reservations = {}
    now = timezone.now()

    reserved_totals = StockReservation.objects.filter(
        status=StockReservation.ACTIVE,
        expires_at__gt=now,
    ).values("artwork_id").annotate(quantity=Sum("quantity"))
    active_reservations = {
        row["artwork_id"]: row["quantity"]
        for row in reserved_totals
    }

    items = []
    subtotal = Decimal("0.00")
    can_checkout = True
    has_available_items = False

    for artwork_id, quantity in cart.items():
        try:
            artwork_id = int(artwork_id)
            artwork = Artwork.objects.get(id=artwork_id)
        except (Artwork.DoesNotExist, TypeError, ValueError):
            continue

        quantity = _parse_cart_quantity(quantity)
        if quantity is None or quantity < 1:
            continue

        available_stock = max(
            0,
            artwork.stock - active_reservations.get(artwork_id, 0),
        )
        is_available = artwork.available and available_stock > 0
        quantity_adjusted = False
        if is_available and quantity > available_stock:
            quantity = available_stock
            quantity_adjusted = True
        elif not is_available:
            can_checkout = False
        cleaned_cart[str(artwork_id)] = quantity
        item_subtotal = artwork.price * quantity if is_available else Decimal("0.00")
        if is_available:
            subtotal += item_subtotal
            has_available_items = True
        items.append({
            'artwork': artwork,
            'quantity': quantity,
            'subtotal': item_subtotal,
            'available_stock': available_stock,
            'is_available': is_available,
            'quantity_adjusted': quantity_adjusted,
        })

    if cleaned_cart != cart:
        request.session["cart"] = cleaned_cart
        request.session.modified = True

    if subtotal >= settings.FREE_SHIPPING_THRESHOLD:
        shipping_cost = Decimal("0.00")
    else:
        shipping_cost = (
            settings.STANDARD_SHIPPING_COST if has_available_items else Decimal("0.00")
        )

    total = subtotal + shipping_cost
    return render(
        request,
        'store/cart.html',
        {
            'items': items,
            'subtotal': subtotal,
            'shipping_cost': shipping_cost,
            'total': total,
            'can_checkout': can_checkout,
        },
    )

@require_POST
def add_to_cart(request, artwork_id):
    now = timezone.now()
    with transaction.atomic():
        try:
            artwork = Artwork.objects.select_for_update().get(pk=artwork_id)
        except Artwork.DoesNotExist:
            return JsonResponse({
                'success': False,
                'message': 'This artwork is no longer available'
            }, status=404)
        if not artwork.available:
            return JsonResponse({
                'success': False,
                'message': 'This artwork is not available for purchase'
            })

        reserved_quantity = StockReservation.objects.filter(
            artwork=artwork,
            status=StockReservation.ACTIVE,
            expires_at__gt=now,
        ).aggregate(total=Sum("quantity"))["total"] or 0
        available_stock = max(0, artwork.stock - reserved_quantity)

        cart = request.session.get('cart', {})
        key = str(artwork_id)
        current_qty = cart.get(key, 0)

        try:
            current_qty = int(current_qty)
        except (TypeError, ValueError):
            current_qty = 0

        if current_qty >= available_stock:
            return JsonResponse({
                'success': False,
                'message': 'No more stock available'
            })

        cart[key] = current_qty + 1
        request.session['cart'] = cart
        request.session.modified = True

        return JsonResponse({
            'success': True,
            'cart_count': sum(cart.values())
        })

@require_POST
def remove_from_cart(request, artwork_id):
    cart = request.session.get('cart', {})
    key = str(artwork_id)
    if key in cart:
        del cart[key]
    request.session['cart'] = cart
    request.session.modified = True
    return redirect('cart')

@require_POST
def update_cart_quantity(request, artwork_id):
    cart = request.session.get("cart", {})
    if not isinstance(cart, dict):
        cart = {}
    key = str(artwork_id)
    action = request.POST.get("action")

    if action not in {"increase", "decrease"}:
        messages.error(request, "Choose a valid quantity action.")
        return redirect("cart")

    if action == "decrease":
        current_quantity = _parse_cart_quantity(cart.get(key, 0)) or 0
        if current_quantity <= 1:
            cart.pop(key, None)
        else:
            cart[key] = current_quantity - 1
    elif key not in cart:
        messages.error(request, "This artwork is no longer in your cart.")
    else:
        with transaction.atomic():
            try:
                artwork = Artwork.objects.select_for_update().get(pk=artwork_id)
            except Artwork.DoesNotExist:
                cart.pop(key, None)
                messages.error(request, "This artwork is no longer available.")
            else:
                reserved_quantity = StockReservation.objects.filter(
                    artwork=artwork,
                    status=StockReservation.ACTIVE,
                    expires_at__gt=timezone.now(),
                ).aggregate(total=Sum("quantity"))["total"] or 0
                available_stock = max(
                    0,
                    artwork.stock - reserved_quantity,
                )
                current_quantity = _parse_cart_quantity(cart.get(key, 0)) or 0

                if not artwork.available or available_stock < 1:
                    messages.error(request, "This artwork is currently unavailable.")
                elif current_quantity < 0 or current_quantity >= available_stock:
                    messages.error(
                        request,
                        f"Only {available_stock} item(s) are currently available.",
                    )
                else:
                    cart[key] = current_quantity + 1

    request.session["cart"] = cart
    request.session.modified = True
    return redirect("cart")

@require_POST
def checkout(request):
    if not settings.STRIPE_PRIVATE_KEY:
        return HttpResponse("Payment processing is not configured.", status=503)

    stripe.api_key = settings.STRIPE_PRIVATE_KEY
    cart = request.session.get("cart", {})
    if not cart:
        return redirect("cart")

    artwork_ids = []
    for artwork_id in cart:
        try:
            artwork_ids.append(int(artwork_id))
        except (TypeError, ValueError):
            return HttpResponse("Invalid cart quantity.", status=400)
    artwork_ids = sorted(set(artwork_ids))
    if not artwork_ids:
        return HttpResponse("Invalid cart quantity.", status=400)

    reservation_expiry = timezone.now() + timedelta(minutes=30)

    with transaction.atomic():
        artworks = {
            artwork.pk: artwork
            for artwork in Artwork.objects.select_for_update()
            .filter(pk__in=artwork_ids)
            .order_by("pk")
        }

        if len(artworks) != len(artwork_ids):
            return HttpResponse(
                "An item in your cart is no longer available. Please review your cart.",
                status=400,
            )

        reserved_totals = {
            row["artwork_id"]: row["quantity"]
            for row in StockReservation.objects.filter(
                artwork_id__in=artwork_ids,
                status=StockReservation.ACTIVE,
                expires_at__gt=timezone.now(),
            ).values("artwork_id").annotate(quantity=Sum("quantity"))
        }

        order_items = []
        subtotal = Decimal("0.00")
        now = timezone.now()

        for artwork_id in artwork_ids:
            artwork = artworks[artwork_id]
            try:
                quantity = int(cart.get(str(artwork_id), 0))
            except (TypeError, ValueError):
                return HttpResponse("Invalid cart quantity.", status=400)

            if isinstance(cart.get(str(artwork_id)), bool):
                return HttpResponse("Invalid cart quantity.", status=400)

            available_stock = max(
                0,
                artwork.stock - reserved_totals.get(artwork_id, 0),
            )
            if quantity < 1 or not artwork.available or quantity > available_stock:
                return HttpResponse(
                    f"{artwork.title} is no longer available in the requested quantity.",
                    status=400,
                )

            item_subtotal = artwork.price * quantity
            subtotal += item_subtotal
            order_items.append({
                "artwork": artwork,
                "quantity": quantity,
                "unit_price": artwork.price,
            })

        shipping_cost = (
            Decimal("0.00")
            if subtotal >= settings.FREE_SHIPPING_THRESHOLD
            else settings.STANDARD_SHIPPING_COST
        )
        total = subtotal + shipping_cost

        order = Order.objects.create(
            subtotal=subtotal,
            shipping_cost=shipping_cost,
            total=total,
        )

        for item in order_items:
            OrderItem.objects.create(
                order=order,
                artwork=item["artwork"],
                artwork_title=item["artwork"].title,
                quantity=item["quantity"],
                unit_price=item["unit_price"],
            )
            StockReservation.objects.create(
                order=order,
                artwork=item["artwork"],
                quantity=item["quantity"],
                status=StockReservation.ACTIVE,
                expires_at=reservation_expiry,
            )

    line_items = []
    for item in order_items:
        artwork = item["artwork"]
        line_items.append({
            "price_data": {
                "currency": "gbp",
                "product_data": {
                    "name": artwork.title,
                },
                "unit_amount": int(artwork.price * 100),
            },
            "quantity": item["quantity"],
        })

    if shipping_cost > 0:
        line_items.append({
            "price_data": {
                "currency": "gbp",
                "product_data": {
                    "name": "UK delivery",
                },
                "unit_amount": int(shipping_cost * 100),
            },
            "quantity": 1,
        })

    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=line_items,
            client_reference_id=str(order.pk),
            metadata={
                "order_id": str(order.pk),
            },
            expires_at=int(reservation_expiry.timestamp()),
            shipping_address_collection={
                "allowed_countries": ["GB"],
            },
            phone_number_collection={
                "enabled": True,
            },
            success_url=request.build_absolute_uri(
                reverse("checkout_success")
            ) + "?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=request.build_absolute_uri(
                reverse("checkout_cancel")
            ),
        )

        order.stripe_session_id = session.id
        order.save(update_fields=["stripe_session_id"])
        return redirect(session.url, code=303)

    except stripe.StripeError:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order.pk)
            released_at = timezone.now()
            StockReservation.objects.filter(
                order=order,
                status=StockReservation.ACTIVE,
            ).update(
                status=StockReservation.RELEASED,
                released_at=released_at,
            )
            order.payment_status = "cancelled"
            order.fulfillment_status = "cancelled"
            order.save(update_fields=["payment_status", "fulfillment_status"])
        return HttpResponse(
            "We couldn't start the payment process. Please try again.",
            status=502,
        )

def checkout_success(request):
    session_id = request.GET.get("session_id")

    if not session_id:
        return redirect("cart")

    order = Order.objects.filter(stripe_session_id=session_id).first()
    if order is None:
        return render(
            request,
            "store/checkout_success.html",
            {"order": None, "session_id": session_id},
            status=404,
        )

    return render(
        request,
        "store/checkout_success.html",
        {"order": order, "session_id": session_id},
    )


def checkout_cancel(request):
    return render(request, "store/checkout_cancel.html")


def send_order_emails(order):
    logger = logging.getLogger(__name__)
    address_lines = (
        order.shipping_address,
        order.shipping_address_2,
        order.shipping_city,
        order.shipping_postcode,
        order.shipping_country,
    )
    delivery_address = "\n".join(
        line.strip() for line in address_lines if line and line.strip()
    )
    items = list(order.items.all())
    item_lines = [
        (
            f"{item.quantity} x {item.artwork_title} — "
            f"£{item.unit_price:.2f} each — "
            f"line total £{item.unit_price * item.quantity:.2f}"
        )
        for item in items
    ] or ["No items recorded."]
    shipping = (
        "Free"
        if order.shipping_cost == 0
        else f"£{order.shipping_cost:.2f}"
    )
    contact_line = (
        f"For enquiries, contact {settings.CONTACT_EMAIL}."
        if settings.CONTACT_EMAIL
        else ""
    )

    if order.customer_email and settings.DEFAULT_FROM_EMAIL:
        greeting = order.customer_name or "there"
        if order.fulfillment_status == "processing":
            status_message = (
                "Your payment is confirmed, and your order is being prepared "
                "for dispatch."
            )
        elif order.fulfillment_status == "on_hold":
            status_message = (
                "Your payment is confirmed. Your order requires a manual stock "
                "review before dispatch."
            )
        else:
            status_message = (
                f"Your payment is confirmed. Fulfilment status: "
                f"{order.fulfillment_status}."
            )

        customer_body = [
            f"Hello {greeting},",
            "",
            f"Thank you for your order #{order.pk}.",
            status_message,
            "",
            "Items:",
            *item_lines,
            "",
            f"Subtotal: £{order.subtotal:.2f}",
            f"Shipping: {shipping}",
            f"Total paid: £{order.total:.2f}",
            "",
            "Delivery address:",
            delivery_address or "Not provided",
        ]
        if contact_line:
            customer_body.extend(("", contact_line))

        try:
            sent_count = send_mail(
                subject=f"Order Confirmation — Harley Nemeth Art (Order #{order.pk})",
                message="\n".join(customer_body),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[order.customer_email],
            )
        except (BadHeaderError, OSError, smtplib.SMTPException) as error:
            logger.error(
                "order_email_delivery_failed kind=customer exception_type=%s",
                type(error).__name__,
            )
        else:
            if sent_count != 1:
                logger.error(
                    "order_email_delivery_failed kind=customer "
                    "reason=no_message_accepted"
                )

    if settings.CONTACT_EMAIL and settings.DEFAULT_FROM_EMAIL:
        on_hold_prefix = (
            "[ACTION REQUIRED - ON HOLD] "
            if order.fulfillment_status == "on_hold"
            else ""
        )
        business_body = [
            f"Order number: #{order.pk}",
            f"Payment status: {order.payment_status}",
            f"Fulfillment status: {order.fulfillment_status}",
            f"Stripe session ID: {order.stripe_session_id}",
            f"Stripe payment intent ID: {order.stripe_payment_intent_id}",
            "",
            f"Customer name: {order.customer_name or 'Not provided'}",
            f"Customer email: {order.customer_email or 'Not provided'}",
            f"Customer phone: {order.customer_phone or 'Not provided'}",
            "",
            "Delivery address:",
            delivery_address or "Not provided",
            "",
            "Items:",
            *item_lines,
            "",
            f"Subtotal: £{order.subtotal:.2f}",
            f"Shipping: {shipping}",
            f"Total paid: £{order.total:.2f}",
        ]

        try:
            sent_count = send_mail(
                subject=(
                    f"{on_hold_prefix}New Order #{order.pk} — "
                    f"£{order.total:.2f}"
                ),
                message="\n".join(business_body),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[settings.CONTACT_EMAIL],
            )
        except (BadHeaderError, OSError, smtplib.SMTPException) as error:
            logger.error(
                "order_email_delivery_failed kind=business exception_type=%s",
                type(error).__name__,
            )
        else:
            if sent_count != 1:
                logger.error(
                    "order_email_delivery_failed kind=business "
                    "reason=no_message_accepted"
                )


@csrf_exempt
@require_POST
def stripe_webhook(request):
    webhook_secret = settings.STRIPE_WEBHOOK_SECRET
    if not webhook_secret:
        return HttpResponse("Webhook is not configured.", status=503)

    signature = request.headers.get("Stripe-Signature")
    try:
        event = stripe.Webhook.construct_event(
            request.body,
            signature,
            webhook_secret,
        )
        if hasattr(event, "to_dict"):
            event = event.to_dict()
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponse("Invalid webhook.", status=400)

    event_id = event.get("id")
    event_type = event.get("type")
    if not event_id or not event_type:
        return HttpResponse("Invalid webhook event.", status=400)

    if StripeWebhookEvent.objects.filter(event_id=event_id).exists():
        return HttpResponse(status=200)

    if event_type not in {
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
        "checkout.session.async_payment_failed",
        "checkout.session.expired",
    }:
        return HttpResponse(status=200)

    session = (event.get("data") or {}).get("object") or {}
    if not session:
        return HttpResponse("Invalid webhook event.", status=400)

    metadata = session.get("metadata") or {}
    order_id = metadata.get("order_id") or session.get("client_reference_id")
    if not order_id:
        return HttpResponse("Missing order reference.", status=400)

    try:
        order_pk = int(order_id)
    except (TypeError, ValueError):
        return HttpResponse("Unknown order reference.", status=400)

    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order_pk)

            if order.stripe_session_id != session.get("id"):
                return HttpResponse("Session does not match order.", status=400)

            if event_type in {
                "checkout.session.completed",
                "checkout.session.async_payment_succeeded",
            }:
                if (
                    event_type == "checkout.session.completed"
                    and session.get("payment_status") != "paid"
                ):
                    return HttpResponse(status=200)
                if (
                    event_type == "checkout.session.async_payment_succeeded"
                    and session.get("payment_status") != "paid"
                ):
                    return HttpResponse(status=200)

                expected_amount = int(order.total * 100)
                if (
                    session.get("amount_total") != expected_amount
                    or session.get("currency") != "gbp"
                ):
                    return HttpResponse("Payment amount mismatch.", status=400)

                if order.payment_status == "paid":
                    StripeWebhookEvent.objects.create(
                        event_id=event_id,
                        event_type=event_type,
                    )
                    return HttpResponse(status=200)

                customer = session.get("customer_details") or {}
                shipping = (
                    (session.get("collected_information") or {}).get(
                        "shipping_details"
                    )
                    or session.get("shipping_details")
                    or {}
                )
                address = shipping.get("address") or {}
                order.customer_name = (
                    customer.get("name") or shipping.get("name") or ""
                )
                order.customer_email = customer.get("email") or ""
                order.customer_phone = customer.get("phone") or ""
                order.shipping_address = address.get("line1") or ""
                order.shipping_address_2 = address.get("line2") or ""
                order.shipping_city = address.get("city") or ""
                order.shipping_postcode = address.get("postal_code") or ""
                order.shipping_country = address.get("country") or ""

                payment_intent = session.get("payment_intent")
                if isinstance(payment_intent, dict):
                    payment_intent = payment_intent.get("id")
                order.stripe_payment_intent_id = payment_intent or ""
                order.payment_status = "paid"

                items = list(order.items.select_related("artwork").all())
                artwork_ids = sorted({item.artwork_id for item in items})
                locked_artworks = {
                    artwork.pk: artwork
                    for artwork in Artwork.objects.select_for_update()
                    .filter(pk__in=artwork_ids)
                    .order_by("pk")
                }
                locked_reservations = {
                    reservation.artwork_id: reservation
                    for reservation in StockReservation.objects.select_for_update()
                    .filter(order=order)
                    .order_by("artwork_id")
                }

                now = timezone.now()
                stock_available = True
                for item in items:
                    reservation = locked_reservations.get(item.artwork_id)
                    if (
                        reservation is None
                        or reservation.status != StockReservation.ACTIVE
                        or reservation.expires_at <= now
                        or reservation.quantity != item.quantity
                        or item.artwork_id not in locked_artworks
                        or locked_artworks[item.artwork_id].stock < item.quantity
                    ):
                        stock_available = False
                        break

                if stock_available:
                    for item in items:
                        artwork = locked_artworks[item.artwork_id]
                        artwork.stock -= item.quantity
                        artwork.save(update_fields=["stock"])
                        reservation = locked_reservations[item.artwork_id]
                        reservation.status = StockReservation.CONSUMED
                        reservation.consumed_at = now
                        reservation.save(update_fields=["status", "consumed_at"])
                    order.fulfillment_status = "processing"
                else:
                    order.fulfillment_status = "on_hold"

                order.save()
                transaction.on_commit(
                    lambda order_id=order.pk: send_order_emails(
                        Order.objects.get(pk=order_id)
                    )
                )

            else:
                if order.payment_status == "paid":
                    StripeWebhookEvent.objects.create(
                        event_id=event_id,
                        event_type=event_type,
                    )
                    return HttpResponse(status=200)

                if event_type == "checkout.session.expired":
                    order.payment_status = "expired"
                else:
                    order.payment_status = "failed"
                order.fulfillment_status = "cancelled"
                order.save(update_fields=["payment_status", "fulfillment_status"])

                released_at = timezone.now()
                StockReservation.objects.select_for_update().filter(
                    order=order,
                    status=StockReservation.ACTIVE,
                ).update(
                    status=StockReservation.RELEASED,
                    released_at=released_at,
                )

            StripeWebhookEvent.objects.create(
                event_id=event_id,
                event_type=event_type,
            )
    except Order.DoesNotExist:
        return HttpResponse("Order not found.", status=404)
    except IntegrityError:
        return HttpResponse(status=200)

    return HttpResponse(status=200)
