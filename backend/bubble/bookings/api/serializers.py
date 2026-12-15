from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from bubble.bookings.limits import BookingRuleError, plan_booking
from bubble.bookings.models import Booking, BookingStatus, Message
from bubble.bookings.quick_rent import QuickRentResult, is_open_ended_running
from bubble.items.api.serializers import ItemMinimalSerializer
from bubble.items.models import BookingQuotaPeriod, Item, SalesType
from bubble.users.api.serializers import UserSerializer


def _validate_non_negative(value):
    """Reject negative prices: an offer of 0 means "free", below that is invalid."""
    if value is not None and value.amount < 0:
        raise serializers.ValidationError(_("The price cannot be negative."))


class RemoteActorMinimalSerializer(serializers.Serializer):
    """Read-only minimal representation of a federated RemoteActor."""

    ap_id = serializers.URLField(read_only=True)
    username = serializers.CharField(read_only=True)
    display_name = serializers.CharField(read_only=True)


class BookingSerializer(serializers.ModelSerializer):
    """Detailed serializer for Booking where `item` is represented only by UUID."""

    item = serializers.PrimaryKeyRelatedField(queryset=Item.objects.published())
    item_details = ItemMinimalSerializer(read_only=True, source="item")
    user = UserSerializer(read_only=True)
    remote_booker_actor = RemoteActorMinimalSerializer(read_only=True)
    unread_messages_count = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            "id",
            "status",
            "item",
            "item_details",
            "user",
            "remote_booker_actor",
            "time_from",
            "time_to",
            "offer",
            "counter_offer",
            "accepted_by",
            "booked_for",
            "counts_toward_quota",
            "exceeds_quota",
            "split_from",
            "created_at",
            "updated_at",
            "unread_messages_count",
        ]
        read_only_fields = [
            "id",
            "user",
            "remote_booker_actor",
            "counts_toward_quota",
            "exceeds_quota",
            "split_from",
            "created_at",
            "updated_at",
        ]

    def get_unread_messages_count(self, obj) -> int | None:
        """Return unread_messages_count if it exists as an annotated field."""
        return getattr(obj, "unread_messages_count", None)

    def validate(self, attrs):
        """
        Validate that if time_to is not set, the item must allow open-ended rentals.
        """
        # On PATCH requests the item field may be absent from attrs; fall back to
        # the existing instance's item so the check still applies.
        time_to = (
            attrs.get("time_to")
            if "time_to" in attrs
            else getattr(self.instance, "time_to", None)
        )
        item = attrs.get("item") or getattr(self.instance, "item", None)

        # If time_to is not provided and we're creating/updating
        # Allow missing time_to for items that are sale-only. Sale-type items
        # (sell, donate, want_buy) don't need an end time, so treat them as exempt.
        is_sale_item = item and item.sales_type in (
            SalesType.SELL,
            SalesType.DONATE,
            SalesType.WANT_BUY,
        )

        if time_to is None and item and not item.rental_open_end and not is_sale_item:
            raise serializers.ValidationError(
                {
                    "time_to": (
                        "End time is required for this item. "
                        "The item does not allow open-ended rentals."
                    )
                }
            )

        # check that no pending booking request for the same item and user exists
        user = self.context["request"].user
        if (
            not self.instance
            and Booking.objects.filter(
                item=item, user=user, status=BookingStatus.PENDING
            ).exists()
        ):
            raise serializers.ValidationError(
                _("You already have a pending booking request for this item.")
            )

        # validate offer and counter_offer logic
        offer = attrs.get("offer", None)
        booking_status = attrs.get("status", None) or getattr(
            self.instance, "status", None
        )
        if (
            self.instance
            and offer is not None
            and booking_status != BookingStatus.PENDING
        ):
            raise serializers.ValidationError(
                {"offer": _("Offer can only be set for pending bookings.")}
            )
        counter_offer = attrs.get("counter_offer", None)
        if (
            self.instance
            and counter_offer is not None
            and booking_status != BookingStatus.PENDING
        ):
            raise serializers.ValidationError(
                {
                    "counter_offer": _(
                        "Counter-offer can only be set for pending bookings."
                    )
                }
            )

        self._apply_booking_rules(attrs, item, time_to)

        return super().validate(attrs)

    # Statuses that use up the booking limit; reviving a booking from any
    # other status (e.g. cancelled -> pending) must pass the rules again.
    QUOTA_STATUSES = (
        BookingStatus.PENDING,
        BookingStatus.CONFIRMED,
        BookingStatus.IN_PROGRESS,
        BookingStatus.COMPLETED,
    )

    def _apply_booking_rules(self, attrs, item, time_to):
        """Check the item's minimum duration and booking limit.

        Runs on create, when the time range changes, and when a cancelled or
        rejected booking is revived. Stores ``counts_toward_quota`` and
        ``exceeds_quota``, and keeps the plan on ``self.booking_plan``: for a
        new booking that crosses into a new quota period it holds the ranges
        of the parts (the first part's end becomes this booking's
        ``time_to``; the view creates the other parts).
        """
        self.booking_plan = None
        if item is None:
            return
        instance = self.instance
        if instance is not None:
            times_changed = "time_from" in attrs or "time_to" in attrs
            new_status = attrs.get("status", instance.status)
            revived = (
                instance.status not in self.QUOTA_STATUSES
                and new_status in self.QUOTA_STATUSES
            )
            if not (times_changed or revived):
                return

        time_from = attrs.get("time_from") or getattr(instance, "time_from", None)
        if time_from is None:
            # Omitted on create: the model default ("now") applies; pin it so
            # the checked range is the saved one.
            time_from = timezone.now()
            attrs["time_from"] = time_from

        if instance is not None:
            booker = {
                "user": instance.user,
                "remote_actor": instance.remote_booker_actor,
            }
        else:
            booker = {"user": self.context["request"].user}

        try:
            plan = plan_booking(
                item,
                time_from,
                time_to,
                instance=instance,
                allow_split=instance is None,
                **booker,
            )
        except BookingRuleError as exc:
            raise serializers.ValidationError(exc.as_dict(), code=exc.code) from exc

        attrs["counts_toward_quota"] = plan.counts_toward_quota
        attrs["exceeds_quota"] = plan.exceeds_quota
        self.booking_plan = plan
        if plan.exceeds_quota and instance is not None:
            self._require_owner_approval(attrs, instance, item)
        if plan.is_split:
            attrs["time_to"] = plan.pieces[0][1]

    def _require_owner_approval(self, attrs, instance, item):
        """Send a booking rescheduled beyond the limit back to the owner.

        Only owners and co-owners may approve going over the limit, so when
        the booker moves or extends an approved booking past it, the booking
        is pending again until an owner approves it.
        """
        request_user = self.context["request"].user
        if request_user.has_perm("change_item", item):
            return
        new_status = attrs.get("status", instance.status)
        if new_status in (BookingStatus.CONFIRMED, BookingStatus.IN_PROGRESS):
            attrs["status"] = BookingStatus.PENDING

    def validate_time_from(self, value):
        """Require a start time when one is explicitly submitted.

        A booking without ``time_from`` cannot be placed on any calendar and —
        worse — turns into an unbounded ``tstzrange(NULL, time_to)`` in the
        overlap exclusion constraint, blocking every other booking up to
        ``time_to``. Omitting the field entirely is still allowed and falls
        back to the model default ("now").
        """
        if value is None:
            raise serializers.ValidationError(_("A booking requires a start time."))
        return value

    def validate_status(self, value):
        """Ensure that status is a valid BookingStatus.

        The fulfillment transitions (IN_PROGRESS handover and COMPLETED via the
        ownership transfer / return) must go through the dedicated
        ``confirm_received`` / ``confirm_returned`` actions, so they cannot be set
        through a plain status PATCH. The booker may only cancel or revert to
        pending; completing a rental is reserved for the item owner.
        """
        if self.instance and value == BookingStatus.IN_PROGRESS:
            msg = _("Use the confirm-received action to start a rental.")
            raise serializers.ValidationError(msg)

        # A confirmed/in-progress booking whose rental period has already ended
        # actually happened - cancelling it after the fact wouldn't undo
        # anything and would misrepresent what took place. A still-pending
        # request that simply timed out without ever being accepted is
        # unaffected: cancelling it is how a stale request gets cleared out.
        if (
            self.instance
            and value == BookingStatus.CANCELLED
            and self.instance.status
            in (BookingStatus.CONFIRMED, BookingStatus.IN_PROGRESS)
            and self.instance.time_to
            and self.instance.time_to <= timezone.now()
        ):
            msg = _("This booking has already ended and can no longer be cancelled.")
            raise serializers.ValidationError(msg)

        # A running rental without an end date did happen: it is ended by
        # returning the item (the ``return`` action), not by cancelling it.
        if (
            self.instance
            and value == BookingStatus.CANCELLED
            and is_open_ended_running(self.instance)
        ):
            msg = _("A running rental is ended by returning the item.")
            raise serializers.ValidationError(msg)

        user = self.context["request"].user

        if (
            self.instance
            and user == self.instance.user
            and value
            not in (
                BookingStatus.CANCELLED,
                BookingStatus.PENDING,
            )
        ):
            msg = _("Invalid status change.")
            raise serializers.ValidationError(msg)

        return value

    def validate_offer(self, value):
        """Ensure that offer can only be updated for pending items"""
        user = self.context["request"].user

        if self.instance and user != self.instance.user:
            msg = _("You cannot set an offer if you're not the owner.")
            raise serializers.ValidationError(msg)

        _validate_non_negative(value)
        return value

    def validate_counter_offer(self, value):
        """Ensure that counter_offer can only be changed by the item owner."""
        user = self.context["request"].user

        if self.instance and user == self.instance.user:
            msg = _("You cannot set a counter-offer on your own booking.")
            raise serializers.ValidationError(msg)

        _validate_non_negative(value)
        return value


class BookingListSerializer(BookingSerializer):
    item = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Booking
        fields = [
            "id",
            "status",
            "item",
            "item_details",
            "user",
            "created_at",
            "time_from",
            "time_to",
            "booked_for",
            "split_from",
            "unread_messages_count",
        ]


class MessageSerializer(serializers.ModelSerializer):
    """Serializer for Message model. Booking is referenced by UUID."""

    booking = serializers.PrimaryKeyRelatedField(queryset=Booking.objects.all())
    sender = serializers.StringRelatedField(read_only=True)
    remote_sender_actor = RemoteActorMinimalSerializer(read_only=True)

    class Meta:
        model = Message
        fields = [
            "id",
            "booking",
            "sender",
            "remote_sender_actor",
            "created_at",
            "message",
            "is_read",
        ]
        read_only_fields = ["id", "sender", "remote_sender_actor", "created_at"]


def _money_amount(money) -> str | None:
    """Return the decimal amount of a Money value as a string, or None."""
    if money is None:
        return None
    amount = getattr(money, "amount", None)
    return None if amount is None else str(amount)


def _money_currency(money) -> str:
    """Return the ISO currency code of a Money value, or an empty string."""
    if money is None:
        return ""
    return str(getattr(money, "currency", "") or "")


class ItemBookingHistorySerializer(serializers.ModelSerializer):
    """Read-only booking record shown in an item's booking history.

    Exposes only booking information (status, duration, prices) — never any
    conversation/message data. The booker's name is included only for
    authenticated viewers; anonymous viewers see the booking without a name.
    """

    status_display = serializers.CharField(source="get_status_display", read_only=True)
    booker = serializers.SerializerMethodField()
    official_price = serializers.SerializerMethodField()
    official_price_currency = serializers.SerializerMethodField()
    amount_paid = serializers.SerializerMethodField()
    amount_paid_currency = serializers.SerializerMethodField()
    rental_price = serializers.SerializerMethodField()
    offer = serializers.SerializerMethodField()
    counter_offer = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            "id",
            "status",
            "status_display",
            "time_from",
            "time_to",
            "official_price",
            "official_price_currency",
            "amount_paid",
            "amount_paid_currency",
            "offer",
            "counter_offer",
            "rental_price",
            "booker",
            "created_at",
        ]

    def _viewer_is_authenticated(self) -> bool:
        request = self.context.get("request")
        user = getattr(request, "user", None)
        return bool(user and user.is_authenticated)

    def get_booker(self, obj) -> str | None:
        """Booker display name — only for authenticated viewers."""
        if not self._viewer_is_authenticated():
            return None
        if obj.user_id:
            return obj.user.name or obj.user.username
        actor = obj.remote_booker_actor
        if actor is not None:
            return actor.display_name or actor.username
        return None

    def _paid_money(self, obj):
        """The amount that applied to this booking.

        Prefers an agreed counter-offer, then the booker's offer, then the
        computed rental total, falling back to the item's listed price.
        """
        if obj.counter_offer is not None:
            return obj.counter_offer
        if obj.offer is not None:
            return obj.offer
        rental = obj.rental_price
        if rental is not None:
            return rental
        return obj.item.price

    def get_official_price(self, obj) -> str | None:
        return _money_amount(obj.item.price)

    def get_official_price_currency(self, obj) -> str:
        return _money_currency(obj.item.price)

    def get_amount_paid(self, obj) -> str | None:
        return _money_amount(self._paid_money(obj))

    def get_amount_paid_currency(self, obj) -> str:
        return _money_currency(self._paid_money(obj))

    def get_rental_price(self, obj) -> str | None:
        return _money_amount(obj.rental_price)

    def get_offer(self, obj) -> str | None:
        return _money_amount(obj.offer)

    def get_counter_offer(self, obj) -> str | None:
        return _money_amount(obj.counter_offer)


class QuickRentSerializer(serializers.Serializer):
    """Outcome of scanning an item's quick-rent QR code.

    ``renter_name`` is the person holding the item: the scanning user for
    ``rented``/``returned``, someone else for ``unavailable``.
    """

    result = serializers.ChoiceField(choices=QuickRentResult.choices)
    booking_id = serializers.UUIDField(source="booking.id")
    item_id = serializers.UUIDField(source="booking.item_id")
    item_name = serializers.CharField(source="booking.item.name")
    renter_id = serializers.UUIDField(source="booking.user_id", allow_null=True)
    renter_name = serializers.SerializerMethodField()
    time_from = serializers.DateTimeField(source="booking.time_from", allow_null=True)
    time_to = serializers.DateTimeField(source="booking.time_to", allow_null=True)
    next_booking_at = serializers.DateTimeField(allow_null=True)

    def get_renter_name(self, obj) -> str | None:
        booking = obj.booking
        if booking.user_id:
            return booking.user.name or booking.user.username
        actor = booking.remote_booker_actor
        if actor is not None:
            return actor.display_name or actor.username
        return None


class BookingQuotaSerializer(serializers.Serializer):
    """The item's booking rules and how much of its limit the user has used.

    ``limit_hours`` is null when the item has no booking limit; the usage
    fields are then null too. Usage is reported for the period that contains
    the requested moment (``at``, default now).
    """

    item = serializers.UUIDField()
    min_booking_hours = serializers.IntegerField(allow_null=True)
    limit_hours = serializers.IntegerField(allow_null=True)
    period = serializers.ChoiceField(
        choices=BookingQuotaPeriod.choices, allow_null=True
    )
    period_start = serializers.DateTimeField(allow_null=True)
    period_end = serializers.DateTimeField(allow_null=True)
    used_hours = serializers.FloatField(allow_null=True)
    remaining_hours = serializers.FloatField(allow_null=True)
    short_notice_hours = serializers.IntegerField(allow_null=True)
    counts_toward_quota = serializers.BooleanField(
        help_text=(
            "Whether a booking starting at the requested moment, made now, "
            "would count toward the limit (false when it is short-notice)."
        )
    )
