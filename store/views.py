from django.shortcuts import render, get_object_or_404, redirect
from .models import Artwork, AboutSection, Category, PastCommission, Order, OrderItem
from django.http import JsonResponse
from django.db import transaction
from django.conf import settings
from decimal import Decimal
from django.views.decorators.http import require_POST
from django.urls import reverse
from django.http import HttpResponse
import stripe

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
    artwork_sections = [
        {
            'id': 'available-artworks',
            'heading': 'Available Artwork',
            'artworks': artworks.filter(
                available=True,
                stock__gt=0,
            ).order_by('display_order', '-created_at', 'pk'),
        },
        {
            'id': 'sold-out-artworks',
            'heading': 'Sold Out',
            'artworks': artworks.filter(
                available=True,
                stock=0,
            ).order_by('display_order', '-created_at', 'pk'),
        },
        {
            'id': 'not-offered-artworks',
            'heading': 'Not Currently Offered',
            'artworks': artworks.filter(
                available=False,
            ).order_by('display_order', '-created_at', 'pk'),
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

from django.core.mail import send_mail
from .forms import ContactForm

def contact(request):
    sent = False

    if request.method == 'POST':
        form = ContactForm(request.POST)
        if form.is_valid():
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

            send_mail(
                subject=f"{inquiry_label} from {data['name']}",
                message="\n".join(message_parts),
                from_email=None,
                recipient_list=[settings.CONTACT_EMAIL],
            )
            sent = True
            form = ContactForm()
    else:
        initial = {}
        inquiry_type = request.GET.get("enquiry_type")
        allowed_types = {choice[0] for choice in ContactForm.INQUIRY_CHOICES}
        if inquiry_type in allowed_types:
            initial["inquiry_type"] = inquiry_type

        form = ContactForm(initial=initial)

    return render(
        request,
        "store/contact.html",
        {
            "form": form,
            "sent": sent,
            "past_commissions": PastCommission.objects.filter(is_visible=True),
        },
    )

def cart(request):
    cart = request.session.get('cart', {})
    items = []
    total = 0

    for artwork_id, quantity in cart.items():
        try:
            artwork = Artwork.objects.get(id=int(artwork_id))
            subtotal = artwork.price * quantity
            total += subtotal
            items.append({
                'artwork': artwork,
                'quantity': quantity,
                'subtotal': subtotal,
            })
        except Artwork.DoesNotExist:
            pass

    return render(request, 'store/cart.html', {'items': items, 'total': total})

def add_to_cart(request, artwork_id):
    with transaction.atomic():
        artwork = get_object_or_404(Artwork, id=artwork_id)
        if not artwork.available or artwork.stock <= 0:
            return JsonResponse({
                'success': False,
                'message': 'This artwork is not available for purchase'
            })

        cart = request.session.get('cart', {})
        key = str(artwork_id)
        current_qty = cart.get(key, 0)

        if current_qty >= artwork.stock:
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
def remove_from_cart(request, artwork_id):
    cart = request.session.get('cart', {})
    key = str(artwork_id)
    if key in cart:
        del cart[key]
    request.session['cart'] = cart
    return redirect('cart')

@require_POST
def checkout(request):
    # Make sure Stripe is configured.
    if not settings.STRIPE_PRIVATE_KEY:
        return HttpResponse("Payment processing is not configured.", status=503)

    stripe.api_key = settings.STRIPE_PRIVATE_KEY

    cart = request.session.get("cart", {})

    if not cart:
        return redirect("cart")

    # Retrieve the artwork currently in the cart.
    artwork_ids = []
    for artwork_id in cart:
        try:
            artwork_ids.append(int(artwork_id))
        except (TypeError, ValueError):
            continue

    artworks = Artwork.objects.filter(pk__in=artwork_ids)
    artwork_lookup = {artwork.pk: artwork for artwork in artworks}

    # Validate availability, quantities and stock.
    order_items = []
    subtotal = Decimal("0.00")

    for artwork_id in artwork_ids:
        artwork = artwork_lookup.get(artwork_id)

        if artwork is None:
            return HttpResponse(
                "An item in your cart is no longer available. Please review your cart.",
                status=400
            )

        try:
            quantity = int(cart.get(str(artwork_id), 0))
        except (TypeError, ValueError):
            return HttpResponse("Invalid cart quantity.", status=400)

        # Validate the quantity and stock availability.
        if quantity < 1 or not artwork.available or quantity > artwork.stock:
            return HttpResponse(
                f"{artwork.title} is no longer available in the requested quantity.",
                status=400
            )

        item_subtotal = artwork.price * quantity
        subtotal += item_subtotal

        order_items.append({
            "artwork": artwork,
            "quantity": quantity,
            "unit_price": artwork.price,
        })

    # Calculate delivery using the artwork subtotal.
    if subtotal >= settings.FREE_SHIPPING_THRESHOLD:
        shipping_cost = Decimal("0.00")
    else:
        shipping_cost = settings.STANDARD_SHIPPING_COST

    total = subtotal + shipping_cost

    # Create a pending order and save snapshots of the purchased items.
    with transaction.atomic():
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

    # Build Stripe's dynamic line items from the database prices.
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

    # Add delivery as a separate line unless it is free.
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
        # Do not leave an unusable pending order behind.
        order.delete()
        return HttpResponse(
            "We couldn't start the payment process. Please try again.",
            status=502,
        )

def checkout_success(request):
    session_id = request.GET.get("session_id")

    if not session_id:
        return redirect("cart")

    return render(request, "store/checkout_success.html")


def checkout_cancel(request):
    return render(request, "store/checkout_cancel.html")