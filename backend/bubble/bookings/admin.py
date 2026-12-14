from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from simple_history.admin import SimpleHistoryAdmin

from bubble.core.admin_filters import AutocompleteListFilter, autocomplete_filter_media

from .models import Booking


@admin.register(Booking)
class BookingAdmin(SimpleHistoryAdmin):
    list_display = (
        "item",
        "user",
        "status",
        "time_from",
        "time_to",
        "confirmed_price",
        "created_at",
    )
    # Year / month / day drill-down above the list, by booking start.
    date_hierarchy = "time_from"
    # Item and user filters search as you type instead of listing every
    # item / user in the sidebar.
    list_filter = (
        ("item", AutocompleteListFilter),
        ("user", AutocompleteListFilter),
        "status",
        "counts_toward_quota",
        "exceeds_quota",
    )
    search_fields = ("item__name", "user__username", "user__name")
    ordering = ("-created_at",)
    list_select_related = ("item", "user")
    autocomplete_fields = ("item", "user", "accepted_by")
    raw_id_fields = ("split_from",)
    readonly_fields = ("created_at", "updated_at", "ap_id")

    @property
    def media(self):
        return super().media + autocomplete_filter_media(
            self,
            Booking._meta.get_field("item"),  # noqa: SLF001
        )

    @admin.display(description=_("Confirmed price"))
    def confirmed_price(self, obj):
        """The effective price agreed for this booking.

        Prefers an agreed counter-offer, then the booker's offer, then the
        computed rental total, falling back to the item's listed price. Uses
        explicit None checks so a zero-valued offer is honoured.
        """
        if obj.counter_offer is not None:
            price = obj.counter_offer
        elif obj.offer is not None:
            price = obj.offer
        elif obj.rental_price is not None:
            price = obj.rental_price
        else:
            price = obj.item.price
        if price is None:
            return None
        return f"{price.amount} {price.currency}"
