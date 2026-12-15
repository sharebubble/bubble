"""Tests for booking API endpoints and auto-confirmation logic."""

from datetime import timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from guardian.shortcuts import assign_perm, get_users_with_perms
from PIL import Image as PILImage
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from bubble.bookings.models import Booking, BookingStatus, Message
from bubble.bookings.tests.factories import (
    BookingFactory,
    ItemFactory,
    SelfServiceItemFactory,
)
from bubble.core.permissions_config import DefaultGroup
from bubble.items.models import Image, ItemStatus, RentalPeriodType, SalesType
from bubble.users.tests.factories import UserFactory


class BookingAutoConfirmTestCase(APITestCase):
    """
    Test auto-confirmation of bookings for self-service items.

    Auto-confirm only triggers when the offered price exactly matches the
    calculated rental_price (item.price * booking duration in hours).
    Items with no price (borrow/donate) auto-confirm when no offer is needed.
    """

    def setUp(self):
        """Set up test data."""
        self.client = APIClient()

        # Create default group
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        # Create users
        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

        # SelfServiceItemFactory defaults: sales_type=RENT, price=10.00/h
        # Booking duration: 24 h → rental_price = 10.00 * 24 = 240.00
        self.time_to = timezone.now() + timedelta(days=1)
        self.regular_item = ItemFactory(user=self.item_owner, rental_self_service=False)
        self.self_service_item = SelfServiceItemFactory(user=self.item_owner)

    def test_booking_regular_item_stays_pending(self):
        """
        Non-self-service item always stays PENDING regardless of offer matching
        rental_price.
        """
        self.client.force_authenticate(user=self.booking_user)

        # Offer matches rental_price (10.00/h * 24h = 240.00) but item is not
        # self-service, so the booking must remain PENDING.
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.regular_item.id),
                "offer": "240.00",
                "time_to": self.time_to,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.data["status"] == BookingStatus.PENDING

        booking = Booking.objects.get(id=response.data["id"])
        assert booking.status == BookingStatus.PENDING

    def test_booking_self_service_item_auto_confirms_at_exact_price(self):
        """
        Self-service booking is auto-confirmed when offer == rental_price.
        rental_price = item.price (10.00/h) * 24 h = 240.00.
        """
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.self_service_item.id),
                "offer": "240.00",
                "time_to": self.time_to,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED

        booking = Booking.objects.get(id=response.data["id"])
        assert booking.status == BookingStatus.CONFIRMED

    def test_booking_self_service_item_stays_pending_on_wrong_offer(self):
        """
        Self-service booking stays PENDING when offer does not match rental_price.
        """
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.self_service_item.id),
                "offer": "15.00",
                "time_to": self.time_to,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.PENDING

        booking = Booking.objects.get(id=response.data["id"])
        assert booking.status == BookingStatus.PENDING

    def test_self_service_booking_visible_in_public_endpoint(self):
        """Auto-confirmed booking (exact price) appears in the public endpoint."""
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.self_service_item.id),
                "offer": "240.00",
                "time_to": self.time_to,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        booking_id = response.data["id"]

        response = self.client.get("/api/public-bookings/")
        assert response.status_code == status.HTTP_200_OK

        booking_ids = [str(b["id"]) for b in response.data["results"]]
        assert booking_id in booking_ids

    def test_pending_booking_not_visible_in_public_endpoint(self):
        """PENDING bookings (wrong offer) do not appear in the public endpoint."""
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.regular_item.id),
                "offer": "240.00",
                "time_to": self.time_to,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        booking_id = response.data["id"]
        assert response.data["status"] == BookingStatus.PENDING

        response = self.client.get("/api/public-bookings/")
        assert response.status_code == status.HTTP_200_OK

        booking_ids = [str(b["id"]) for b in response.data["results"]]
        assert booking_id not in booking_ids

    def test_self_service_no_price_item_auto_confirms_without_offer(self):
        """
        A self-service item with no price (e.g. borrow) has rental_price == None.
        When no offer is submitted the booking should auto-confirm because
        offer (None) == rental_price (None).
        """
        borrow_item = SelfServiceItemFactory(
            user=self.item_owner,
            sales_type=SalesType.BORROW,
            price=None,
            rental_open_end=True,
        )
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(borrow_item.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED

    def test_booking_no_open_ended_without_time_to_fails(self):
        """Booking without time_to fails when open-ended is not allowed."""
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.regular_item.id),
                "offer": "240.00",
                # Intentionally not providing time_to
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in response.data
        assert "required" in response.data["time_to"][0].lower()


class PublicBookingViewSetTestCase(APITestCase):
    """Test PublicBookingViewSet functionality."""

    def setUp(self):
        """Set up test data."""
        self.client = APIClient()

        # Create default group
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        # Create users
        self.user = UserFactory()
        self.user.groups.add(self.default_group)

        # Create item
        self.item = ItemFactory(user=self.user)

        # Create bookings with different statuses
        self.pending_booking = BookingFactory(
            user=self.user, item=self.item, status=BookingStatus.PENDING
        )
        self.confirmed_booking = BookingFactory(
            user=self.user, item=self.item, status=BookingStatus.CONFIRMED
        )
        self.cancelled_booking = BookingFactory(
            user=self.user, item=self.item, status=BookingStatus.CANCELLED
        )
        self.completed_booking = BookingFactory(
            user=self.user, item=self.item, status=BookingStatus.COMPLETED
        )

    def test_public_bookings_list_only_confirmed(self):
        """Test public bookings endpoint only returns CONFIRMED bookings."""
        response = self.client.get("/api/public-bookings/")

        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["results"]) == 1
        assert response.data["results"][0]["id"] == str(self.confirmed_booking.id)

    def test_public_bookings_detail_confirmed(self):
        """Test confirmed booking detail is accessible."""
        response = self.client.get(f"/api/public-bookings/{self.confirmed_booking.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.data["id"] == str(self.confirmed_booking.id)
        assert response.data["status"] == BookingStatus.CONFIRMED

    def test_public_bookings_detail_pending_not_found(self):
        """Test pending booking not accessible via public endpoint."""
        response = self.client.get(f"/api/public-bookings/{self.pending_booking.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_public_bookings_readonly(self):
        """Test public bookings endpoint is read-only."""
        self.client.force_authenticate(user=self.user)

        # Try to create
        response = self.client.post(
            "/api/public-bookings/",
            {"item": str(self.item.id), "offer": "10.00"},
            format="json",
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

        # Try to update
        response = self.client.patch(
            f"/api/public-bookings/{self.confirmed_booking.id}/",
            {"status": BookingStatus.CANCELLED},
            format="json",
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

        # Try to delete
        response = self.client.delete(
            f"/api/public-bookings/{self.confirmed_booking.id}/"
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    def test_public_bookings_unauthenticated_access(self):
        """Test unauthenticated users can view public bookings."""
        # Don't authenticate
        response = self.client.get("/api/public-bookings/")

        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["results"]) == 1

    def test_public_bookings_filter_by_item(self):
        """Test filtering public bookings by item id."""
        # Create another item and confirmed booking
        item2 = ItemFactory(user=self.user)
        booking2 = BookingFactory(
            user=self.user, item=item2, status=BookingStatus.CONFIRMED
        )

        # Filter by first item
        response = self.client.get(f"/api/public-bookings/?item={self.item.id}")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["results"]) == 1
        assert response.data["results"][0]["id"] == str(self.confirmed_booking.id)

        # Filter by second item
        response = self.client.get(f"/api/public-bookings/?item={item2.id}")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["results"]) == 1
        assert response.data["results"][0]["id"] == str(booking2.id)


class BookingTimeToValidationTestCase(APITestCase):
    """Test validation for time_to field based on item's rental_open_end setting."""

    def setUp(self):
        """Set up test data."""
        self.client = APIClient()

        # Create default group
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        # Create users
        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

        # Create items with different rental_open_end settings
        self.item_requires_end_time = ItemFactory(
            user=self.item_owner,
            rental_self_service=True,
            rental_open_end=False,
            sales_type=SalesType.RENT,
            price="10.00",
        )
        self.item_allows_open_end = ItemFactory(
            user=self.item_owner,
            rental_self_service=True,
            rental_open_end=True,
            sales_type=SalesType.RENT,
            price="15.00",
        )

    def test_booking_without_time_to_fails_when_open_end_not_allowed(self):
        """Test booking without time_to fails when open-ended not allowed."""
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.item_requires_end_time.id),
                "offer": "20.00",
                # Intentionally not providing time_to
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in response.data
        assert "required" in response.data["time_to"][0].lower()

    def test_booking_without_time_to_succeeds_when_open_end_allowed(self):
        """Test booking without time_to succeeds when open-ended allowed."""
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.item_allows_open_end.id),
                "offer": "25.00",
                # Intentionally not providing time_to
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["time_to"] is None

        # Verify in database
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.time_to is None

    def test_booking_with_time_to_succeeds_regardless_of_open_end_setting(self):
        """Test providing time_to succeeds regardless of rental_open_end."""
        self.client.force_authenticate(user=self.booking_user)
        future_time = (timezone.now() + timedelta(days=30)).isoformat()

        # Test with item that requires end time
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.item_requires_end_time.id),
                "offer": "20.00",
                "time_to": future_time,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["time_to"] is not None

        # Test with item that allows open end (but we're still providing time_to)
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.item_allows_open_end.id),
                "offer": "25.00",
                "time_to": future_time,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["time_to"] is not None

    def test_booking_sale_item_without_time_to_succeeds(self):
        """Sale-only items should be bookable without a time_to value."""
        self.client.force_authenticate(user=self.booking_user)

        # Create a sale-only item (no rental price)
        sale_item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.SELL,
            price="100.00",
            rental_self_service=False,
        )

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(sale_item.id),
                "offer": "100.00",
                # No time_to provided
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["time_to"] is None

        # Verify in database
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.time_to is None


class BookingSalesTypeTimeToValidationTestCase(APITestCase):
    """Test time_to validation across all sales types."""

    def setUp(self):
        """Set up test data."""
        self.client = APIClient()

        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

    # --- Rental-like types: require time_to when rental_open_end=False ---

    def test_rent_without_time_to_fails(self):
        """RENT item with rental_open_end=False requires time_to."""
        self.client.force_authenticate(user=self.booking_user)
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            rental_open_end=False,
        )

        response = self.client.post(
            "/api/bookings/",
            {"item": str(item.id), "offer": "10.00"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in response.data
        assert "required" in response.data["time_to"][0].lower()

    def test_borrow_without_time_to_fails(self):
        """BORROW item with rental_open_end=False requires time_to."""
        self.client.force_authenticate(user=self.booking_user)
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.BORROW,
            price=None,
            rental_open_end=False,
        )

        response = self.client.post(
            "/api/bookings/",
            {"item": str(item.id), "offer": "0.00"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in response.data
        assert "required" in response.data["time_to"][0].lower()

    def test_want_rent_without_time_to_fails(self):
        """WANT_RENT item with rental_open_end=False requires time_to."""
        self.client.force_authenticate(user=self.booking_user)
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.WANT_RENT,
            price=None,
            rental_open_end=False,
        )

        response = self.client.post(
            "/api/bookings/",
            {"item": str(item.id), "offer": "0.00"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in response.data
        assert "required" in response.data["time_to"][0].lower()

    # --- Sale-like types: time_to is never required ---

    def test_donate_without_time_to_succeeds(self):
        """DONATE item should be bookable without time_to."""
        self.client.force_authenticate(user=self.booking_user)
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.DONATE,
            price=None,
            rental_open_end=False,
        )

        response = self.client.post(
            "/api/bookings/",
            {"item": str(item.id), "offer": "0.00"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["time_to"] is None

        booking = Booking.objects.get(id=response.data["id"])
        assert booking.time_to is None

    def test_want_buy_without_time_to_succeeds(self):
        """WANT_BUY item should be bookable without time_to."""
        self.client.force_authenticate(user=self.booking_user)
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.WANT_BUY,
            price=None,
            rental_open_end=False,
        )

        response = self.client.post(
            "/api/bookings/",
            {"item": str(item.id), "offer": "0.00"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["time_to"] is None

        booking = Booking.objects.get(id=response.data["id"])
        assert booking.time_to is None


class BookingItemStatusSignalTestCase(APITestCase):
    """Test the update_item_status signal updates item status on booking changes."""

    def setUp(self):
        """Set up test data."""
        self.client = APIClient()

        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

    # --- CONFIRMED + sale-like → SOLD ---

    def test_confirmed_sell_booking_sets_item_sold(self):
        """Confirming a SELL booking sets item status to SOLD."""
        item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.SELL, price="50.00"
        )
        booking = BookingFactory(
            user=self.booking_user, item=item, status=BookingStatus.PENDING
        )

        booking.status = BookingStatus.CONFIRMED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.SOLD

    def test_confirmed_donate_booking_sets_item_sold(self):
        """Confirming a DONATE booking sets item status to SOLD."""
        item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.DONATE, price=None
        )
        booking = BookingFactory(
            user=self.booking_user, item=item, status=BookingStatus.PENDING
        )

        booking.status = BookingStatus.CONFIRMED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.SOLD

    def test_confirmed_want_buy_booking_sets_item_sold(self):
        """Confirming a WANT_BUY booking sets item status to SOLD."""
        item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.WANT_BUY, price=None
        )
        booking = BookingFactory(
            user=self.booking_user, item=item, status=BookingStatus.PENDING
        )

        booking.status = BookingStatus.CONFIRMED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.SOLD

    # --- CONFIRMED + non-self-service rental → RESERVED (awaiting handover) ---

    def test_confirmed_rent_booking_sets_item_reserved(self):
        """Confirming a non-self-service RENT booking reserves the item.

        RENTED is now gated on the booker confirming handover, so confirmation
        alone only moves the item to RESERVED.
        """
        item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.RENT, price="10.00"
        )
        booking = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.PENDING,
            time_from=timezone.now() - timedelta(hours=1),
            time_to=timezone.now() + timedelta(hours=1),
        )

        booking.status = BookingStatus.CONFIRMED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.RESERVED

    def test_confirmed_borrow_booking_sets_item_reserved(self):
        """Confirming a non-self-service BORROW booking reserves the item."""
        item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.BORROW, price=None
        )
        booking = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.PENDING,
            time_from=timezone.now() - timedelta(hours=1),
            time_to=timezone.now() + timedelta(hours=1),
        )

        booking.status = BookingStatus.CONFIRMED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.RESERVED

    def test_confirmed_self_service_rent_active_sets_item_rented(self):
        """A self-service rental stays time-driven: active confirm → RENTED."""
        item = SelfServiceItemFactory(
            user=self.item_owner, sales_type=SalesType.RENT, price="10.00"
        )
        booking = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.PENDING,
            time_from=timezone.now() - timedelta(hours=1),
            time_to=timezone.now() + timedelta(hours=1),
        )

        booking.status = BookingStatus.CONFIRMED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.RENTED

    def test_confirmed_want_rent_booking_active_sets_item_rented(self):
        """WANT_RENT stays time-driven: confirming an active booking → RENTED."""
        item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.WANT_RENT, price=None
        )
        booking = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.PENDING,
            time_from=timezone.now() - timedelta(hours=1),
            time_to=timezone.now() + timedelta(hours=1),
        )

        booking.status = BookingStatus.CONFIRMED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.RENTED

    # --- CONFIRMED + non-self-service rental + inactive → still RESERVED ---

    def test_confirmed_rent_booking_inactive_sets_item_reserved(self):
        """Confirming a future non-self-service RENT booking reserves the item."""
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.AVAILABLE,
        )
        booking = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.PENDING,
            time_from=timezone.now() + timedelta(days=1),
            time_to=timezone.now() + timedelta(days=2),
        )

        booking.status = BookingStatus.CONFIRMED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.RESERVED

    # --- CANCELLED/REJECTED from SOLD/RENTED → AVAILABLE ---

    def test_cancelled_booking_resets_sold_item_to_available(self):
        """Cancelling a booking on a SOLD item resets it to AVAILABLE."""
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.SELL,
            price="50.00",
            status=ItemStatus.SOLD,
        )
        booking = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.CONFIRMED,
        )

        booking.status = BookingStatus.CANCELLED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.AVAILABLE

    def test_rejected_booking_resets_rented_item_to_available(self):
        """Rejecting a booking on a RENTED item resets it to AVAILABLE."""
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.RENTED,
        )
        booking = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.CONFIRMED,
        )

        booking.status = BookingStatus.REJECTED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.AVAILABLE

    def test_cancelled_booking_resets_reserved_item_to_available(self):
        """Cancelling a booking on a RESERVED item resets it to AVAILABLE."""
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.RESERVED,
        )
        booking = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.CONFIRMED,
        )

        booking.status = BookingStatus.CANCELLED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.AVAILABLE

    def test_completed_booking_frees_rented_item(self):
        """Completing a booking frees a still-RENTED item back to AVAILABLE."""
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.RENTED,
        )
        booking = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.IN_PROGRESS,
        )

        booking.status = BookingStatus.COMPLETED
        booking.save()

        item.refresh_from_db()
        assert item.status == ItemStatus.AVAILABLE


class BookingAutoConfirmPriceCheckTestCase(APITestCase):
    """Auto-approval on self-service items triggers when the offered price is at
    least the calculated rental_price (item.price * hours) — equal and higher
    offers auto-confirm. When no rental_price can be calculated (open-ended
    rentals, borrows, sales) any offered amount is auto-confirmed too."""

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

        # Self-service item listed at €10.00/hour.
        # Booking duration: 24 h → rental_price = 10.00 * 24 = 240.00
        self.item = SelfServiceItemFactory(user=self.item_owner, price="10.00")

        self.time_to = timezone.now() + timedelta(days=1)

    def test_exact_price_auto_confirms(self):
        """
        Booking with offer == rental_price is auto-confirmed on a self-service item.
        rental_price = item.price (10.00/h) * 24 h = 240.00.
        """
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(self.item.id), "offer": "240.00", "time_to": self.time_to},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.status == BookingStatus.CONFIRMED

    def test_lower_offer_stays_pending(self):
        """
        Booking with offer < rental_price stays PENDING
        even on a self-service item.
        """
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(self.item.id), "offer": "100.00", "time_to": self.time_to},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.PENDING
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.status == BookingStatus.PENDING

    def test_higher_offer_auto_confirms(self):
        """
        A self-service booking is auto-confirmed even when the offer exceeds
        the calculated rental_price. The owner's requested amount acts as a
        floor, not a cap, so paying more never needs manual review.
        """
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(self.item.id), "offer": "999.99", "time_to": self.time_to},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.status == BookingStatus.CONFIRMED
        assert str(booking.offer.amount) == "999.99"

    def test_negative_offer_is_rejected(self):
        """A negative offer is invalid and must not create a booking."""
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(self.item.id), "offer": "-0.01", "time_to": self.time_to},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "offer" in response.data
        assert not Booking.objects.filter(item=self.item).exists()

    def test_zero_offer_is_allowed(self):
        """An offer of 0 is valid (e.g. asking to borrow for free)."""
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(self.item.id), "offer": "0.00", "time_to": self.time_to},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.PENDING

    def test_negative_counter_offer_is_rejected(self):
        """The item owner cannot counter with a negative price either."""
        booking = Booking.objects.create(
            item=self.item,
            user=self.booking_user,
            time_to=self.time_to,
            status=BookingStatus.PENDING,
        )
        self.client.force_authenticate(user=self.item_owner)

        response = self.client.patch(
            f"/api/bookings/{booking.id}/",
            {"counter_offer": "-5.00"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "counter_offer" in response.data
        booking.refresh_from_db()
        assert booking.counter_offer is None

    def test_open_end_rental_with_offer_auto_confirms(self):
        """
        An open-ended self-service rental has no time_to, so rental_price is
        None. An offered amount is still auto-accepted instead of waiting for
        owner review.
        """
        open_end_item = SelfServiceItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            rental_open_end=True,
        )
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(open_end_item.id), "offer": "15.00"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.status == BookingStatus.CONFIRMED
        assert str(booking.offer.amount) == "15.00"

    def test_borrow_self_service_with_offer_auto_confirms(self):
        """
        A self-service borrow item has no price, so rental_price is None. An
        offered amount (e.g. a donation) is still auto-accepted.
        """
        borrow_item = SelfServiceItemFactory(
            user=self.item_owner,
            sales_type=SalesType.BORROW,
            price=None,
            rental_open_end=True,
        )
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(borrow_item.id), "offer": "5.00"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.status == BookingStatus.CONFIRMED
        assert str(booking.offer.amount) == "5.00"

    def test_non_self_service_exact_price_stays_pending(self):
        """
        Even an offer matching rental_price on a non-self-service
        item stays PENDING.
        """
        regular_item = ItemFactory(
            user=self.item_owner, rental_self_service=False, price="10.00"
        )
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(regular_item.id), "offer": "240.00", "time_to": self.time_to},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.PENDING

    def test_owner_booking_own_item_always_auto_confirms(self):
        """The item owner booking their own item is always auto-confirmed,
        regardless of the offered price."""
        self.client.force_authenticate(user=self.item_owner)

        response = self.client.post(
            "/api/bookings/",
            {"item": str(self.item.id), "offer": "1.00", "time_to": self.time_to},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED

    def test_rented_out_item_can_still_be_booked_for_future_slot(self):
        """
        An item that is currently rented out (active confirmed booking, item
        status RENTED) can still be booked for a future slot that has no
        confirmed booking for that time range.
        """
        now = timezone.now()
        active = SelfServiceItemFactory(user=self.item_owner, price=None)
        self.client.force_authenticate(user=self.booking_user)
        active_booking = self.client.post(
            "/api/bookings/",
            {
                "item": str(active.id),
                "time_from": now - timedelta(days=1),
                "time_to": now + timedelta(days=1),
            },
            format="json",
        )
        assert active_booking.status_code == status.HTTP_201_CREATED, (
            active_booking.content
        )
        assert active_booking.data["status"] == BookingStatus.CONFIRMED
        active.refresh_from_db()
        assert active.status == ItemStatus.RENTED

        other_user = UserFactory()
        other_user.groups.add(self.default_group)
        self.client.force_authenticate(user=other_user)
        future = now + timedelta(days=30)
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(active.id),
                "time_from": future,
                "time_to": future + timedelta(days=2),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.data["status"] == BookingStatus.CONFIRMED

    def test_open_end_self_service_auto_confirms_and_second_is_rejected(self):
        """
        On a self-service item that allows open-ended rentals, a booking
        without a return date is self-approved. The open-end exclusion
        constraint allows only one confirmed open rental per item, so a second
        open-ended request gets the friendly overlap error instead of a 500.
        """
        open_end_item = SelfServiceItemFactory(
            user=self.item_owner, price=None, rental_open_end=True
        )
        self.client.force_authenticate(user=self.booking_user)
        first = self.client.post(
            "/api/bookings/", {"item": str(open_end_item.id)}, format="json"
        )
        assert first.status_code == status.HTTP_201_CREATED, first.content
        assert first.data["status"] == BookingStatus.CONFIRMED

        other_user = UserFactory()
        other_user.groups.add(self.default_group)
        self.client.force_authenticate(user=other_user)
        second = self.client.post(
            "/api/bookings/", {"item": str(open_end_item.id)}, format="json"
        )
        assert second.status_code == status.HTTP_400_BAD_REQUEST, second.content
        assert "already rented out" in second.data["non_field_errors"][0]
        # The rejected request must not linger as a confirmed duplicate.
        assert (
            Booking.objects.filter(
                item=open_end_item, status=BookingStatus.CONFIRMED
            ).count()
            == 1
        )


class BookingOpenEndRentalTestCase(APITestCase):
    """
    Test additional open-ended rental scenarios:

    - Providing time_to for a rental_open_end=True item is still accepted.
    - A BORROW item with rental_open_end=True can be booked without time_to.
    - PATCHing an existing booking to remove time_to fails when the item does
      not allow open-ended rentals.
    - Explicitly sending time_to=null behaves identically to omitting the field
      when rental_open_end=False (both must fail).
    """

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

        self.future_from = (timezone.now() + timedelta(days=1)).isoformat()
        self.future_to = (timezone.now() + timedelta(days=2)).isoformat()

        # Item that allows open-ended rentals (RENT)
        self.open_end_rent_item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            rental_open_end=True,
        )

        # Item that allows open-ended rentals (BORROW)
        self.open_end_borrow_item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.BORROW,
            price=None,
            rental_open_end=True,
        )

        # Item that requires an end time
        self.closed_end_item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            rental_open_end=False,
        )

    def test_time_to_provided_for_open_end_item_is_accepted(self):
        """time_to is optional for rental_open_end=True items, but providing it is
        valid."""
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.open_end_rent_item.id),
                "offer": "20.00",
                "time_from": self.future_from,
                "time_to": self.future_to,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["time_to"] is not None
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.time_to is not None

    def test_borrow_item_with_open_end_can_be_booked_without_time_to(self):
        """A BORROW item with rental_open_end=True must accept bookings without
        time_to."""
        self.client.force_authenticate(user=self.booking_user)

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.open_end_borrow_item.id),
                "time_from": self.future_from,
                # Intentionally no time_to
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["time_to"] is None
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.time_to is None

    def test_patch_removing_time_to_fails_when_open_end_not_allowed(self):
        """PATCHing time_to to null on a closed-end item must be rejected."""
        self.client.force_authenticate(user=self.booking_user)

        # First create a valid booking with both times set
        create_response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.closed_end_item.id),
                "offer": "20.00",
                "time_from": self.future_from,
                "time_to": self.future_to,
            },
            format="json",
        )
        assert create_response.status_code == status.HTTP_201_CREATED
        booking_id = create_response.data["id"]

        # Now PATCH to remove the end time — must fail
        patch_response = self.client.patch(
            f"/api/bookings/{booking_id}/",
            {"time_to": None},
            format="json",
        )

        assert patch_response.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in patch_response.data
        assert "required" in patch_response.data["time_to"][0].lower()

    def test_explicit_null_time_to_same_as_omitting_when_open_end_not_allowed(self):
        """
        Explicitly sending time_to=null must raise the same 400 error as omitting
        the field entirely when rental_open_end=False.
        """
        self.client.force_authenticate(user=self.booking_user)

        # --- Field omitted ---
        response_omitted = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.closed_end_item.id),
                "offer": "20.00",
                "time_from": self.future_from,
            },
            format="json",
        )
        assert response_omitted.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in response_omitted.data

        # Second user to avoid "duplicate pending booking" error
        second_user = UserFactory()
        second_user.groups.add(self.default_group)
        self.client.force_authenticate(user=second_user)

        # --- Explicit null ---
        response_null = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.closed_end_item.id),
                "offer": "20.00",
                "time_from": self.future_from,
                "time_to": None,
            },
            format="json",
        )
        assert response_null.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in response_null.data


class BookingAgendaFilterTestCase(APITestCase):
    """Test temporal/ordering/search/page-size filtering powering the agenda view.

    Confirmed bookings are placed on distinct items so the overlapping-booking
    exclusion constraint does not interfere.
    """

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.user = UserFactory()
        self.user.groups.add(self.default_group)

        now = timezone.now()

        # Past: ended yesterday (distinctive name for the search test).
        self.past_item = ItemFactory(user=self.user, name="UniqueSearchableWidget")
        self.past_booking = BookingFactory(
            user=self.user,
            item=self.past_item,
            status=BookingStatus.CONFIRMED,
            time_from=now - timedelta(days=3),
            time_to=now - timedelta(days=2),
        )

        # Active: started an hour ago, ends in an hour.
        self.active_item = ItemFactory(user=self.user)
        self.active_booking = BookingFactory(
            user=self.user,
            item=self.active_item,
            status=BookingStatus.CONFIRMED,
            time_from=now - timedelta(hours=1),
            time_to=now + timedelta(hours=1),
        )

        # Future: starts in two days.
        self.future_item = ItemFactory(user=self.user)
        self.future_booking = BookingFactory(
            user=self.user,
            item=self.future_item,
            status=BookingStatus.CONFIRMED,
            time_from=now + timedelta(days=2),
            time_to=now + timedelta(days=3),
        )

        # Pending (not yet approved) future request.
        self.pending_item = ItemFactory(user=self.user)
        self.pending_booking = BookingFactory(
            user=self.user,
            item=self.pending_item,
            status=BookingStatus.PENDING,
            time_from=now + timedelta(days=5),
            time_to=now + timedelta(days=6),
        )

        self.client.force_authenticate(user=self.user)

    def _ids(self, response):
        return {row["id"] for row in response.data["results"]}

    def test_temporal_past_returns_only_ended_confirmed(self):
        response = self.client.get("/api/bookings/?status=3&temporal=past")
        assert response.status_code == status.HTTP_200_OK
        assert self._ids(response) == {str(self.past_booking.id)}

    def test_temporal_upcoming_returns_active_and_future(self):
        response = self.client.get("/api/bookings/?status=3&temporal=upcoming")
        assert response.status_code == status.HTTP_200_OK
        assert self._ids(response) == {
            str(self.active_booking.id),
            str(self.future_booking.id),
        }

    def test_temporal_active_returns_currently_running(self):
        response = self.client.get("/api/bookings/?status=3&temporal=active")
        assert response.status_code == status.HTTP_200_OK
        assert self._ids(response) == {str(self.active_booking.id)}

    def test_temporal_upcoming_includes_pending_when_requested(self):
        """Pending requests appear alongside confirmed when status filter allows."""
        response = self.client.get("/api/bookings/?status=1&status=3&temporal=upcoming")
        assert response.status_code == status.HTTP_200_OK
        assert self._ids(response) == {
            str(self.active_booking.id),
            str(self.future_booking.id),
            str(self.pending_booking.id),
        }

    def test_ordering_by_time_from(self):
        response = self.client.get("/api/bookings/?status=3&ordering=time_from")
        assert response.status_code == status.HTTP_200_OK
        ordered_ids = [row["id"] for row in response.data["results"]]
        assert ordered_ids == [
            str(self.past_booking.id),
            str(self.active_booking.id),
            str(self.future_booking.id),
        ]

    def test_selectable_page_size(self):
        page_size = 2
        confirmed_count = Booking.objects.filter(status=BookingStatus.CONFIRMED).count()
        response = self.client.get(f"/api/bookings/?status=3&page_size={page_size}")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == confirmed_count
        assert len(response.data["results"]) == page_size
        assert response.data["next"] is not None

    def test_search_spans_all_time(self):
        """Search matches by item name regardless of past/future placement."""
        response = self.client.get(
            "/api/bookings/?status=3&search=UniqueSearchableWidget"
        )
        assert response.status_code == status.HTTP_200_OK
        assert self._ids(response) == {str(self.past_booking.id)}


class BookingAgendaSaleTemporalTestCase(APITestCase):
    """Temporal filtering for sale-type bookings (sell/donate/want_buy).

    These items have no rental period, so their bookings never set
    ``time_to``. Whether one is "past" must be derived from its status
    reaching a terminal state, not from ``time_from`` alone.
    """

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.user = UserFactory()
        self.user.groups.add(self.default_group)

        now = timezone.now()

        # Completed sale: terminal status, time_from in the past, no time_to.
        self.completed_sale_item = ItemFactory(
            user=self.user, sales_type=SalesType.SELL, status=ItemStatus.DRAFT
        )
        self.completed_sale_booking = BookingFactory(
            user=self.user,
            item=self.completed_sale_item,
            status=BookingStatus.COMPLETED,
            time_from=now - timedelta(days=1),
            time_to=None,
        )

        # Rejected sale: also terminal, should be "past" too.
        self.rejected_sale_item = ItemFactory(
            user=self.user, sales_type=SalesType.DONATE, price=None
        )
        self.rejected_sale_booking = BookingFactory(
            user=self.user,
            item=self.rejected_sale_item,
            status=BookingStatus.REJECTED,
            time_from=now - timedelta(days=1),
            time_to=None,
        )

        # Confirmed sale awaiting hand-over: NOT terminal, even though
        # time_from is already in the past — must stay upcoming/active, never
        # past.
        self.pending_handover_item = ItemFactory(
            user=self.user, sales_type=SalesType.SELL
        )
        self.pending_handover_booking = BookingFactory(
            user=self.user,
            item=self.pending_handover_item,
            status=BookingStatus.CONFIRMED,
            time_from=now - timedelta(hours=1),
            time_to=None,
        )

        self.client.force_authenticate(user=self.user)

    def _ids(self, response):
        return {row["id"] for row in response.data["results"]}

    def test_past_includes_terminal_sale_bookings(self):
        response = self.client.get(
            "/api/bookings/?status=3&status=4&status=5&temporal=past"
        )
        assert response.status_code == status.HTTP_200_OK
        assert self._ids(response) == {
            str(self.completed_sale_booking.id),
            str(self.rejected_sale_booking.id),
        }

    def test_past_excludes_non_terminal_sale_booking(self):
        response = self.client.get("/api/bookings/?status=3&temporal=past")
        assert response.status_code == status.HTTP_200_OK
        assert self._ids(response) == set()

    def test_upcoming_excludes_terminal_sale_bookings(self):
        response = self.client.get(
            "/api/bookings/?status=3&status=4&status=5&temporal=upcoming"
        )
        assert response.status_code == status.HTTP_200_OK
        assert self._ids(response) == {str(self.pending_handover_booking.id)}

    def test_active_excludes_terminal_sale_bookings(self):
        response = self.client.get(
            "/api/bookings/?status=3&status=4&status=5&temporal=active"
        )
        assert response.status_code == status.HTTP_200_OK
        assert self._ids(response) == {str(self.pending_handover_booking.id)}


class BookingRentalPeriodPriceTestCase(APITestCase):
    """Unit tests for the ``Booking.rental_price`` property.

    The stored item price is the price for one rental period (hour, day, or
    week). The property must derive the hourly rate from ``rental_period``
    before multiplying by the booked duration in hours.
    """

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)
        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)
        # Truncate microseconds so total_seconds() is an exact integer.
        self.base_time = timezone.now().replace(microsecond=0)

    def test_hourly_period_price(self):
        """Hourly item: rental_price = price * hours (baseline)."""
        item = ItemFactory(user=self.item_owner, price="10.00")
        item.rental_period = RentalPeriodType.HOURLY
        item.save()

        booking = BookingFactory(
            item=item,
            time_from=self.base_time,
            time_to=self.base_time + timedelta(hours=3),
        )

        assert booking.rental_price is not None
        assert booking.rental_price.amount == Decimal("30.00")

    def test_daily_period_price(self):
        """Daily item (€24/day): 12 h booking → hourly rate €1 → €12.00."""
        item = ItemFactory(user=self.item_owner, price="24.00")
        item.rental_period = RentalPeriodType.DAILY
        item.save()

        booking = BookingFactory(
            item=item,
            time_from=self.base_time,
            time_to=self.base_time + timedelta(hours=12),
        )

        assert booking.rental_price is not None
        assert booking.rental_price.amount == Decimal("12.00")

    def test_daily_period_full_day(self):
        """Daily item (€24/day): 24 h booking → exactly one day → €24.00."""
        item = ItemFactory(user=self.item_owner, price="24.00")
        item.rental_period = RentalPeriodType.DAILY
        item.save()

        booking = BookingFactory(
            item=item,
            time_from=self.base_time,
            time_to=self.base_time + timedelta(days=1),
        )

        assert booking.rental_price is not None
        assert booking.rental_price.amount == Decimal("24.00")

    def test_weekly_period_price(self):
        """Weekly item (€168/week): 12 h booking → hourly rate €1 → €12.00."""
        item = ItemFactory(user=self.item_owner, price="168.00")
        item.rental_period = RentalPeriodType.WEEKLY
        item.save()

        booking = BookingFactory(
            item=item,
            time_from=self.base_time,
            time_to=self.base_time + timedelta(hours=12),
        )

        assert booking.rental_price is not None
        assert booking.rental_price.amount == Decimal("12.00")

    def test_weekly_period_short_booking(self):
        """Weekly item (€168/week): 3 h booking → hourly rate €1 → €3.00."""
        item = ItemFactory(user=self.item_owner, price="168.00")
        item.rental_period = RentalPeriodType.WEEKLY
        item.save()

        booking = BookingFactory(
            item=item,
            time_from=self.base_time,
            time_to=self.base_time + timedelta(hours=3),
        )

        assert booking.rental_price is not None
        assert booking.rental_price.amount == Decimal("3.00")

    def test_weekly_period_full_week(self):
        """Weekly item (€168/week): 168 h booking → exactly one week → €168."""
        item = ItemFactory(user=self.item_owner, price="168.00")
        item.rental_period = RentalPeriodType.WEEKLY
        item.save()

        booking = BookingFactory(
            item=item,
            time_from=self.base_time,
            time_to=self.base_time + timedelta(days=7),
        )

        assert booking.rental_price is not None
        assert booking.rental_price.amount == Decimal("168.00")

    def test_daily_period_123_euro(self):
        """Daily item (€123/day): 6 h booking → 123/24*6 = €30.75."""
        item = ItemFactory(user=self.item_owner, price="123.00")
        item.rental_period = RentalPeriodType.DAILY
        item.save()

        booking = BookingFactory(
            item=item,
            time_from=self.base_time,
            time_to=self.base_time + timedelta(hours=6),
        )

        assert booking.rental_price is not None
        assert booking.rental_price.amount == Decimal("30.75")

    def test_weekly_period_123_euro(self):
        """Weekly item (€123/week): 3 h booking → 123/168*3 ≈ €2.20."""
        item = ItemFactory(user=self.item_owner, price="123.00")
        item.rental_period = RentalPeriodType.WEEKLY
        item.save()

        booking = BookingFactory(
            item=item,
            time_from=self.base_time,
            time_to=self.base_time + timedelta(hours=3),
        )

        assert booking.rental_price is not None
        # 123 / 168 * 3 = 2.1964… → quantized to 2 decimal places
        assert booking.rental_price.amount == Decimal("2.20")

    def test_rental_price_none_without_time_to(self):
        """rental_price is None when time_to is missing."""
        item = ItemFactory(user=self.item_owner, price="24.00")
        item.rental_period = RentalPeriodType.DAILY
        item.save()

        booking = BookingFactory(item=item, time_from=self.base_time, time_to=None)

        assert booking.rental_price is None


class BookingAutoConfirmRentalPeriodTestCase(APITestCase):
    """Auto-confirm integration tests for non-hourly rental periods.

    The auto-confirm logic compares the offered price against
    ``booking.rental_price``, which now derives the hourly rate from
    ``item.rental_period``. These tests verify the full flow via the API.
    """

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

    def test_daily_period_auto_confirms_at_exact_price(self):
        """Self-service daily item (€24/day), 12 h booking → €12.00 → confirmed.

        hourly rate = 24 / 24 = 1.00 → rental_price = 1.00 * 12 = 12.00
        """
        item = SelfServiceItemFactory(user=self.item_owner, price="24.00")
        item.rental_period = RentalPeriodType.DAILY
        item.save()

        base = timezone.now().replace(microsecond=0)
        time_from = base
        time_to = base + timedelta(hours=12)

        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(item.id),
                "offer": "12.00",
                "time_from": time_from.isoformat(),
                "time_to": time_to.isoformat(),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED

    def test_daily_period_stays_pending_on_wrong_offer(self):
        """Self-service daily item (€24/day), 12 h → €12.00; offer €5 → pending."""
        item = SelfServiceItemFactory(user=self.item_owner, price="24.00")
        item.rental_period = RentalPeriodType.DAILY
        item.save()

        base = timezone.now().replace(microsecond=0)
        time_from = base
        time_to = base + timedelta(hours=12)

        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(item.id),
                "offer": "5.00",
                "time_from": time_from.isoformat(),
                "time_to": time_to.isoformat(),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.PENDING

    def test_weekly_period_auto_confirms_at_exact_price(self):
        """Self-service weekly item (€168/week), 12 h booking → €12.00 → confirmed.

        hourly rate = 168 / 168 = 1.00 → rental_price = 1.00 * 12 = 12.00
        """
        item = SelfServiceItemFactory(user=self.item_owner, price="168.00")
        item.rental_period = RentalPeriodType.WEEKLY
        item.save()

        base = timezone.now().replace(microsecond=0)
        time_from = base
        time_to = base + timedelta(hours=12)

        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(item.id),
                "offer": "12.00",
                "time_from": time_from.isoformat(),
                "time_to": time_to.isoformat(),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED

    def test_weekly_period_stays_pending_on_wrong_offer(self):
        """Self-service weekly item (€168/week), 12 h → €12.00; offer €5 → pending."""
        item = SelfServiceItemFactory(user=self.item_owner, price="168.00")
        item.rental_period = RentalPeriodType.WEEKLY
        item.save()

        base = timezone.now().replace(microsecond=0)
        time_from = base
        time_to = base + timedelta(hours=12)

        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(item.id),
                "offer": "5.00",
                "time_from": time_from.isoformat(),
                "time_to": time_to.isoformat(),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.PENDING

    def test_weekly_period_123_euro_auto_confirms(self):
        """Self-service weekly item (€123/week), 3 h → €2.20 → confirmed.

        hourly rate = 123 / 168 ≈ 0.7321 → rental_price = 0.7321 * 3 ≈ 2.20
        """
        item = SelfServiceItemFactory(user=self.item_owner, price="123.00")
        item.rental_period = RentalPeriodType.WEEKLY
        item.save()

        base = timezone.now().replace(microsecond=0)
        time_from = base
        time_to = base + timedelta(hours=3)

        self.client.force_authenticate(user=self.booking_user)

        # Compute the expected rental_price the same way the backend does.
        booking = Booking(item=item, time_from=time_from, time_to=time_to)
        expected_price = booking.rental_price
        assert expected_price is not None

        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(item.id),
                "offer": str(expected_price.amount),
                "time_from": time_from.isoformat(),
                "time_to": time_to.isoformat(),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["status"] == BookingStatus.CONFIRMED


class BookingFulfillmentTestCase(APITestCase):
    """Test the confirm_received / confirm_returned fulfillment actions."""

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

    def _confirmed_booking(self, **item_kwargs):
        item = ItemFactory(user=self.item_owner, **item_kwargs)
        booking = BookingFactory(
            user=self.booking_user, item=item, status=BookingStatus.CONFIRMED
        )
        return item, booking

    # --- Sale handover: ownership transfer ---

    def test_buyer_confirm_received_transfers_sale_item(self):
        """Buyer confirming receipt of a SELL item transfers ownership."""
        item, booking = self._confirmed_booking(
            sales_type=SalesType.SELL, price="50.00", status=ItemStatus.SOLD
        )
        # Pre-existing co-owner that must be cleared on transfer.
        co_owner = UserFactory()
        assign_perm("items.change_item", co_owner, item)

        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(f"/api/bookings/{booking.id}/confirm_received/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.data["status"] == BookingStatus.COMPLETED

        booking.refresh_from_db()
        item.refresh_from_db()
        assert booking.status == BookingStatus.COMPLETED
        # The hand-over is recorded as a message by the confirming user.
        assert Message.objects.filter(
            booking=booking, sender=self.booking_user
        ).exists()
        assert item.user == self.booking_user
        assert item.status == ItemStatus.DRAFT

        # New owner has full perms; previous owner/co-owner have none.
        perms = get_users_with_perms(item, attach_perms=True, with_group_users=False)
        assert self.booking_user in perms
        assert {"view_item", "change_item", "delete_item"} <= set(
            perms[self.booking_user]
        )
        assert self.item_owner not in perms
        assert co_owner not in perms

    def test_non_buyer_cannot_confirm_received(self):
        """Only the booker may confirm a sale was received."""
        _item, booking = self._confirmed_booking(
            sales_type=SalesType.SELL, price="50.00", status=ItemStatus.SOLD
        )
        self.client.force_authenticate(user=self.item_owner)
        response = self.client.post(f"/api/bookings/{booking.id}/confirm_received/")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        booking.refresh_from_db()
        assert booking.status == BookingStatus.CONFIRMED

    def test_confirm_received_requires_confirmed_status(self):
        """confirm_received is rejected unless the booking is CONFIRMED."""
        item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.SELL, price="5.00"
        )
        booking = BookingFactory(
            user=self.booking_user, item=item, status=BookingStatus.PENDING
        )
        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(f"/api/bookings/{booking.id}/confirm_received/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_want_buy_confirm_received_unsupported(self):
        """Fulfillment is not offered for 'wanted' listings."""
        _item, booking = self._confirmed_booking(
            sales_type=SalesType.WANT_BUY, price=None, status=ItemStatus.SOLD
        )
        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(f"/api/bookings/{booking.id}/confirm_received/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    # --- Rental handover + return ---

    def test_rental_handover_then_return_flow(self):
        """Buyer confirms receipt (→ RENTED/IN_PROGRESS), owner confirms return."""
        item, booking = self._confirmed_booking(
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.RESERVED,
            rental_open_end=True,
        )

        # Booker confirms receipt → rental starts.
        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(f"/api/bookings/{booking.id}/confirm_received/")
        assert response.status_code == status.HTTP_200_OK, response.content

        booking.refresh_from_db()
        item.refresh_from_db()
        assert booking.status == BookingStatus.IN_PROGRESS
        # The hand-over is recorded as a message by the booker.
        assert Message.objects.filter(
            booking=booking, sender=self.booking_user
        ).exists()
        assert item.status == ItemStatus.RENTED

        # Owner confirms the item came back → rental completed.
        self.client.force_authenticate(user=self.item_owner)
        response = self.client.post(f"/api/bookings/{booking.id}/confirm_returned/")
        assert response.status_code == status.HTTP_200_OK, response.content

        booking.refresh_from_db()
        item.refresh_from_db()
        assert booking.status == BookingStatus.COMPLETED
        # The return is recorded as a message by the owner.
        assert Message.objects.filter(booking=booking, sender=self.item_owner).exists()
        assert item.status == ItemStatus.AVAILABLE

    def test_co_owner_can_confirm_returned(self):
        """A co-owner (change_item holder) may confirm a return."""
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.RENTED,
            rental_open_end=True,
        )
        booking = BookingFactory(
            user=self.booking_user, item=item, status=BookingStatus.IN_PROGRESS
        )
        co_owner = UserFactory()
        co_owner.groups.add(self.default_group)
        assign_perm("items.change_item", co_owner, item)

        self.client.force_authenticate(user=co_owner)
        response = self.client.post(f"/api/bookings/{booking.id}/confirm_returned/")

        assert response.status_code == status.HTTP_200_OK, response.content
        booking.refresh_from_db()
        item.refresh_from_db()
        assert booking.status == BookingStatus.COMPLETED
        assert item.status == ItemStatus.AVAILABLE

    def test_booker_cannot_confirm_returned(self):
        """The booker cannot confirm the return — that is the owner's step."""
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.RENTED,
            rental_open_end=True,
        )
        booking = BookingFactory(
            user=self.booking_user, item=item, status=BookingStatus.IN_PROGRESS
        )
        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(f"/api/bookings/{booking.id}/confirm_returned/")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        booking.refresh_from_db()
        assert booking.status == BookingStatus.IN_PROGRESS

    def test_confirm_returned_requires_in_progress(self):
        """confirm_returned is rejected unless the booking is IN_PROGRESS."""
        _item, booking = self._confirmed_booking(
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.RESERVED,
            rental_open_end=True,
        )
        self.client.force_authenticate(user=self.item_owner)
        response = self.client.post(f"/api/bookings/{booking.id}/confirm_returned/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_in_progress_rental_blocks_overlapping_confirmed_booking(self):
        """An IN_PROGRESS rental still reserves its slot via the exclusion rule."""
        now = timezone.now()
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.RENTED,
        )
        BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.IN_PROGRESS,
            time_from=now,
            time_to=now + timedelta(hours=2),
        )

        other_user = UserFactory()
        other_user.groups.add(self.default_group)
        with transaction.atomic(), pytest.raises(IntegrityError):
            BookingFactory(
                user=other_user,
                item=item,
                status=BookingStatus.CONFIRMED,
                time_from=now + timedelta(hours=1),
                time_to=now + timedelta(hours=3),
            )

    def test_buyer_cannot_patch_status_to_completed(self):
        """The booker cannot bypass the handover flow by PATCHing COMPLETED."""
        _item, booking = self._confirmed_booking(
            sales_type=SalesType.SELL, price="50.00", status=ItemStatus.SOLD
        )
        self.client.force_authenticate(user=self.booking_user)
        response = self.client.patch(
            f"/api/bookings/{booking.id}/",
            {"status": BookingStatus.COMPLETED},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        booking.refresh_from_db()
        assert booking.status == BookingStatus.CONFIRMED

    def test_owner_cannot_confirm_overlapping_booking(self):
        """Confirming a booking that overlaps an existing confirmed one returns
        a friendly 400 instead of an unhandled IntegrityError (500)."""
        item = ItemFactory(
            user=self.item_owner,
            sales_type=SalesType.RENT,
            price="10.00",
            status=ItemStatus.RESERVED,
        )
        now = timezone.now()
        BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.CONFIRMED,
            time_from=now,
            time_to=now + timedelta(hours=2),
        )
        pending = BookingFactory(
            user=self.booking_user,
            item=item,
            status=BookingStatus.PENDING,
            time_from=now + timedelta(hours=1),
            time_to=now + timedelta(hours=3),
        )

        self.client.force_authenticate(user=self.item_owner)
        response = self.client.patch(
            f"/api/bookings/{pending.id}/",
            {"status": BookingStatus.CONFIRMED},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "non_field_errors" in response.data
        assert "already rented out" in response.data["non_field_errors"][0]
        pending.refresh_from_db()
        assert pending.status == BookingStatus.PENDING
        assert not Message.objects.filter(booking=pending).exists()


class BookingPastCancelValidationTestCase(APITestCase):
    """A booking whose rental period has already ended can no longer be
    cancelled - only a still-open (or never-confirmed) booking can be."""

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

        self.item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.RENT, price="10.00"
        )

    def _booking(self, booking_status, time_to):
        return BookingFactory(
            user=self.booking_user,
            item=self.item,
            status=booking_status,
            time_from=time_to - timedelta(hours=2),
            time_to=time_to,
        )

    def test_booker_cannot_cancel_past_confirmed_booking(self):
        """The booker cannot cancel a CONFIRMED booking once time_to has passed."""
        booking = self._booking(
            BookingStatus.CONFIRMED, timezone.now() - timedelta(days=1)
        )
        self.client.force_authenticate(user=self.booking_user)
        response = self.client.patch(
            f"/api/bookings/{booking.id}/",
            {"status": BookingStatus.CANCELLED},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        booking.refresh_from_db()
        assert booking.status == BookingStatus.CONFIRMED

    def test_owner_cannot_cancel_past_confirmed_booking(self):
        """The item owner cannot cancel a CONFIRMED booking once time_to has passed."""
        booking = self._booking(
            BookingStatus.CONFIRMED, timezone.now() - timedelta(days=1)
        )
        self.client.force_authenticate(user=self.item_owner)
        response = self.client.patch(
            f"/api/bookings/{booking.id}/",
            {"status": BookingStatus.CANCELLED},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        booking.refresh_from_db()
        assert booking.status == BookingStatus.CONFIRMED

    def test_owner_cannot_cancel_past_in_progress_booking(self):
        """The item owner cannot cancel an IN_PROGRESS booking once time_to
        has passed - it should be completed via confirm_returned instead."""
        booking = self._booking(
            BookingStatus.IN_PROGRESS, timezone.now() - timedelta(days=1)
        )
        self.client.force_authenticate(user=self.item_owner)
        response = self.client.patch(
            f"/api/bookings/{booking.id}/",
            {"status": BookingStatus.CANCELLED},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        booking.refresh_from_db()
        assert booking.status == BookingStatus.IN_PROGRESS

    def test_can_cancel_confirmed_booking_still_in_window(self):
        """A CONFIRMED booking can still be cancelled before time_to passes."""
        booking = self._booking(
            BookingStatus.CONFIRMED, timezone.now() + timedelta(days=1)
        )
        self.client.force_authenticate(user=self.booking_user)
        response = self.client.patch(
            f"/api/bookings/{booking.id}/",
            {"status": BookingStatus.CANCELLED},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        booking.refresh_from_db()
        assert booking.status == BookingStatus.CANCELLED

    def test_can_cancel_past_pending_booking(self):
        """A never-confirmed PENDING request stays cancellable after its
        requested window has passed - that's how a stale request gets
        cleared out."""
        booking = self._booking(
            BookingStatus.PENDING, timezone.now() - timedelta(days=1)
        )
        self.client.force_authenticate(user=self.booking_user)
        response = self.client.patch(
            f"/api/bookings/{booking.id}/",
            {"status": BookingStatus.CANCELLED},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        booking.refresh_from_db()
        assert booking.status == BookingStatus.CANCELLED


class BookingTimeFromValidationTestCase(APITestCase):
    """A booking always needs a start time: without one it cannot be shown on
    any calendar and its overlap range becomes unbounded below, silently
    blocking every other booking up to ``time_to``."""

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.booking_user = UserFactory()
        self.booking_user.groups.add(self.default_group)

        self.item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.RENT, price="10.00"
        )

    def test_explicit_null_time_from_rejected(self):
        """Posting ``time_from: null`` is a validation error, not a booking
        with a mystery start."""
        self.client.force_authenticate(user=self.booking_user)
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.item.id),
                "time_from": None,
                "time_to": timezone.now() + timedelta(days=1),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "time_from" in response.data

    def test_omitted_time_from_defaults_to_now(self):
        """Omitting ``time_from`` entirely keeps the model default (now)."""
        self.client.force_authenticate(user=self.booking_user)
        before = timezone.now()
        response = self.client.post(
            "/api/bookings/",
            {
                "item": str(self.item.id),
                "time_to": timezone.now() + timedelta(days=1),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        booking = Booking.objects.get(id=response.data["id"])
        assert booking.time_from is not None
        assert before <= booking.time_from <= timezone.now()

    def test_patching_time_from_to_null_rejected(self):
        """An existing booking cannot be updated to lose its start time."""
        self.client.force_authenticate(user=self.booking_user)
        booking = BookingFactory(
            user=self.booking_user,
            item=self.item,
            time_from=timezone.now(),
            time_to=timezone.now() + timedelta(days=1),
        )
        response = self.client.patch(
            f"/api/bookings/{booking.id}/",
            {"time_from": None},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "time_from" in response.data
        booking.refresh_from_db()
        assert booking.time_from is not None

    def test_is_active_false_without_time_from(self):
        """A booking without a start time is never 'active' (and comparing it
        to now would raise a TypeError)."""
        booking = BookingFactory(
            user=self.booking_user,
            item=self.item,
            time_from=None,
            time_to=timezone.now() + timedelta(days=1),
        )
        assert booking.is_active is False

    def test_confirming_legacy_booking_without_time_from_does_not_crash(self):
        """Regression: confirming a legacy/federated booking whose ``time_from``
        is NULL used to raise a TypeError in the item-status signal (HTTP 500).
        It must confirm cleanly instead."""
        booking = BookingFactory(
            user=self.booking_user,
            item=self.item,
            time_from=None,
            time_to=timezone.now() + timedelta(days=1),
        )
        self.client.force_authenticate(user=self.item_owner)
        response = self.client.patch(
            f"/api/bookings/{booking.id}/",
            {"status": BookingStatus.CONFIRMED},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        booking.refresh_from_db()
        assert booking.status == BookingStatus.CONFIRMED


class BookingVisibleWindowFilterTestCase(APITestCase):
    """The rental calendar fetches bookings with ``visible_from``/``visible_to``
    for the time range it displays. A booking must be returned when it overlaps
    that range — not when it merely exists for the item."""

    def setUp(self):
        self.client = APIClient()
        self.default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)

        self.item_owner = UserFactory()
        self.item_owner.groups.add(self.default_group)

        self.item = ItemFactory(
            user=self.item_owner, sales_type=SalesType.RENT, price="10.00"
        )
        now = timezone.now()
        # Window: 30 to 40 days out — the range the calendar would display.
        self.window_from = now + timedelta(days=30)
        self.window_to = now + timedelta(days=40)

    def _get_visible(self):
        response = self.client.get(
            "/api/public-bookings/",
            {
                "item": str(self.item.id),
                "visible_from": self.window_from.isoformat(),
                "visible_to": self.window_to.isoformat(),
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        return response

    def _make_booking(self, user, time_from, time_to, offer="10.00"):
        return BookingFactory(
            user=user,
            item=self.item,
            status=BookingStatus.CONFIRMED,
            time_from=time_from,
            time_to=time_to,
            offer=offer,
        )

    def test_only_overlapping_bookings_are_returned(self):
        booker = UserFactory()
        booker.groups.add(self.default_group)
        inside = self._make_booking(
            booker, self.window_from + timedelta(days=1), self.window_to
        )
        # Entirely before the window.
        self._make_booking(
            booker,
            self.window_from - timedelta(days=5),
            self.window_from - timedelta(days=1),
        )
        # Entirely after the window.
        self._make_booking(
            booker,
            self.window_to + timedelta(days=1),
            self.window_to + timedelta(days=5),
        )

        results = self._get_visible().data["results"]
        ids = [str(b["id"]) for b in results]
        assert str(inside.id) in ids
        assert len(ids) == 1

    def test_partially_overlapping_bookings_are_returned(self):
        booker = UserFactory()
        booker.groups.add(self.default_group)
        # Started before the window, ends inside it.
        leading = self._make_booking(
            booker,
            self.window_from - timedelta(days=2),
            self.window_from + timedelta(days=1),
        )
        # Starts inside the window, ends after it.
        trailing = self._make_booking(
            booker,
            self.window_to - timedelta(days=1),
            self.window_to + timedelta(days=2),
        )

        results = self._get_visible().data["results"]
        ids = [str(b["id"]) for b in results]
        assert set(ids) == {str(leading.id), str(trailing.id)}

    def test_open_ended_booking_is_returned(self):
        """An open-ended booking (time_to null) occupies the item until it is
        returned, so it overlaps any window that starts after it began."""
        booker = UserFactory()
        booker.groups.add(self.default_group)
        open_ended = self._make_booking(
            booker, self.window_from - timedelta(days=1), None
        )

        results = self._get_visible().data["results"]
        ids = [str(b["id"]) for b in results]
        assert str(open_ended.id) in ids

    def test_boundaries_exclude_touching_bookings(self):
        """A booking that ends exactly at the window start does not occupy any
        displayed slot, and one starting exactly at the window end belongs to
        the next view — neither is returned."""
        booker = UserFactory()
        booker.groups.add(self.default_group)
        self._make_booking(
            booker, self.window_from - timedelta(days=1), self.window_from
        )
        self._make_booking(booker, self.window_to, self.window_to + timedelta(days=1))

        results = self._get_visible().data["results"]
        assert results == []

    def test_missing_window_parameter_is_a_noop(self):
        """Without both parameters the filter must not silently drop bookings."""
        booker = UserFactory()
        booker.groups.add(self.default_group)
        booking = self._make_booking(
            booker, self.window_from + timedelta(days=1), self.window_to
        )

        response = self.client.get("/api/public-bookings/", {"item": str(self.item.id)})
        assert response.status_code == status.HTTP_200_OK, response.content
        ids = [str(b["id"]) for b in response.data["results"]]
        assert str(booking.id) in ids

    def test_pagination_pages_are_browsable(self):
        """page/page_size work together with the window filter so the calendar
        can follow next pages."""
        booker = UserFactory()
        booker.groups.add(self.default_group)
        booking_count = 3
        page_size = 2
        for offset in range(booking_count):
            self._make_booking(
                booker,
                self.window_from + timedelta(days=offset + 1),
                self.window_from + timedelta(days=offset + 2),
            )

        first = self.client.get(
            "/api/public-bookings/",
            {
                "item": str(self.item.id),
                "visible_from": self.window_from.isoformat(),
                "visible_to": self.window_to.isoformat(),
                "page": 1,
                "page_size": page_size,
            },
        )
        assert first.status_code == status.HTTP_200_OK, first.content
        assert first.data["count"] == booking_count
        assert len(first.data["results"]) == page_size
        assert first.data["next"] is not None

        second = self.client.get(
            "/api/public-bookings/",
            {
                "item": str(self.item.id),
                "visible_from": self.window_from.isoformat(),
                "visible_to": self.window_to.isoformat(),
                "page": 2,
                "page_size": page_size,
            },
        )
        assert second.status_code == status.HTTP_200_OK, second.content
        assert len(second.data["results"]) == booking_count - page_size

    def test_naive_window_parameters_are_interpreted_locally(self):
        """Window parameters without a timezone offset must not be silently
        misinterpreted: they are resolved against the project timezone."""
        booker = UserFactory()
        booker.groups.add(self.default_group)
        booking = self._make_booking(
            booker, self.window_from + timedelta(days=1), self.window_to
        )

        response = self.client.get(
            "/api/public-bookings/",
            {
                "item": str(self.item.id),
                "visible_from": self.window_from.replace(tzinfo=None).isoformat(),
                "visible_to": self.window_to.replace(tzinfo=None).isoformat(),
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        ids = [str(b["id"]) for b in response.data["results"]]
        assert str(booking.id) in ids

    def test_inverted_window_returns_nothing(self):
        """A window whose start is not before its end cannot overlap anything."""
        booker = UserFactory()
        booker.groups.add(self.default_group)
        self._make_booking(booker, self.window_from + timedelta(days=1), self.window_to)

        response = self.client.get(
            "/api/public-bookings/",
            {
                "item": str(self.item.id),
                "visible_from": self.window_to.isoformat(),
                "visible_to": self.window_from.isoformat(),
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.data["results"] == []


class BookingListQueryCountTestCase(APITestCase):
    """Guard the booking lists against N+1 queries on ``item.first_image``."""

    def setUp(self):
        self.client = APIClient()
        default_group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)
        self.user = UserFactory()
        self.user.groups.add(default_group)
        self.client.force_authenticate(user=self.user)
        self.now = timezone.now()

    def _add_booking(self, idx):
        item = ItemFactory(user=self.user)
        buf = BytesIO()
        PILImage.new("RGB", (10, 10), color="blue").save(buf, format="JPEG")
        Image.objects.create(
            item=item,
            original=SimpleUploadedFile(
                f"img-{idx}.jpg", buf.getvalue(), content_type="image/jpeg"
            ),
            ordering=0,
        )
        BookingFactory(
            user=self.user,
            item=item,
            status=BookingStatus.CONFIRMED,
            time_from=self.now + timedelta(days=idx),
            time_to=self.now + timedelta(days=idx, hours=1),
        )

    def _count_queries(self, url):
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        return len(ctx.captured_queries)

    def test_query_count_is_constant(self):
        self._add_booking(1)
        baselines = {
            url: self._count_queries(url)
            for url in ("/api/bookings/", "/api/public-bookings/")
        }
        for idx in range(2, 6):
            self._add_booking(idx)
        for url, baseline in baselines.items():
            assert self._count_queries(url) == baseline, url
