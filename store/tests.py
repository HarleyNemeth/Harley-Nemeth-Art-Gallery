from datetime import timedelta
import smtplib

from django.test import Client, TestCase
from django.urls import reverse
from django.core import mail
from django.core import signing
from django.core.cache import caches
from django.contrib.auth import get_user_model
from django.contrib import admin
from django.test import override_settings
from django.utils import timezone
from unittest.mock import patch
from django.core.management import call_command
from io import StringIO
from decimal import Decimal
import stripe

from .admin import OrderAdmin, StripeWebhookEventAdmin
from .models import (
    Artwork,
    ArtworkImage,
    Category,
    AboutSection,
    PastCommission,
    Order,
    OrderItem,
    StockReservation,
    StripeWebhookEvent,
)

CONTACT_FORM_TOKEN_SALT = "store.contact.form"


def contact_form_post_data(client, **overrides):
    response = client.get(reverse("contact"))
    token_payload = signing.loads(
        response.context["contact_form_token"],
        salt=CONTACT_FORM_TOKEN_SALT,
    )
    token_payload["issued_at"] = timezone.now().timestamp() - 10
    data = {
        "name": "Alex",
        "email": "alex@example.test",
        "inquiry_type": "general",
        "project_size": "",
        "budget": "",
        "timeframe": "",
        "message": "I have a question about your artwork.",
        "contact_form_token": signing.dumps(
            token_payload,
            salt=CONTACT_FORM_TOKEN_SALT,
        ),
    }
    data.update(overrides)
    return data


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="website@example.test",
    CONTACT_EMAIL="contact@example.test",
)
class ContactFormSpamProtectionTests(TestCase):
    def setUp(self):
        caches["contact_rate_limit"].clear()

    def post_valid_enquiry(self, **overrides):
        return self.client.post(
            reverse("contact"),
            contact_form_post_data(self.client, **overrides),
        )

    def test_form_renders_signed_token_honeypot_and_csrf_token(self):
        response = self.client.get(reverse("contact"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["contact_form_token"])
        self.assertContains(response, 'name="company_website"')
        self.assertContains(response, 'class="contact-honeypot"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')

    def test_valid_enquiry_is_emailed_to_the_configured_recipient(self):
        response = self.post_valid_enquiry()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["sent"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["contact@example.test"])
        self.assertIn("Other / general enquiry from Alex", mail.outbox[0].subject)
        self.assertIn("From: Alex (alex@example.test)", mail.outbox[0].body)

    def test_honeypot_submission_is_rejected_and_logged_without_form_data(self):
        with self.assertLogs("store.contact", level="WARNING") as captured:
            response = self.post_valid_enquiry(
                company_website="https://spam.example",
            )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.context["sent"])
        self.assertEqual(mail.outbox, [])
        self.assertIn("reason=honeypot", "\n".join(captured.output))
        self.assertNotIn("alex@example.test", "\n".join(captured.output))

    def test_submission_before_minimum_form_age_is_rejected(self):
        form_response = self.client.get(reverse("contact"))
        data = {
            "name": "Alex",
            "email": "alex@example.test",
            "inquiry_type": "general",
            "message": "I have a question about your artwork.",
            "contact_form_token": form_response.context["contact_form_token"],
        }

        with override_settings(CONTACT_FORM_MIN_SUBMISSION_SECONDS=60):
            response = self.client.post(reverse("contact"), data)

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context["form"].non_field_errors())
        self.assertEqual(mail.outbox, [])

    def test_malformed_form_token_is_rejected(self):
        with self.assertLogs("store.contact", level="WARNING") as captured:
            response = self.post_valid_enquiry(
                contact_form_token="tampered-token",
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("invalid_or_expired_form_token", "\n".join(captured.output))
        self.assertEqual(mail.outbox, [])

    @override_settings(
        CONTACT_FORM_MIN_SUBMISSION_SECONDS=0,
        CONTACT_FORM_RATE_LIMIT=2,
        CONTACT_FORM_RATE_WINDOW_SECONDS=3600,
    )
    def test_repeated_submissions_are_rate_limited(self):
        first = self.post_valid_enquiry()
        second = self.post_valid_enquiry()
        with self.assertLogs("store.contact", level="WARNING"):
            third = self.post_valid_enquiry()

        self.assertTrue(first.context["sent"])
        self.assertTrue(second.context["sent"])
        self.assertEqual(third.status_code, 429)
        self.assertFalse(third.context["sent"])
        self.assertEqual(len(mail.outbox), 2)

    def test_invalid_email_is_rejected(self):
        response = self.post_valid_enquiry(email="not-an-email")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["sent"])
        self.assertIn("email", response.context["form"].errors)
        self.assertEqual(mail.outbox, [])

    def test_missing_required_fields_are_rejected(self):
        data = contact_form_post_data(self.client)
        del data["name"]
        del data["email"]
        del data["message"]
        response = self.client.post(reverse("contact"), data)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["sent"])
        self.assertTrue({"name", "email", "message"} <= set(response.context["form"].errors))
        self.assertEqual(mail.outbox, [])

    def test_excessively_long_inputs_are_rejected(self):
        response = self.post_valid_enquiry(
            name="A" * 101,
            project_size="A" * 121,
            message="A" * 5001,
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["sent"])
        self.assertTrue(
            {"name", "project_size", "message"}
            <= set(response.context["form"].errors)
        )
        self.assertEqual(mail.outbox, [])

    def test_urls_and_html_like_message_content_are_kept_as_plain_text(self):
        message = '<script>alert("x")</script> See https://example.test/portfolio'
        response = self.post_valid_enquiry(message=message)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["sent"])
        self.assertIn(message, mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].content_subtype, "plain")
        self.assertNotContains(response, "<script>")

    def test_html_like_content_is_escaped_when_a_bound_form_is_rendered(self):
        response = self.post_valid_enquiry(
            email="invalid",
            message="<img src=x onerror=alert(1)>",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "&lt;img")
        self.assertNotContains(response, "<img src=x")
        self.assertEqual(mail.outbox, [])

    def test_name_control_characters_cannot_inject_email_headers(self):
        response = self.post_valid_enquiry(
            name="Alex\r\nBcc: victim@example.test",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("name", response.context["form"].errors)
        self.assertEqual(mail.outbox, [])

    def test_email_delivery_failure_is_reported_without_logging_customer_data(self):
        with patch(
            "store.views.send_mail",
            side_effect=smtplib.SMTPException("delivery failed"),
        ), self.assertLogs("store.contact", level="ERROR") as captured:
            response = self.post_valid_enquiry()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.context["sent"])
        self.assertIn("could not be sent", response.content.decode())
        self.assertNotIn("Alex", "\n".join(captured.output))
        self.assertNotIn("alex@example.test", "\n".join(captured.output))

    @override_settings(CONTACT_EMAIL="")
    def test_missing_email_configuration_does_not_report_success(self):
        response = self.post_valid_enquiry()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.context["sent"])
        self.assertEqual(mail.outbox, [])

    def test_csrf_protection_is_required_for_enquiry_posts(self):
        client = Client(enforce_csrf_checks=True)
        form_response = client.get(reverse("contact"))
        data = {
            "name": "Alex",
            "email": "alex@example.test",
            "inquiry_type": "general",
            "message": "I have a question about your artwork.",
            "contact_form_token": form_response.context["contact_form_token"],
        }

        response = client.post(reverse("contact"), data)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(mail.outbox, [])


class StorePageTests(TestCase):

    def setUp(self):
        self.category = Category.objects.create(
            name="Paintings"
        )

        self.artwork = Artwork.objects.create(
            title="Ikigai",
            description="A painting inspired by Japanese philosophy.",
            price="45.00",
            category=self.category,
            available=True,
            featured=True,
            stock=1
        )

        self.about = AboutSection.objects.create(
            heading="About Me",
            paragraph_1="I am an artist.",
            paragraph_2="I create meaningful artwork."
        )

    def test_homepage_loads_successfully(self):
        response = self.client.get(reverse("index"))

        self.assertEqual(response.status_code, 200)

    def test_homepage_displays_featured_artwork(self):
        response = self.client.get(reverse("index"))

        self.assertEqual(response.context["featured"], self.artwork)

    def test_homepage_displays_about_section(self):
        response = self.client.get(reverse("index"))

        self.assertEqual(response.context["about"], self.about)

    def test_homepage_links_to_commission_enquiry(self):
        response = self.client.get(reverse("index"))

        self.assertContains(
            response,
            f'{reverse("contact")}?enquiry_type=commission',
        )

    def test_contact_page_displays_visible_past_commissions(self):
        PastCommission.objects.create(
            title="Portrait Commission",
            description="A custom portrait in the artist's style.",
        )
        PastCommission.objects.create(
            title="Hidden Commission",
            description="Not currently listed.",
            is_visible=False,
        )

        response = self.client.get(
            reverse("contact"),
            {"enquiry_type": "commission"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Portrait Commission")
        self.assertNotContains(response, "Hidden Commission")
        self.assertContains(response, "Past Commissions")
        self.assertNotContains(response, "Choose an offering")
        self.assertEqual(response.context["form"]["inquiry_type"].value(), "commission")

    def test_past_commission_can_be_displayed_without_title_or_description(self):
        PastCommission.objects.create(
            image_url="https://example.test/commission-art.jpg",
        )

        response = self.client.get(reverse("contact"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'src="https://example.test/commission-art.jpg"')
        self.assertContains(response, 'alt="Past commission artwork"')
        self.assertContains(response, "data-commission-artwork")
        self.assertTrue(PastCommission._meta.get_field("title").blank)
        self.assertTrue(PastCommission._meta.get_field("description").blank)

    def test_past_commissions_are_manageable_in_admin(self):
        commission = PastCommission.objects.create(
            image_url="https://example.test/commission-art.jpg",
        )
        admin_user = get_user_model().objects.create_superuser(
            username="admin",
            email="admin@example.test",
            password="test-password",
        )
        self.client.force_login(admin_user)

        response = self.client.get(
            reverse("admin:store_pastcommission_changelist")
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Untitled commission")
        self.assertIn(commission, PastCommission.objects.all())

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="website@example.test",
        CONTACT_EMAIL="contact@example.test",
    )
    def test_contact_form_sends_general_and_commission_details(self):
        data = contact_form_post_data(
            self.client,
            inquiry_type="commission",
            project_size="A4",
            budget="To be discussed",
            timeframe="Spring",
            message="I would like to discuss a portrait.",
        )
        response = self.client.post(
            reverse("contact"),
            data,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["sent"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Commission enquiry", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, ["contact@example.test"])
        self.assertIn("Preferred size or format: A4", mail.outbox[0].body)
        self.assertIn("Approximate budget: To be discussed", mail.outbox[0].body)
        self.assertIn("I would like to discuss a portrait.", mail.outbox[0].body)

    def test_store_page_loads_successfully(self):
        response = self.client.get(reverse("store"))

        self.assertEqual(response.status_code, 200)

    def test_store_page_displays_artwork(self):
        response = self.client.get(reverse("store"))

        self.assertIn(self.artwork, response.context["artworks"])

    def test_store_categories_are_dynamic_and_empty_categories_are_omitted(self):
        drawing_category = Category.objects.create(name="Drawings")
        empty_category = Category.objects.create(name="Empty category")
        Artwork.objects.create(
            title="Study",
            price="20.00",
            category=drawing_category,
        )

        response = self.client.get(reverse("store"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'data-filter="{drawing_category.pk}"',
        )
        self.assertContains(response, ">Drawings</button>")
        self.assertNotContains(response, "Empty category")
        self.assertNotContains(response, 'data-filter="original"')
        self.assertNotIn(empty_category, response.context["categories"])

    def test_store_uses_display_order_inside_each_availability_group(self):
        later = Artwork.objects.create(
            title="Later available",
            price="20.00",
            category=self.category,
            display_order=20,
        )
        earlier = Artwork.objects.create(
            title="Earlier available",
            price="20.00",
            category=self.category,
            display_order=10,
        )
        tied_older = Artwork.objects.create(
            title="Older tied artwork",
            price="20.00",
            category=self.category,
            display_order=5,
        )
        tied_newer = Artwork.objects.create(
            title="Newer tied artwork",
            price="20.00",
            category=self.category,
            display_order=5,
        )
        now = timezone.now()
        Artwork.objects.filter(pk=tied_older.pk).update(
            created_at=now - timedelta(days=1),
        )
        Artwork.objects.filter(pk=tied_newer.pk).update(created_at=now)
        sold_later = Artwork.objects.create(
            title="Later sold out",
            price="20.00",
            category=self.category,
            available=True,
            stock=0,
            display_order=20,
        )
        sold_earlier = Artwork.objects.create(
            title="Earlier sold out",
            price="20.00",
            category=self.category,
            available=True,
            stock=0,
            display_order=10,
        )
        not_offered = Artwork.objects.create(
            title="Not offered",
            price="20.00",
            category=self.category,
            available=False,
            display_order=0,
        )

        response = self.client.get(reverse("store"))
        content = response.content.decode()

        self.assertLess(content.index(earlier.title), content.index(later.title))
        self.assertLess(content.index(tied_newer.title), content.index(tied_older.title))
        self.assertLess(content.index(sold_earlier.title), content.index(sold_later.title))
        self.assertLess(content.index(later.title), content.index(sold_earlier.title))
        self.assertLess(content.index(sold_later.title), content.index(not_offered.title))
        self.assertEqual(Artwork._meta.get_field("display_order").default, 0)
        self.assertIn(self.artwork, response.context["artworks"])

    def test_additional_images_are_rendered_without_changing_primary_urls(self):
        self.artwork.image_url = "https://images.example.test/primary.jpg"
        self.artwork.hover_video_url = "https://images.example.test/process.mp4"
        self.artwork.save()
        second_image = ArtworkImage.objects.create(
            artwork=self.artwork,
            image_url="https://images.example.test/side-view.jpg",
            display_order=20,
        )
        first_image = ArtworkImage.objects.create(
            artwork=self.artwork,
            image_url="https://images.example.test/detail.jpg",
            display_order=10,
        )

        response = self.client.get(reverse("store"))
        content = response.content.decode()

        self.assertContains(response, 'src="https://images.example.test/primary.jpg"')
        self.assertContains(response, 'data-hover-video="https://images.example.test/process.mp4"')
        self.assertLess(content.index(first_image.image_url), content.index(second_image.image_url))
        self.assertContains(response, "A painting inspired by Japanese philosophy.")
        self.assertNotContains(response, 'class="art-description"')
        self.artwork.refresh_from_db()
        self.assertEqual(self.artwork.image_url, "https://images.example.test/primary.jpg")
        self.assertEqual(self.artwork.hover_video_url, "https://images.example.test/process.mp4")

    def test_artwork_description_is_escaped_in_details_template(self):
        self.artwork.description = "<img src=x onerror=alert(1)>"
        self.artwork.save(update_fields=["description"])

        response = self.client.get(reverse("store"))

        self.assertContains(response, "&lt;img src=x onerror=alert(1)&gt;")
        self.assertNotContains(response, '<img src=x onerror=alert(1)>')

    def test_artwork_admin_manages_order_and_additional_images(self):
        admin_user = get_user_model().objects.create_superuser(
            username="admin",
            email="admin@example.test",
            password="test-password",
        )
        self.client.force_login(admin_user)

        changelist = self.client.get(reverse("admin:store_artwork_changelist"))
        change_form = self.client.get(
            reverse("admin:store_artwork_change", args=[self.artwork.pk])
        )

        self.assertEqual(changelist.status_code, 200)
        self.assertContains(changelist, "display_order")
        self.assertEqual(change_form.status_code, 200)
        self.assertContains(change_form, "display_order")
        self.assertContains(change_form, "Additional images")
        self.assertContains(change_form, "image_url")

    def test_store_groups_artwork_by_availability(self):
        sold_out = Artwork.objects.create(
            title="Sold Painting",
            price="30.00",
            category=self.category,
            available=True,
            stock=0,
        )
        not_offered = Artwork.objects.create(
            title="Unavailable Painting",
            price="35.00",
            category=self.category,
            available=False,
            stock=2,
        )

        response = self.client.get(reverse("store"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [section["heading"] for section in response.context["artwork_sections"]],
            ["Available Artwork", "Sold Out", "Not Currently Offered"],
        )
        content = response.content.decode()
        self.assertLess(content.index("Ikigai"), content.index("Sold Painting"))
        self.assertLess(content.index("Sold Painting"), content.index("Unavailable Painting"))
        self.assertContains(response, "Sold Out")
        self.assertContains(response, "Not Currently Available")
        self.assertContains(response, "Sold Painting")
        self.assertContains(response, "Unavailable Painting")
        self.assertNotContains(response, "Available Artwork")
        self.assertNotContains(response, "Not Currently Offered")
        self.assertContains(response, f'data-artwork-id="{self.artwork.id}"')
        self.assertNotContains(
            response,
            f'data-artwork-id="{sold_out.id}"',
        )
        self.assertNotContains(
            response,
            f'data-artwork-id="{not_offered.id}"',
        )

    def test_add_to_cart_rejects_sold_out_artwork(self):
        self.artwork.stock = 0
        self.artwork.save()

        response = self.client.post(
            reverse("add_to_cart", args=[self.artwork.id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["success"])
        self.assertNotIn(str(self.artwork.id), self.client.session.get("cart", {}))

    def test_add_to_cart_allows_available_artwork(self):
        response = self.client.post(
            reverse("add_to_cart", args=[self.artwork.id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        self.assertEqual(self.client.session["cart"][str(self.artwork.id)], 1)

    def test_add_to_cart_rejects_artwork_not_offered_for_sale(self):
        self.artwork.available = False
        self.artwork.save()

        response = self.client.post(
            reverse("add_to_cart", args=[self.artwork.id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["success"])
        self.assertNotIn(str(self.artwork.id), self.client.session.get("cart", {}))

    def test_checkout_cancellation_page_preserves_cart_and_reservation(self):
        session = self.client.session
        session["cart"] = {str(self.artwork.pk): 1}
        session.save()

        order = Order.objects.create(
            subtotal="45.00",
            shipping_cost="4.99",
            total="49.99",
        )
        reservation = StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() + timedelta(minutes=30),
        )

        response = self.client.get(reverse("checkout_cancel"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "store/checkout_cancel.html")
        self.assertContains(response, "no successful payment has been confirmed")
        self.assertContains(response, reverse("cart"))
        self.assertEqual(
            self.client.session["cart"],
            {str(self.artwork.pk): 1},
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, StockReservation.ACTIVE)


class StockReservationTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name="Paintings")
        self.artwork = Artwork.objects.create(
            title="Reserved painting",
            price="60.00",
            category=self.category,
            available=True,
            stock=2,
        )
        self.session = self.client.session
        self.session["cart"] = {str(self.artwork.pk): 1}
        self.session.save()

    @override_settings(
        STRIPE_PRIVATE_KEY="sk_test_mock",
        STRIPE_WEBHOOK_SECRET="whsec_test_mock",
    )
    @patch("store.views.stripe.checkout.Session.create")
    def test_checkout_creates_order_and_active_reservation(self, create_session):
        create_session.return_value = type(
            "Session",
            (),
            {
                "id": "cs_test_123",
                "url": "https://checkout.stripe.test/session",
            },
        )()

        response = self.client.post(reverse("checkout"))

        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        reservation = StockReservation.objects.get(order=order)
        self.assertEqual(reservation.artwork, self.artwork)
        self.assertEqual(reservation.quantity, 1)
        self.assertEqual(reservation.status, StockReservation.ACTIVE)
        self.assertEqual(order.stripe_session_id, "cs_test_123")
        self.assertEqual(order.subtotal, 60)
        self.assertEqual(order.shipping_cost, Decimal("4.99"))
        self.assertEqual(order.total, Decimal("64.99"))
        create_session.assert_called_once()
        session_kwargs = create_session.call_args.kwargs
        self.assertIn("expires_at", session_kwargs)

    @override_settings(STRIPE_PRIVATE_KEY="sk_test_mock")
    def test_checkout_rejects_insufficient_available_stock(self):
        self.artwork.stock = 1
        self.artwork.save(update_fields=["stock"])
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            stripe_session_id="cs_existing",
        )
        StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        response = self.client.post(reverse("checkout"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Order.objects.count(), 1)

    @override_settings(
        STRIPE_PRIVATE_KEY="sk_test_mock",
        STRIPE_WEBHOOK_SECRET="whsec_test_mock",
    )
    @patch("store.views.stripe.checkout.Session.create")
    def test_expired_reservation_is_excluded_before_cleanup(self, create_session):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
        )
        self.artwork.stock = 1
        self.artwork.save(update_fields=["stock"])
        StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        create_session.return_value = type(
            "Session",
            (),
            {
                "id": "cs_test_124",
                "url": "https://checkout.stripe.test/session",
            },
        )()

        response = self.client.post(reverse("checkout"))

        self.assertEqual(response.status_code, 302)
        create_session.assert_called_once()

    @override_settings(
        STRIPE_PRIVATE_KEY="sk_test_mock",
    )
    @patch("store.views.stripe.checkout.Session.create")
    def test_stripe_creation_failure_releases_reservation_and_cancels_order(
        self,
        create_session,
    ):
        create_session.side_effect = stripe.StripeError("Stripe unavailable")

        response = self.client.post(reverse("checkout"))

        self.assertEqual(response.status_code, 502)
        order = Order.objects.get()
        reservation = StockReservation.objects.get(order=order)
        self.assertEqual(reservation.status, StockReservation.RELEASED)
        self.assertIsNotNone(reservation.released_at)
        self.assertEqual(order.payment_status, "cancelled")
        self.assertEqual(order.fulfillment_status, "cancelled")

    @override_settings(
        STRIPE_WEBHOOK_SECRET="whsec_test_mock",
    )
    @patch("store.views.stripe.Webhook.construct_event")
    def test_success_webhook_deducts_stock_and_consumes_reservation_once(
        self,
        construct_event,
    ):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            stripe_session_id="cs_test_success",
        )
        OrderItem.objects.create(
            order=order,
            artwork=self.artwork,
            artwork_title=self.artwork.title,
            quantity=1,
            unit_price=self.artwork.price,
        )
        reservation = StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        session = {
            "id": "cs_test_success",
            "metadata": {"order_id": str(order.pk)},
            "payment_status": "paid",
            "amount_total": 6499,
            "currency": "gbp",
            "customer_details": {"name": "Alex", "email": "alex@example.test"},
            "shipping_details": {
                "address": {
                    "line1": "1 Gallery Road",
                    "city": "London",
                    "postal_code": "SW1A 1AA",
                    "country": "GB",
                }
            },
        }
        construct_event.return_value = {
            "id": "evt_success",
            "type": "checkout.session.completed",
            "data": {"object": session},
        }

        first = self.client.post(
            reverse("stripe_webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="test-signature",
        )
        second = self.client.post(
            reverse("stripe_webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="test-signature",
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        order.refresh_from_db()
        reservation.refresh_from_db()
        self.artwork.refresh_from_db()
        self.assertEqual(order.payment_status, "paid")
        self.assertEqual(order.fulfillment_status, "processing")
        self.assertEqual(order.customer_name, "Alex")
        self.assertEqual(reservation.status, StockReservation.CONSUMED)
        self.assertIsNotNone(reservation.consumed_at)
        self.assertEqual(self.artwork.stock, 1)
        self.assertTrue(
            StripeWebhookEvent.objects.filter(event_id="evt_success").exists()
        )

    @override_settings(
        STRIPE_WEBHOOK_SECRET="whsec_test_mock",
        DEFAULT_FROM_EMAIL="gallery@example.test",
        CONTACT_EMAIL="orders@example.test",
    )
    @patch("store.views.stripe.Webhook.construct_event")
    def test_stripe_event_object_completes_payment_and_is_idempotent(
        self,
        construct_event,
    ):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            stripe_session_id="cs_sdk_success",
        )
        OrderItem.objects.create(
            order=order,
            artwork=self.artwork,
            artwork_title=self.artwork.title,
            quantity=1,
            unit_price=self.artwork.price,
        )
        reservation = StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        construct_event.return_value = stripe.Event.construct_from(
            {
                "id": "evt_sdk_success",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": "cs_sdk_success",
                        "metadata": {"order_id": str(order.pk)},
                        "payment_status": "paid",
                        "amount_total": 6499,
                        "currency": "gbp",
                        "customer_details": {
                            "name": "Alex",
                            "email": "alex@example.test",
                            "phone": "+441234567890",
                        },
                        "shipping_details": {
                            "address": {
                                "line1": "1 Gallery Road",
                                "line2": "Flat 2",
                                "city": "London",
                                "postal_code": "SW1A 1AA",
                                "country": "GB",
                            }
                        },
                        "payment_intent": {"id": "pi_sdk_success"},
                    }
                },
            },
            "sk_test",
        )

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            first = self.client.post(
                reverse("stripe_webhook"),
                data=b"{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="test-signature",
            )
            second = self.client.post(
                reverse("stripe_webhook"),
                data=b"{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="test-signature",
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(callbacks), 1)
        order.refresh_from_db()
        reservation.refresh_from_db()
        self.artwork.refresh_from_db()
        self.assertEqual(order.payment_status, "paid")
        self.assertEqual(order.fulfillment_status, "processing")
        self.assertEqual(order.customer_name, "Alex")
        self.assertEqual(order.customer_email, "alex@example.test")
        self.assertEqual(order.customer_phone, "+441234567890")
        self.assertEqual(order.shipping_address, "1 Gallery Road")
        self.assertEqual(order.shipping_address_2, "Flat 2")
        self.assertEqual(order.shipping_city, "London")
        self.assertEqual(order.shipping_postcode, "SW1A 1AA")
        self.assertEqual(order.shipping_country, "GB")
        self.assertEqual(order.stripe_payment_intent_id, "pi_sdk_success")
        self.assertEqual(reservation.status, StockReservation.CONSUMED)
        self.assertEqual(self.artwork.stock, 1)
        self.assertEqual(
            StripeWebhookEvent.objects.filter(event_id="evt_sdk_success").count(),
            1,
        )
        self.assertEqual(len(mail.outbox), 2)
        customer_email, business_email = mail.outbox
        self.assertEqual(
            customer_email.subject,
            f"Order Confirmation — Harley Nemeth Art (Order #{order.pk})",
        )
        self.assertEqual(customer_email.to, ["alex@example.test"])
        self.assertIn(f"order #{order.pk}", customer_email.body)
        self.assertIn("1 x Reserved painting", customer_email.body)
        self.assertIn("£60.00 each", customer_email.body)
        self.assertIn("line total £60.00", customer_email.body)
        self.assertIn("Subtotal: £60.00", customer_email.body)
        self.assertIn("Shipping: £4.99", customer_email.body)
        self.assertIn("Total paid: £64.99", customer_email.body)
        self.assertIn("1 Gallery Road", customer_email.body)
        self.assertIn("Flat 2", customer_email.body)
        self.assertIn("London", customer_email.body)
        self.assertIn("SW1A 1AA", customer_email.body)
        self.assertIn("GB", customer_email.body)
        self.assertIn("orders@example.test", customer_email.body)
        self.assertEqual(
            business_email.subject,
            f"New Order #{order.pk} — £64.99",
        )
        self.assertEqual(business_email.to, ["orders@example.test"])
        self.assertIn("Payment status: paid", business_email.body)
        self.assertIn("Fulfillment status: processing", business_email.body)
        self.assertIn("Stripe session ID: cs_sdk_success", business_email.body)
        self.assertIn(
            "Stripe payment intent ID: pi_sdk_success",
            business_email.body,
        )
        self.assertIn("Customer phone: +441234567890", business_email.body)
        self.assertIn("1 Gallery Road", business_email.body)
        self.assertIn("Total paid: £64.99", business_email.body)

    @override_settings(
        STRIPE_WEBHOOK_SECRET="whsec_test_mock",
        DEFAULT_FROM_EMAIL="gallery@example.test",
        CONTACT_EMAIL="orders@example.test",
    )
    @patch("store.views.stripe.Webhook.construct_event")
    def test_collected_information_shipping_is_saved_and_included_in_emails(
        self,
        construct_event,
    ):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            stripe_session_id="cs_modern_shipping",
        )
        OrderItem.objects.create(
            order=order,
            artwork=self.artwork,
            artwork_title=self.artwork.title,
            quantity=1,
            unit_price=self.artwork.price,
        )
        StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        construct_event.return_value = stripe.Event.construct_from(
            {
                "id": "evt_modern_shipping",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": "cs_modern_shipping",
                        "metadata": {"order_id": str(order.pk)},
                        "payment_status": "paid",
                        "amount_total": 6499,
                        "currency": "gbp",
                        "customer_details": {
                            "name": "",
                            "email": "recipient@example.test",
                        },
                        "collected_information": {
                            "shipping_details": {
                                "name": "Shipping Recipient",
                                "address": {
                                    "line1": "42 New Stripe Road",
                                    "line2": "Suite 5",
                                    "city": "London",
                                    "postal_code": "SW1A 2AA",
                                    "country": "GB",
                                },
                            }
                        },
                    }
                },
            },
            "sk_test",
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("stripe_webhook"),
                data=b"{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="test-signature",
            )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.customer_name, "Shipping Recipient")
        self.assertEqual(order.shipping_address, "42 New Stripe Road")
        self.assertEqual(order.shipping_address_2, "Suite 5")
        self.assertEqual(order.shipping_city, "London")
        self.assertEqual(order.shipping_postcode, "SW1A 2AA")
        self.assertEqual(order.shipping_country, "GB")
        self.assertEqual(len(mail.outbox), 2)
        for email in mail.outbox:
            self.assertIn("42 New Stripe Road", email.body)
            self.assertIn("Suite 5", email.body)
            self.assertIn("London", email.body)
            self.assertIn("SW1A 2AA", email.body)
            self.assertIn("GB", email.body)

    @override_settings(
        STRIPE_WEBHOOK_SECRET="whsec_test_mock",
        DEFAULT_FROM_EMAIL="gallery@example.test",
        CONTACT_EMAIL="orders@example.test",
    )
    @patch("store.views.stripe.Webhook.construct_event")
    def test_expiry_event_releases_reservation_and_is_repeatable(
        self,
        construct_event,
    ):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            stripe_session_id="cs_test_expired",
        )
        reservation = StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        construct_event.return_value = {
            "id": "evt_expired",
            "type": "checkout.session.expired",
            "data": {
                "object": {
                    "id": "cs_test_expired",
                    "metadata": {"order_id": str(order.pk)},
                }
            },
        }

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            first = self.client.post(
                reverse("stripe_webhook"),
                data=b"{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="test-signature",
            )
            second = self.client.post(
                reverse("stripe_webhook"),
                data=b"{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="test-signature",
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(callbacks, [])
        self.assertEqual(mail.outbox, [])
        order.refresh_from_db()
        reservation.refresh_from_db()
        self.assertEqual(order.payment_status, "expired")
        self.assertEqual(order.fulfillment_status, "cancelled")
        self.assertEqual(reservation.status, StockReservation.RELEASED)
        self.assertEqual(
            StockReservation.objects.filter(status=StockReservation.RELEASED).count(),
            1,
        )

    @override_settings(STRIPE_WEBHOOK_SECRET="whsec_test_mock")
    @patch("store.views.stripe.Webhook.construct_event")
    def test_stripe_event_object_expiry_releases_active_reservation(
        self,
        construct_event,
    ):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            stripe_session_id="cs_sdk_expired",
        )
        reservation = StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        construct_event.return_value = stripe.Event.construct_from(
            {
                "id": "evt_sdk_expired",
                "type": "checkout.session.expired",
                "data": {
                    "object": {
                        "id": "cs_sdk_expired",
                        "metadata": {"order_id": str(order.pk)},
                    }
                },
            },
            "sk_test",
        )

        response = self.client.post(
            reverse("stripe_webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="test-signature",
        )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        reservation.refresh_from_db()
        self.assertEqual(order.payment_status, "expired")
        self.assertEqual(order.fulfillment_status, "cancelled")
        self.assertEqual(reservation.status, StockReservation.RELEASED)
        self.assertIsNotNone(reservation.released_at)

    @override_settings(STRIPE_WEBHOOK_SECRET="whsec_test_mock")
    @patch("store.views.stripe.Webhook.construct_event")
    def test_late_expiry_never_releases_paid_order(self, construct_event):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            payment_status="paid",
            fulfillment_status="processing",
            stripe_session_id="cs_test_paid",
        )
        reservation = StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            status=StockReservation.CONSUMED,
            consumed_at=timezone.now(),
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        construct_event.return_value = {
            "id": "evt_late_expired",
            "type": "checkout.session.expired",
            "data": {
                "object": {
                    "id": "cs_test_paid",
                    "metadata": {"order_id": str(order.pk)},
                }
            },
        }

        response = self.client.post(
            reverse("stripe_webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="test-signature",
        )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        reservation.refresh_from_db()
        self.assertEqual(order.payment_status, "paid")
        self.assertEqual(reservation.status, StockReservation.CONSUMED)

    @override_settings(STRIPE_WEBHOOK_SECRET="whsec_test_mock")
    @patch("store.views.stripe.Webhook.construct_event")
    def test_invalid_amount_does_not_record_or_update_order(self, construct_event):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            stripe_session_id="cs_test_mismatch",
        )
        StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        construct_event.return_value = {
            "id": "evt_mismatch",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_mismatch",
                    "metadata": {"order_id": str(order.pk)},
                    "payment_status": "paid",
                    "amount_total": 6498,
                    "currency": "gbp",
                }
            },
        }

        response = self.client.post(
            reverse("stripe_webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="test-signature",
        )

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertFalse(
            StripeWebhookEvent.objects.filter(event_id="evt_mismatch").exists()
        )

    @override_settings(STRIPE_WEBHOOK_SECRET="whsec_test_mock")
    @patch(
        "store.views.stripe.Webhook.construct_event",
        side_effect=stripe.SignatureVerificationError(
            "Invalid signature",
            "test-signature",
        ),
    )
    def test_invalid_webhook_signature_is_rejected(self, construct_event):
        response = self.client.post(
            reverse("stripe_webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="test-signature",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(StripeWebhookEvent.objects.exists())

    @override_settings(
        STRIPE_WEBHOOK_SECRET="whsec_test_mock",
        DEFAULT_FROM_EMAIL="gallery@example.test",
        CONTACT_EMAIL="orders@example.test",
    )
    @patch("store.views.stripe.Webhook.construct_event")
    def test_late_paid_event_after_reservation_release_is_put_on_hold(
        self,
        construct_event,
    ):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            stripe_session_id="cs_test_late",
        )
        OrderItem.objects.create(
            order=order,
            artwork=self.artwork,
            artwork_title=self.artwork.title,
            quantity=1,
            unit_price=self.artwork.price,
        )
        reservation = StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=1,
            status=StockReservation.RELEASED,
            released_at=timezone.now(),
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        construct_event.return_value = {
            "id": "evt_late_success",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_late",
                    "metadata": {"order_id": str(order.pk)},
                    "payment_status": "paid",
                    "amount_total": 6499,
                    "currency": "gbp",
                    "customer_details": {
                        "name": "Alex",
                        "email": "alex@example.test",
                        "phone": "+441234567890",
                    },
                    "shipping_details": {
                        "address": {
                            "line1": "1 Gallery Road",
                            "city": "London",
                            "postal_code": "SW1A 1AA",
                            "country": "GB",
                        }
                    },
                }
            },
        }

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            response = self.client.post(
                reverse("stripe_webhook"),
                data=b"{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="test-signature",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(callbacks), 1)
        order.refresh_from_db()
        reservation.refresh_from_db()
        self.artwork.refresh_from_db()
        self.assertEqual(order.payment_status, "paid")
        self.assertEqual(order.fulfillment_status, "on_hold")
        self.assertEqual(reservation.status, StockReservation.RELEASED)
        self.assertEqual(self.artwork.stock, 2)
        self.assertEqual(len(mail.outbox), 2)
        customer_email, business_email = mail.outbox
        self.assertIn("manual stock review", customer_email.body)
        self.assertIn("Your payment is confirmed", customer_email.body)
        self.assertEqual(
            business_email.subject,
            f"[ACTION REQUIRED - ON HOLD] New Order #{order.pk} — £64.99",
        )
        self.assertIn("Fulfillment status: on_hold", business_email.body)

    @override_settings(
        STRIPE_WEBHOOK_SECRET="whsec_test_mock",
        DEFAULT_FROM_EMAIL="gallery@example.test",
        CONTACT_EMAIL="orders@example.test",
    )
    @patch("store.views.stripe.Webhook.construct_event")
    def test_order_email_smtp_failure_does_not_fail_paid_webhook(
        self,
        construct_event,
    ):
        order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            stripe_session_id="cs_test_email_failure",
        )
        construct_event.return_value = {
            "id": "evt_email_failure",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_email_failure",
                    "metadata": {"order_id": str(order.pk)},
                    "payment_status": "paid",
                    "amount_total": 6499,
                    "currency": "gbp",
                    "customer_details": {
                        "name": "Private Customer",
                        "email": "private@example.test",
                    },
                }
            },
        }

        with (
            patch(
                "store.views.send_mail",
                side_effect=smtplib.SMTPException("delivery failed"),
            ),
            self.assertLogs("store.views", level="ERROR") as captured,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
        ):
            response = self.client.post(
                reverse("stripe_webhook"),
                data=b"{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="test-signature",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(len(captured.output), 2)
        self.assertNotIn("Private Customer", "\n".join(captured.output))
        self.assertNotIn("private@example.test", "\n".join(captured.output))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "paid")

    def test_cleanup_command_is_repeatable_and_cannot_release_paid_reservation(self):
        expired_order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
        )
        expired_reservation = StockReservation.objects.create(
            order=expired_order,
            artwork=self.artwork,
            quantity=1,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        paid_order = Order.objects.create(
            subtotal="60.00",
            shipping_cost="4.99",
            total="64.99",
            payment_status="paid",
        )
        paid_reservation = StockReservation.objects.create(
            order=paid_order,
            artwork=self.artwork,
            quantity=1,
            status=StockReservation.CONSUMED,
            consumed_at=timezone.now(),
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        output = StringIO()

        call_command(
            "release_expired_stock_reservations",
            stdout=output,
        )
        call_command(
            "release_expired_stock_reservations",
            stdout=output,
        )

        expired_order.refresh_from_db()
        expired_reservation.refresh_from_db()
        paid_reservation.refresh_from_db()
        self.assertEqual(expired_reservation.status, StockReservation.RELEASED)
        self.assertEqual(expired_order.payment_status, "expired")
        self.assertEqual(paid_reservation.status, StockReservation.CONSUMED)


class OrderFulfilmentAdminTests(TestCase):
    def test_bulk_actions_update_fulfilment_and_preserve_existing_ship_date(self):
        order_to_ship = Order.objects.create(
            subtotal="10.00",
            shipping_cost="0.00",
            total="10.00",
        )
        original_shipped_at = timezone.now() - timedelta(days=1)
        previously_shipped_order = Order.objects.create(
            subtotal="20.00",
            shipping_cost="0.00",
            total="20.00",
            shipped_at=original_shipped_at,
        )
        order_admin = OrderAdmin(Order, admin.site)
        selected_orders = Order.objects.filter(
            pk__in=[order_to_ship.pk, previously_shipped_order.pk]
        )

        order_admin.mark_as_shipped(None, selected_orders)

        order_to_ship.refresh_from_db()
        previously_shipped_order.refresh_from_db()
        self.assertEqual(order_to_ship.fulfillment_status, "shipped")
        self.assertIsNotNone(order_to_ship.shipped_at)
        self.assertEqual(previously_shipped_order.fulfillment_status, "shipped")
        self.assertEqual(previously_shipped_order.shipped_at, original_shipped_at)

        order_admin.mark_as_delivered(None, selected_orders)

        order_to_ship.refresh_from_db()
        previously_shipped_order.refresh_from_db()
        self.assertEqual(order_to_ship.fulfillment_status, "delivered")
        self.assertEqual(previously_shipped_order.fulfillment_status, "delivered")

    def test_stripe_webhook_event_admin_is_read_only(self):
        event_admin = StripeWebhookEventAdmin(
            StripeWebhookEvent,
            admin.site,
        )

        self.assertFalse(event_admin.has_add_permission(None))
        self.assertFalse(event_admin.has_change_permission(None))
        self.assertFalse(event_admin.has_delete_permission(None))


class CartQuantityStepperTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name="Paintings")
        self.artwork = Artwork.objects.create(
            title="Stepper artwork",
            price="20.00",
            category=self.category,
            available=True,
            stock=3,
        )
        self.client = Client(enforce_csrf_checks=True)
        self.set_cart(1)
        response = self.client.get(reverse("cart"))
        self.csrf_token = response.cookies["csrftoken"].value

    def set_cart(self, quantity):
        session = self.client.session
        cart = {}
        if quantity is not None:
            cart[str(self.artwork.pk)] = quantity
        session["cart"] = cart
        session.save()

    def update_quantity(self, action, follow=True):
        return self.client.post(
            reverse("update_cart_quantity", args=[self.artwork.pk]),
            {"action": action},
            follow=follow,
            HTTP_X_CSRFTOKEN=self.csrf_token,
        )

    def test_increase_adds_one_and_recalculates_totals(self):
        response = self.update_quantity("increase")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.session["cart"][str(self.artwork.pk)],
            2,
        )
        self.assertEqual(response.context["subtotal"], Decimal("40.00"))
        self.assertEqual(response.context["shipping_cost"], Decimal("4.99"))
        self.assertEqual(response.context["total"], Decimal("44.99"))

    def test_decrease_subtracts_one(self):
        self.set_cart(2)

        response = self.update_quantity("decrease")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.session["cart"][str(self.artwork.pk)],
            1,
        )
        self.assertEqual(response.context["subtotal"], Decimal("20.00"))

    def test_decrease_from_one_removes_cart_line(self):
        response = self.update_quantity("decrease")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(str(self.artwork.pk), self.client.session["cart"])
        self.assertContains(response, "Your cart is empty.")

    def test_remove_action_removes_the_entire_cart_line(self):
        response = self.client.post(
            reverse("remove_from_cart", args=[self.artwork.pk]),
            follow=True,
            HTTP_X_CSRFTOKEN=self.csrf_token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(str(self.artwork.pk), self.client.session["cart"])
        self.assertContains(response, "Your cart is empty.")

    def test_increase_is_rejected_at_physical_stock_limit(self):
        self.artwork.stock = 2
        self.artwork.save(update_fields=["stock"])
        self.set_cart(2)

        response = self.update_quantity("increase")

        self.assertContains(response, "Only 2 item(s) are currently available.")
        self.assertEqual(
            self.client.session["cart"][str(self.artwork.pk)],
            2,
        )
        self.assertContains(response, "Maximum available quantity reached")

    def test_active_reservations_reduce_increase_limit(self):
        order = Order.objects.create(
            subtotal="40.00",
            shipping_cost="4.99",
            total="44.99",
        )
        StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=2,
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        response = self.update_quantity("increase")

        self.assertContains(response, "Only 1 item(s) are currently available.")
        self.assertEqual(
            self.client.session["cart"][str(self.artwork.pk)],
            1,
        )
        self.assertContains(response, "Maximum available quantity reached")

    def test_expired_reservations_do_not_reduce_available_stock(self):
        order = Order.objects.create(
            subtotal="40.00",
            shipping_cost="4.99",
            total="44.99",
        )
        StockReservation.objects.create(
            order=order,
            artwork=self.artwork,
            quantity=2,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.set_cart(1)

        response = self.update_quantity("increase")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.session["cart"][str(self.artwork.pk)],
            2,
        )

    def test_unavailable_artwork_is_reported_and_cannot_be_increased(self):
        self.artwork.available = False
        self.artwork.save(update_fields=["available"])

        response = self.update_quantity("increase")

        self.assertContains(response, "This artwork is currently unavailable.")
        self.assertContains(response, "Currently unavailable.")
        self.assertEqual(
            self.client.session["cart"][str(self.artwork.pk)],
            1,
        )
        self.assertFalse(response.context["can_checkout"])

    def test_stale_session_quantity_is_clamped_to_current_stock(self):
        self.set_cart(8)

        response = self.client.get(reverse("cart"))

        self.assertEqual(response.context["items"][0]["quantity"], 3)
        self.assertEqual(
            self.client.session["cart"][str(self.artwork.pk)],
            3,
        )
        self.assertEqual(response.context["subtotal"], Decimal("60.00"))
        self.assertContains(response, "Maximum available quantity reached")

    def test_invalid_action_and_get_requests_do_not_update_quantity(self):
        get_response = self.client.get(
            reverse("update_cart_quantity", args=[self.artwork.pk])
        )
        invalid_post = self.update_quantity("invalid-action")

        self.assertEqual(get_response.status_code, 405)
        self.assertContains(invalid_post, "Choose a valid quantity action.")
        self.assertEqual(
            self.client.session["cart"][str(self.artwork.pk)],
            1,
        )

    def test_quantity_update_requires_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        session = client.session
        session["cart"] = {str(self.artwork.pk): 1}
        session.save()

        response = client.post(
            reverse("update_cart_quantity", args=[self.artwork.pk]),
            {"action": "increase"},
        )

        self.assertEqual(response.status_code, 403)
