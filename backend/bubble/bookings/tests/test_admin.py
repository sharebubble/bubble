"""Tests for the booking admin: year drill-down and search-as-you-type filters."""

from datetime import datetime
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.urls import reverse

from bubble.bookings.models import Booking, BookingStatus
from bubble.bookings.tests.factories import ItemFactory
from bubble.users.tests.factories import UserFactory

VIENNA = ZoneInfo("Europe/Vienna")
CHANGELIST = reverse("admin:bookings_booking_changelist")
AUTOCOMPLETE = reverse("admin:autocomplete")


class BookingAdminTests(TestCase):
    def setUp(self):
        self.admin = UserFactory(is_staff=True, is_superuser=True)
        self.client.force_login(self.admin)
        self.alice = UserFactory(username="alice", name="Alice Example")
        self.bob = UserFactory(username="bob", name="Bob Example")
        self.room = ItemFactory(name="Guest room")
        self.drill = ItemFactory(name="Power drill")
        self.b2030 = self._book(self.alice, self.room, 2030)
        self.b2031 = self._book(self.bob, self.drill, 2031)

    def _book(self, user, item, year):
        return Booking.objects.create(
            item=item,
            user=user,
            status=BookingStatus.PENDING,
            time_from=datetime(year, 5, 1, 12, tzinfo=VIENNA),
            time_to=datetime(year, 5, 2, 12, tzinfo=VIENNA),
        )

    def _listed(self, response):
        return {b.pk for b in response.context["cl"].result_list}

    def test_changelist_renders_year_drilldown_and_search_filters(self):
        resp = self.client.get(CHANGELIST)
        assert resp.status_code == 200  # noqa: PLR2004
        body = resp.content.decode()
        # Year drill-down (date_hierarchy) above the list.
        assert "?time_from__year=2030" in body
        assert "?time_from__year=2031" in body
        # Item / user filters are autocomplete selects, not full lists.
        assert 'data-autocomplete-filter="item__id__exact"' in body
        assert 'data-autocomplete-filter="user__id__exact"' in body
        assert "admin/js/autocomplete.js" in body
        # No item is rendered as a filter option up front.
        assert f'value="{self.drill.pk}"' not in body
        assert f'value="{self.room.pk}"' not in body

    def test_filter_by_year(self):
        resp = self.client.get(CHANGELIST, {"time_from__year": 2030})
        assert self._listed(resp) == {self.b2030.pk}

    def test_filter_by_item(self):
        resp = self.client.get(CHANGELIST, {"item__id__exact": str(self.drill.pk)})
        assert resp.status_code == 200  # noqa: PLR2004
        assert self._listed(resp) == {self.b2031.pk}
        # The chosen item is shown as the selected option.
        assert "Power drill" in resp.content.decode()

    def test_filter_by_user(self):
        resp = self.client.get(CHANGELIST, {"user__id__exact": str(self.alice.pk)})
        assert self._listed(resp) == {self.b2030.pk}

    def test_item_autocomplete_searches(self):
        resp = self.client.get(
            AUTOCOMPLETE,
            {
                "app_label": "bookings",
                "model_name": "booking",
                "field_name": "item",
                "term": "drill",
            },
        )
        assert resp.status_code == 200, resp.content  # noqa: PLR2004
        ids = {r["id"] for r in resp.json()["results"]}
        assert ids == {str(self.drill.pk)}

    def test_user_autocomplete_searches_username(self):
        resp = self.client.get(
            AUTOCOMPLETE,
            {
                "app_label": "bookings",
                "model_name": "booking",
                "field_name": "user",
                "term": "alice",
            },
        )
        assert resp.status_code == 200, resp.content  # noqa: PLR2004
        ids = {r["id"] for r in resp.json()["results"]}
        assert ids == {str(self.alice.pk)}

    def test_change_form_uses_autocomplete_for_accepted_by(self):
        resp = self.client.get(
            reverse("admin:bookings_booking_change", args=[self.b2030.pk])
        )
        assert resp.status_code == 200  # noqa: PLR2004
        assert 'data-field-name="accepted_by"' in resp.content.decode()
