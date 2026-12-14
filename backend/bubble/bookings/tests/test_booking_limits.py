"""Tests for per-item booking rules: minimum duration and the booking limit."""

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth.models import Group
from django.test import TestCase
from django.utils import timezone
from djmoney.money import Money
from guardian.shortcuts import assign_perm
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from bubble.bookings import limits
from bubble.bookings.models import Booking, BookingStatus
from bubble.bookings.tests.factories import ItemFactory
from bubble.caldav.models import CalendarLink
from bubble.core.permissions_config import DefaultGroup
from bubble.items.models import BookingQuotaPeriod, SalesType
from bubble.users.tests.factories import UserFactory

VIENNA = ZoneInfo("Europe/Vienna")


def at(*args):
    """An aware datetime in the instance time zone (far enough in the future
    that no booking is short-notice unless a test says so)."""
    return datetime(*args, tzinfo=VIENNA)


# --- pure helpers -------------------------------------------------------------


class LimitHelperTests(TestCase):
    def setUp(self):
        self.item = ItemFactory(booking_quota_hours=96)

    def test_charged_has_one_minute_tolerance(self):
        start = at(2030, 5, 1, 12)
        assert limits.charged(start, start + timedelta(hours=23, minutes=59)) == (
            timedelta(hours=23, minutes=58)
        )
        assert limits.charged(start, start + timedelta(seconds=30)) == timedelta(0)

    def test_period_bounds_year_and_month(self):
        moment = at(2030, 5, 17, 10)
        assert limits.period_bounds(self.item, moment) == (
            at(2030, 1, 1),
            at(2031, 1, 1),
        )
        self.item.booking_quota_period = BookingQuotaPeriod.MONTH
        assert limits.period_bounds(self.item, moment) == (
            at(2030, 5, 1),
            at(2030, 6, 1),
        )
        assert limits.period_bounds(self.item, at(2030, 12, 31, 23)) == (
            at(2030, 12, 1),
            at(2031, 1, 1),
        )

    def test_split_at_year_boundary(self):
        pieces = limits.split_at_period_boundaries(
            self.item, at(2030, 12, 30, 12), at(2031, 1, 2, 12)
        )
        assert pieces == [
            (at(2030, 12, 30, 12), at(2031, 1, 1)),
            (at(2031, 1, 1), at(2031, 1, 2, 12)),
        ]

    def test_split_merges_slivers(self):
        pieces = limits.split_at_period_boundaries(
            self.item, at(2030, 12, 30, 12), at(2031, 1, 1, 0, 0, 30)
        )
        assert pieces == [(at(2030, 12, 30, 12), at(2031, 1, 1, 0, 0, 30))]

    def test_split_monthly(self):
        self.item.booking_quota_period = BookingQuotaPeriod.MONTH
        pieces = limits.split_at_period_boundaries(
            self.item, at(2030, 1, 31, 12), at(2030, 3, 1, 12)
        )
        assert [p[0] for p in pieces] == [
            at(2030, 1, 31, 12),
            at(2030, 2, 1),
            at(2030, 3, 1),
        ]

    def test_format_duration(self):
        assert limits.format_duration(timedelta(days=4)) == "4 days"
        assert limits.format_duration(timedelta(hours=36)) == "1 day 12 hours"
        assert limits.format_duration(timedelta(0)) == "0 hours"
        assert limits.format_duration(-timedelta(hours=47, minutes=59)) == "-2 days"

    def test_split_offer_adds_up(self):
        pieces = [
            (at(2030, 12, 31), at(2031, 1, 1)),
            (at(2031, 1, 1), at(2031, 1, 3)),
        ]
        parts = limits.split_offer(Money("100.00", "EUR"), pieces)
        assert parts == [Money("33.33", "EUR"), Money("66.67", "EUR")]
        assert limits.split_offer(None, pieces) == [None, None]


# --- REST API -----------------------------------------------------------------


class BookingRulesAPITestCase(APITestCase):
    def setUp(self):
        self.client = APIClient()
        group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)
        self.owner = UserFactory()
        self.booker = UserFactory()
        self.friend = UserFactory()
        for user in (self.owner, self.booker, self.friend):
            user.groups.add(group)
        # Guest room: free to borrow, min. 24 h, 4 days per person and year,
        # bookings made at most 48 h ahead don't count.
        self.item = ItemFactory(
            user=self.owner,
            sales_type=SalesType.BORROW,
            price=None,
            min_booking_hours=24,
            booking_quota_hours=96,
            booking_quota_short_notice_hours=48,
        )

    def book(self, user, time_from, time_to, **extra):
        self.client.force_authenticate(user=user)
        payload = {"item": str(self.item.id), "time_from": time_from, **extra}
        if time_to is not None:
            payload["time_to"] = time_to
        return self.client.post("/api/bookings/", payload, format="json")

    def make_counted(self, user, time_from, hours, booking_status):
        return Booking.objects.create(
            item=self.item,
            user=user,
            time_from=time_from,
            time_to=time_from + timedelta(hours=hours),
            status=booking_status,
        )

    # -- minimum duration ------------------------------------------------------

    def test_min_duration_accepts_until_2359(self):
        start = at(2030, 5, 1, 0)
        resp = self.book(self.booker, start, start + timedelta(hours=23, minutes=59))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content

    def test_min_duration_refuses_shorter_bookings(self):
        start = at(2030, 5, 1, 0)
        resp = self.book(self.booker, start, start + timedelta(hours=20))
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in resp.data

    def test_min_duration_applies_to_owner(self):
        start = at(2030, 5, 1, 0)
        resp = self.book(self.owner, start, start + timedelta(hours=20))
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in resp.data

    def test_min_duration_applies_to_short_notice_bookings(self):

        start = timezone.now() + timedelta(hours=2)
        resp = self.book(self.booker, start, start + timedelta(hours=2))
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    # -- quota -----------------------------------------------------------------

    def test_quota_allows_up_to_the_limit_and_flags_beyond(self):
        resp = self.book(self.booker, at(2030, 3, 1), at(2030, 3, 3))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert resp.data["counts_toward_quota"] is True
        # Pending requests count: approve it so a second request is allowed
        # (only one pending request per item and user).
        Booking.objects.filter(pk=resp.data["id"]).update(
            status=BookingStatus.CONFIRMED
        )
        resp = self.book(self.booker, at(2030, 6, 1), at(2030, 6, 3))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        Booking.objects.filter(pk=resp.data["id"]).update(
            status=BookingStatus.CONFIRMED
        )
        resp = self.book(self.booker, at(2030, 9, 1), at(2030, 9, 2))
        # Beyond the limit: still allowed, but it waits for the owner.
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert resp.data["exceeds_quota"] is True
        assert resp.data["status"] == BookingStatus.PENDING
        booking = Booking.objects.get(pk=resp.data["id"])
        note = booking.messages.order_by("created_at").last().message
        assert "4 days" in note
        assert "0 hours left in 2030" in note
        assert "becomes -1 day" in note

    def test_within_the_limit_is_not_flagged(self):
        resp = self.book(self.booker, at(2030, 3, 1), at(2030, 3, 3))
        assert resp.data["exceeds_quota"] is False
        assert Booking.objects.get(pk=resp.data["id"]).messages.count() == 1

    def test_quota_is_per_year(self):
        self.make_counted(self.booker, at(2030, 3, 1), 96, BookingStatus.COMPLETED)
        resp = self.book(self.booker, at(2031, 3, 1), at(2031, 3, 2))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content

    def test_pending_counts_cancelled_and_rejected_do_not(self):
        self.make_counted(self.booker, at(2030, 3, 1), 48, BookingStatus.CANCELLED)
        self.make_counted(self.booker, at(2030, 4, 1), 48, BookingStatus.REJECTED)
        self.make_counted(self.booker, at(2030, 5, 1), 72, BookingStatus.CONFIRMED)
        resp = self.book(self.booker, at(2030, 6, 1), at(2030, 6, 2))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        # That pending request now uses up the rest.
        Booking.objects.filter(pk=resp.data["id"]).update(
            status=BookingStatus.CONFIRMED
        )
        resp = self.book(self.booker, at(2030, 8, 1), at(2030, 8, 2))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert resp.data["exceeds_quota"] is True

    def test_owner_is_limited_too(self):
        # Owner bookings are normally confirmed at once; beyond the limit they
        # wait for an approval like everyone else's.
        self.make_counted(self.owner, at(2030, 3, 1), 96, BookingStatus.CONFIRMED)
        resp = self.book(self.owner, at(2030, 6, 1), at(2030, 6, 2))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert resp.data["exceeds_quota"] is True
        assert Booking.objects.get(pk=resp.data["id"]).status == (BookingStatus.PENDING)

    def test_co_owner_is_limited_too(self):
        assign_perm("change_item", self.friend, self.item)
        self.make_counted(self.friend, at(2030, 3, 1), 96, BookingStatus.CONFIRMED)
        resp = self.book(self.friend, at(2030, 6, 1), at(2030, 6, 2))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert Booking.objects.get(pk=resp.data["id"]).status == (BookingStatus.PENDING)

    def test_self_service_does_not_confirm_beyond_the_limit(self):
        self.item.rental_self_service = True
        self.item.save()
        self.make_counted(self.booker, at(2030, 3, 1), 96, BookingStatus.CONFIRMED)
        resp = self.book(self.booker, at(2030, 6, 1), at(2030, 6, 2))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert Booking.objects.get(pk=resp.data["id"]).status == (BookingStatus.PENDING)

    def test_owner_approval_leaves_a_negative_balance(self):
        self.make_counted(self.booker, at(2030, 3, 1), 72, BookingStatus.CONFIRMED)
        resp = self.book(self.booker, at(2030, 6, 1), at(2030, 6, 3))
        assert resp.data["exceeds_quota"] is True
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(
            f"/api/bookings/{resp.data['id']}/",
            {"status": BookingStatus.CONFIRMED},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.data["exceeds_quota"] is True

        self.client.force_authenticate(user=self.booker)
        resp = self.client.get(
            "/api/bookings/quota/",
            {"item": str(self.item.id), "at": at(2030, 1, 1).isoformat()},
        )
        # 96 h limit - 72 h - (48 h - 1 min) = about -24 h.
        assert round(resp.data["remaining_hours"]) == -24  # noqa: PLR2004

    def test_rescheduling_beyond_the_limit_needs_approval_again(self):
        booking = self.make_counted(
            self.booker, at(2030, 3, 1), 48, BookingStatus.CONFIRMED
        )
        self.client.force_authenticate(user=self.booker)
        resp = self.client.patch(
            f"/api/bookings/{booking.pk}/",
            {"time_from": at(2030, 3, 1), "time_to": at(2030, 3, 7)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        booking.refresh_from_db()
        assert booking.exceeds_quota is True
        assert booking.status == BookingStatus.PENDING

    def test_owner_rescheduling_beyond_the_limit_keeps_it_confirmed(self):
        booking = self.make_counted(
            self.booker, at(2030, 3, 1), 48, BookingStatus.CONFIRMED
        )
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(
            f"/api/bookings/{booking.pk}/",
            {"time_from": at(2030, 3, 1), "time_to": at(2030, 3, 7)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        booking.refresh_from_db()
        assert booking.exceeds_quota is True
        assert booking.status == BookingStatus.CONFIRMED

    def test_shortening_below_the_limit_clears_the_flag(self):
        self.make_counted(self.booker, at(2030, 3, 1), 72, BookingStatus.CONFIRMED)
        resp = self.book(self.booker, at(2030, 6, 1), at(2030, 6, 3))
        assert resp.data["exceeds_quota"] is True
        resp = self.client.patch(
            f"/api/bookings/{resp.data['id']}/",
            {"time_from": at(2030, 6, 1), "time_to": at(2030, 6, 2)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.data["exceeds_quota"] is False

    def test_friend_can_book_on_behalf(self):
        self.make_counted(self.booker, at(2030, 3, 1), 96, BookingStatus.CONFIRMED)
        resp = self.book(
            self.friend,
            at(2030, 6, 1),
            at(2030, 6, 2),
            booked_for="for my friend",
        )
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        booking = Booking.objects.get(pk=resp.data["id"])
        assert booking.user == self.friend
        assert booking.booked_for == "for my friend"

    def test_short_notice_bookings_do_not_count(self):

        start = timezone.now() + timedelta(hours=24)
        # Use up the whole limit of the period the new booking falls into.
        period_start, _end = limits.period_bounds(self.item, start)
        self.make_counted(self.booker, period_start, 96, BookingStatus.COMPLETED)
        resp = self.book(self.booker, start, start + timedelta(hours=24))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert resp.data["counts_toward_quota"] is False

    def test_short_notice_flag_is_stored(self):

        start = timezone.now() + timedelta(hours=24)
        resp = self.book(self.booker, start, start + timedelta(hours=24))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert Booking.objects.get(pk=resp.data["id"]).counts_toward_quota is False

    def test_rescheduling_far_ahead_makes_it_count(self):

        start = timezone.now() + timedelta(hours=24)
        resp = self.book(self.booker, start, start + timedelta(hours=24))
        booking_id = resp.data["id"]
        resp = self.client.patch(
            f"/api/bookings/{booking_id}/",
            {"time_from": at(2030, 5, 1), "time_to": at(2030, 5, 2)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert Booking.objects.get(pk=booking_id).counts_toward_quota is True

    def test_editing_excludes_the_booking_itself(self):
        booking = self.make_counted(
            self.booker, at(2030, 3, 1), 96, BookingStatus.PENDING
        )
        self.client.force_authenticate(user=self.booker)
        resp = self.client.patch(
            f"/api/bookings/{booking.pk}/",
            {"time_from": at(2030, 4, 1), "time_to": at(2030, 4, 5)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content

    def test_reviving_a_cancelled_booking_is_checked(self):
        cancelled = self.make_counted(
            self.booker, at(2030, 3, 1), 48, BookingStatus.CANCELLED
        )
        self.make_counted(self.booker, at(2030, 5, 1), 96, BookingStatus.CONFIRMED)
        self.client.force_authenticate(user=self.booker)
        resp = self.client.patch(
            f"/api/bookings/{cancelled.pk}/",
            {"status": BookingStatus.PENDING},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        cancelled.refresh_from_db()
        assert cancelled.exceeds_quota is True

    def test_open_ended_bookings_are_refused(self):
        self.item.rental_open_end = True
        self.item.save()
        resp = self.book(self.booker, at(2030, 5, 1), None)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in resp.data

    def test_items_without_rules_are_unaffected(self):
        item = ItemFactory(user=self.owner, rental_open_end=True)
        self.client.force_authenticate(user=self.booker)
        resp = self.client.post(
            "/api/bookings/",
            {"item": str(item.id), "time_from": at(2030, 5, 1)},
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED, resp.content

    # -- splitting at period boundaries ---------------------------------------

    def test_booking_over_new_year_is_split(self):
        resp = self.book(self.booker, at(2030, 12, 31, 12), at(2031, 1, 1, 12))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        first = Booking.objects.get(pk=resp.data["id"])
        assert first.time_to == at(2031, 1, 1)
        second = first.split_parts.get()
        assert second.time_from == at(2031, 1, 1)
        assert second.time_to == at(2031, 1, 1, 12)
        assert second.user == self.booker
        assert second.status == BookingStatus.PENDING
        assert first.messages.exists()
        assert second.messages.exists()

    def test_split_parts_are_charged_to_their_own_year(self):
        self.make_counted(self.booker, at(2031, 3, 1), 90, BookingStatus.CONFIRMED)
        # 12 h fall into 2031, where only 6 h are left.
        resp = self.book(self.booker, at(2030, 12, 31, 0), at(2031, 1, 1, 12))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        first = Booking.objects.get(pk=resp.data["id"])
        assert first.exceeds_quota is True
        assert "2031" in first.messages.order_by("created_at").last().message

    def test_split_shares_the_offer(self):
        item = ItemFactory(
            user=self.owner,
            booking_quota_hours=200,
            price=Decimal("1.00"),
        )
        self.client.force_authenticate(user=self.booker)
        resp = self.client.post(
            "/api/bookings/",
            {
                "item": str(item.id),
                "time_from": at(2030, 12, 31, 0),
                "time_to": at(2031, 1, 2, 0),
                "offer": "48.00",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        first = Booking.objects.get(pk=resp.data["id"])
        second = first.split_parts.get()
        assert first.offer.amount == Decimal("24.00")
        assert second.offer.amount == Decimal("24.00")

    def test_owner_booking_over_new_year_confirms_all_parts(self):
        resp = self.book(self.owner, at(2030, 12, 31, 12), at(2031, 1, 1, 12))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        first = Booking.objects.get(pk=resp.data["id"])
        assert first.status == BookingStatus.CONFIRMED
        assert first.split_parts.get().status == BookingStatus.CONFIRMED

    def test_confirming_one_part_confirms_the_others(self):
        resp = self.book(self.booker, at(2030, 12, 31, 12), at(2031, 1, 1, 12))
        first = Booking.objects.get(pk=resp.data["id"])
        second = first.split_parts.get()
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(
            f"/api/bookings/{second.pk}/",
            {"status": BookingStatus.CONFIRMED},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        first.refresh_from_db()
        assert first.status == BookingStatus.CONFIRMED

    def test_cancelling_one_part_cancels_the_others(self):
        resp = self.book(self.booker, at(2030, 12, 31, 12), at(2031, 1, 1, 12))
        first = Booking.objects.get(pk=resp.data["id"])
        resp = self.client.patch(
            f"/api/bookings/{first.pk}/",
            {"status": BookingStatus.CANCELLED},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert first.split_parts.get().status == BookingStatus.CANCELLED

    def test_rescheduling_a_part_across_the_boundary_is_refused(self):
        resp = self.book(self.booker, at(2030, 6, 1), at(2030, 6, 2))
        resp = self.client.patch(
            f"/api/bookings/{resp.data['id']}/",
            {"time_from": at(2030, 12, 31, 12), "time_to": at(2031, 1, 1, 12)},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "time_to" in resp.data

    def test_monthly_period_splits_at_month_end(self):
        self.item.booking_quota_period = BookingQuotaPeriod.MONTH
        self.item.save()
        resp = self.book(self.booker, at(2030, 5, 31, 12), at(2030, 6, 1, 12))
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        first = Booking.objects.get(pk=resp.data["id"])
        assert first.time_to == at(2030, 6, 1)

    # -- quota endpoint --------------------------------------------------------

    def test_quota_endpoint_reports_usage(self):
        self.make_counted(self.booker, at(2030, 3, 1), 24, BookingStatus.CONFIRMED)
        self.client.force_authenticate(user=self.booker)
        resp = self.client.get(
            "/api/bookings/quota/",
            {"item": str(self.item.id), "at": at(2030, 7, 1).isoformat()},
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.data["limit_hours"] == 96  # noqa: PLR2004
        assert resp.data["min_booking_hours"] == 24  # noqa: PLR2004
        assert resp.data["period"] == "year"
        assert resp.data["short_notice_hours"] == 48  # noqa: PLR2004
        assert round(resp.data["remaining_hours"], 2) == round(96 - (24 - 1 / 60), 2)
        assert resp.data["counts_toward_quota"] is True

    def test_quota_endpoint_without_limit(self):
        item = ItemFactory(user=self.owner)
        self.client.force_authenticate(user=self.booker)
        resp = self.client.get("/api/bookings/quota/", {"item": str(item.id)})
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.data["limit_hours"] is None
        assert resp.data["remaining_hours"] is None
        assert resp.data["counts_toward_quota"] is False

    def test_quota_endpoint_unknown_item(self):
        self.client.force_authenticate(user=self.booker)
        resp = self.client.get("/api/bookings/quota/", {"item": str(uuid.uuid4())})
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    # -- item settings ---------------------------------------------------------

    def test_item_quota_cannot_be_combined_with_open_end(self):
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(
            f"/api/items/{self.item.id}/",
            {"rental_open_end": True},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "booking_quota_hours" in resp.data


# --- other channels -----------------------------------------------------------


class BookingRulesCalDAVTests(TestCase):
    def setUp(self):
        self.owner = UserFactory()
        self.user = UserFactory()
        self.item = ItemFactory(
            user=self.owner,
            sales_type=SalesType.BORROW,
            price=None,
            booking_quota_hours=24,
        )
        link = CalendarLink.get_or_create_for_user(self.user)
        self.calendar = f"/caldav/dav/{link.secret}/{self.item.id}/"

    def _put(self, name, start, end):
        body = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            f"UID:{name}\r\nDTSTART:{start}\r\nDTEND:{end}\r\n"
            "SUMMARY:Request\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        return self.client.generic(
            "PUT", f"{self.calendar}{name}.ics", data=body, content_type="text/calendar"
        )

    def test_put_within_quota(self):
        resp = self._put("ok", "20300601T080000Z", "20300601T200000Z")
        assert resp.status_code == status.HTTP_201_CREATED, resp.content

    def test_put_over_quota_needs_approval(self):
        resp = self._put("big", "20300601T080000Z", "20300603T080000Z")
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        booking = Booking.objects.get(item=self.item)
        assert booking.status == BookingStatus.PENDING
        assert booking.exceeds_quota is True

    def test_put_across_new_year_is_forbidden(self):
        resp = self._put("ny", "20301231T120000Z", "20310101T120000Z")
        assert resp.status_code == status.HTTP_403_FORBIDDEN


class BookingRulesFederationTests(TestCase):
    def setUp(self):
        from bubble.federation.models import (
            AllowlistState,
            RemoteActor,
            RemoteInstance,
        )

        self.owner = UserFactory()
        self.item = ItemFactory(
            user=self.owner,
            sales_type=SalesType.BORROW,
            price=None,
            booking_quota_hours=24,
        )
        instance = RemoteInstance.objects.create(
            domain="peer.example",
            allowlist_state=AllowlistState.ALLOWED,
            inbox_url="https://peer.example/federation/inbox",
        )
        self.actor = RemoteActor.objects.create(
            instance=instance,
            ap_id="https://peer.example/federation/users/rem",
            preferred_username="rem",
            name="Remote",
            inbox_url="https://peer.example/federation/users/rem/inbox",
            shared_inbox_url="https://peer.example/federation/inbox",
            public_key_pem="",
        )

    def _offer(self, start, end):
        from bubble.federation.tasks import _handle_offer_booking

        ap_id = f"https://peer.example/federation/bookings/{uuid.uuid4()}"
        _handle_offer_booking(
            {
                "actor": self.actor.ap_id,
                "object": {
                    "id": ap_id,
                    "type": "bubble:BookingProposal",
                    "object": f"https://bubble.test/federation/items/{self.item.pk}",
                    "startTime": start,
                    "endTime": end,
                },
            }
        )
        return Booking.objects.get(ap_id=ap_id)

    @patch("bubble.federation.outbox.publish_booking_reject")
    @patch("bubble.federation.tasks.fetch_remote_actor")
    def test_remote_booking_within_quota_is_pending(self, mock_fetch, mock_reject):
        mock_fetch.return_value = self.actor
        booking = self._offer("2030-06-01T08:00:00Z", "2030-06-01T20:00:00Z")
        assert booking.status == BookingStatus.PENDING
        mock_reject.assert_not_called()

    @patch("bubble.federation.outbox.publish_booking_reject")
    @patch("bubble.federation.tasks.fetch_remote_actor")
    def test_remote_booking_over_quota_waits_for_owner(self, mock_fetch, mock_reject):
        mock_fetch.return_value = self.actor
        booking = self._offer("2030-06-01T08:00:00Z", "2030-06-03T08:00:00Z")
        assert booking.status == BookingStatus.PENDING
        assert booking.exceeds_quota is True
        mock_reject.assert_not_called()

    @patch("bubble.federation.outbox.publish_booking_reject")
    @patch("bubble.federation.tasks.fetch_remote_actor")
    def test_remote_booking_across_new_year_is_rejected(self, mock_fetch, mock_reject):
        mock_fetch.return_value = self.actor
        booking = self._offer("2030-12-31T12:00:00Z", "2031-01-01T12:00:00Z")
        assert booking.status == BookingStatus.REJECTED
        mock_reject.assert_called_once_with(booking)


class BookingCreatedMessageTests(APITestCase):
    def test_message_shows_zero_amount_without_offer(self):
        group, _ = Group.objects.get_or_create(name=DefaultGroup.DEFAULT)
        booker = UserFactory()
        booker.groups.add(group)
        item = ItemFactory(sales_type=SalesType.BORROW, price=None)
        self.client.force_authenticate(user=booker)
        resp = self.client.post(
            "/api/bookings/",
            {
                "item": str(item.id),
                "time_from": at(2030, 5, 1),
                "time_to": at(2030, 5, 2),
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        message = Booking.objects.get(pk=resp.data["id"]).messages.get().message
        assert "None" not in message
        assert "0.00" in message
