from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend
from djmoney.money import Money
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import filters, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import (
    DjangoModelPermissions,
    IsAuthenticated,
    IsAuthenticatedOrReadOnly,
)
from rest_framework.response import Response

from bubble.bookings.api.filters import BookingFilter, MessageFilter
from bubble.bookings.api.serializers import (
    BookingListSerializer,
    BookingQuotaSerializer,
    BookingSerializer,
    MessageSerializer,
)
from bubble.bookings.limits import (
    has_quota,
    is_short_notice,
    quota_status,
    rules_apply,
    split_offer,
)
from bubble.bookings.models import Booking, BookingStatus, Message
from bubble.bookings.quick_rent import end_booking_now, is_open_ended_running
from bubble.core.api.pagination import SelectablePageSizePagination
from bubble.items.models import Item, ItemStatus, SalesType


def _overlapping_booking_error(exc: IntegrityError) -> ValidationError | None:
    """Build a friendly error when the overlap exclusion constraint fires.

    Returns None when the IntegrityError is unrelated to overlapping bookings so
    callers can re-raise the original exception.
    """
    # Prefer the structured constraint name from the underlying driver error;
    # fall back to the message text when diagnostics are unavailable.
    diag = getattr(exc.__cause__, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) if diag else None
    if constraint_name is not None:
        is_overlap = constraint_name.startswith(
            "exclude_overlapping_confirmed_bookings"
        )
    else:
        is_overlap = "exclude_overlapping_confirmed_bookings" in str(exc)
    if not is_overlap:
        return None
    return ValidationError(
        {
            "non_field_errors": [
                _(
                    "This item is already rented out or has an open"
                    " rental for the requested period."
                    " Please choose a different time."
                )
            ]
        }
    )


class PublicBookingViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Public read-only ViewSet for confirmed bookings.

    This viewset only returns bookings with CONFIRMED status and is read-only.
    Supports filtering via BookingFilter.
    """

    lookup_field = "id"
    serializer_class = BookingSerializer
    pagination_class = SelectablePageSizePagination
    filter_backends = [
        DjangoFilterBackend,
        filters.OrderingFilter,
        filters.SearchFilter,
    ]
    filterset_class = BookingFilter
    search_fields = ["item__name", "user__username"]
    ordering_fields = ["created_at", "updated_at", "time_from", "time_to"]
    ordering = ["-created_at"]
    permission_classes = [IsAuthenticatedOrReadOnly]

    def get_serializer_class(self):
        if self.action in ("list",):
            return BookingListSerializer
        return BookingSerializer

    def get_queryset(self):
        """Return only confirmed bookings."""
        # ``item_details`` serializes ``first_image``; prefetching the images
        # avoids one query per booking (N+1).
        return (
            Booking.objects.filter(status=BookingStatus.CONFIRMED)
            .select_related("item", "user", "accepted_by")
            .prefetch_related("item__images")
        )


class BookingViewSet(viewsets.ModelViewSet, PublicBookingViewSet):
    """ViewSet for bookings with filtering and permissions."""

    permission_classes = [DjangoModelPermissions]
    # latest_message_at is only annotated on this viewset's queryset (not the
    # public one), so it's added to ordering_fields here rather than on the
    # shared base class.
    ordering_fields = [*PublicBookingViewSet.ordering_fields, "latest_message_at"]
    ordering = ["-latest_message_at"]

    def get_queryset(self):
        return (
            Booking.objects.get_for_user(self.request.user)
            .select_related("item", "user", "accepted_by")
            .prefetch_related("item__images")
            .annotate(
                unread_messages_count=Count(
                    "messages",
                    filter=Q(messages__is_read=False)
                    & ~Q(messages__sender=self.request.user),
                ),
                # Bookings without any messages yet have no latest_message_at;
                # fall back to created_at so they still sort by recency
                # instead of all landing at the top/bottom via NULL ordering.
                latest_message_at=Coalesce(Max("messages__created_at"), "created_at"),
            )
        )

    def perform_create(self, serializer):
        """
        Create a booking and auto-confirm if the item has rental_self_service enabled.

        Auto-confirmation happens when a rental price can be calculated and the
        offered amount is at least that price (larger offers are accepted too), or
        when no rental price can be calculated — e.g. open-ended rentals, borrows
        or sales — regardless of whether an offer was given. Offers below the
        calculated rental price stay PENDING so the owner can review the custom
        offer, even on self-service items.

        A booking that crosses into a new booking-limit period is split into
        one booking per period (see ``bubble.bookings.limits``). The parts
        share the offer in proportion to their length and are confirmed or
        left pending together.

        A booking beyond the booker's booking limit is never auto-confirmed,
        not even for owners: it waits for an owner or co-owner to approve it.
        """
        item = serializer.validated_data.get("item")
        offer = serializer.validated_data.get("offer")
        plan = getattr(serializer, "booking_plan", None)
        pieces = plan.pieces if plan is not None else []

        # Owner/co-owner bookings are always auto-confirmed regardless of offer.
        is_owner = item and self.request.user.has_perm("change_item", item)

        offers = split_offer(offer, pieces) if pieces else [offer]
        serializer.save(user=self.request.user, offer=offers[0])
        booking = serializer.instance

        bookings = [booking]
        for (piece_from, piece_to), piece_offer in zip(
            pieces[1:], offers[1:], strict=True
        ):
            bookings.append(
                Booking.objects.create(
                    item=booking.item,
                    user=booking.user,
                    status=booking.status,
                    time_from=piece_from,
                    time_to=piece_to,
                    offer=piece_offer,
                    booked_for=booking.booked_for,
                    counts_toward_quota=booking.counts_toward_quota,
                    exceeds_quota=booking.exceeds_quota,
                    split_from=booking,
                )
            )

        # Judge the offer against the price of the whole stay.
        rental_price = Booking(
            item=booking.item,
            time_from=booking.time_from,
            time_to=bookings[-1].time_to,
        ).rental_price
        self_service_auto_confirm = (
            item
            and item.rental_self_service
            and (rental_price is None or (offer is not None and offer >= rental_price))
        )

        if (is_owner or self_service_auto_confirm) and not booking.exceeds_quota:
            for part in bookings:
                part.status = BookingStatus.CONFIRMED
                try:
                    part.save(update_fields=["status"])
                except IntegrityError as exc:
                    error = _overlapping_booking_error(exc)
                    if error is not None:
                        raise error from exc
                    raise

        for index, part in enumerate(bookings):
            # Without an offer, show a zero amount ("0,00 €") rather than "None".
            offer_display = (
                part.offer
                if part.offer is not None
                else Money(0, settings.DEFAULT_CURRENCY)
            )
            message = _("Booking request created for {offer}").format(
                offer=offer_display
            )
            if len(bookings) > 1:
                message += " " + _(
                    "(part {index} of {count}: the booking crosses into a new "
                    "booking-limit period and was split)"
                ).format(index=index + 1, count=len(bookings))
            Message.objects.create(
                booking=part, sender=self.request.user, message=message
            )
            if plan is not None and plan.exceeds_quota:
                Message.objects.create(
                    booking=part, sender=self.request.user, message=plan.quota_note
                )

    def perform_update(self, serializer):
        previous_status = serializer.instance.status
        try:
            super().perform_update(serializer)
        except IntegrityError as exc:
            error = _overlapping_booking_error(exc)
            if error is not None:
                raise error from exc
            raise

        booking = serializer.instance

        if "status" in serializer.validated_data:
            message = _("Booking status updated to {status}").format(
                status=booking.get_status_display()
            )
        else:
            message = _("Booking updated: {fields_updated}").format(
                fields_updated=", ".join(
                    [
                        f"{booking._meta.get_field(field).verbose_name}: {value}"  # noqa: SLF001
                        for field, value in serializer.validated_data.items()
                    ]
                )
            )
        Message.objects.create(
            booking=booking, sender=self.request.user, message=message
        )
        plan = getattr(serializer, "booking_plan", None)
        if plan is not None and plan.exceeds_quota:
            Message.objects.create(
                booking=booking, sender=self.request.user, message=plan.quota_note
            )

        if booking.status != previous_status:
            self._propagate_status_to_split_parts(booking, previous_status)

    @extend_schema(
        parameters=[
            OpenApiParameter("item", OpenApiTypes.UUID, required=True),
            OpenApiParameter(
                "at",
                OpenApiTypes.DATETIME,
                required=False,
                description="Report usage for the period containing this moment "
                "(default: now), e.g. the start of the booking being planned.",
            ),
        ],
        responses=BookingQuotaSerializer,
    )
    @action(detail=False, methods=["get"])
    def quota(self, request):
        """The item's booking rules and the user's usage of its booking limit."""
        try:
            item = Item.objects.visible_to(request.user).get(
                pk=request.query_params.get("item")
            )
        except (Item.DoesNotExist, ValueError, ValidationError, DjangoValidationError):
            raise ValidationError({"item": [_("Unknown item.")]}) from None

        at = timezone.now()
        raw_at = request.query_params.get("at")
        if raw_at:
            parsed = parse_datetime(raw_at)
            if parsed is None:
                raise ValidationError({"at": [_("Invalid date/time.")]})
            at = parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed)

        quota = quota_status(item, user=request.user, at=at)
        data = {
            "item": item.pk,
            "min_booking_hours": item.min_booking_hours if rules_apply(item) else None,
            "limit_hours": item.booking_quota_hours if has_quota(item) else None,
            "period": quota.period if quota else None,
            "period_start": quota.period_start if quota else None,
            "period_end": quota.period_end if quota else None,
            "used_hours": quota.used.total_seconds() / 3600 if quota else None,
            "remaining_hours": quota.remaining.total_seconds() / 3600
            if quota
            else None,
            "short_notice_hours": item.booking_quota_short_notice_hours
            if quota
            else None,
            "counts_toward_quota": bool(quota)
            and not is_short_notice(item, at, timezone.now()),
        }
        return Response(BookingQuotaSerializer(data).data)

    # Status changes that carry over to the other parts of a split booking.
    SPLIT_PROPAGATED_STATUSES = (
        BookingStatus.CONFIRMED,
        BookingStatus.REJECTED,
        BookingStatus.CANCELLED,
    )

    def _propagate_status_to_split_parts(self, booking, previous_status):
        """Apply a confirm / reject / cancel to the booking's other parts.

        A booking split at a period boundary is still one stay for the people
        involved: confirming, rejecting or cancelling one part does the same to
        the parts that were in the same state. Parts that have already ended
        are not cancelled after the fact.
        """
        if booking.status not in self.SPLIT_PROPAGATED_STATUSES:
            return
        root_id = booking.split_from_id or booking.pk
        siblings = (
            Booking.objects.filter(Q(pk=root_id) | Q(split_from_id=root_id))
            .exclude(pk=booking.pk)
            .filter(status=previous_status)
        )
        if booking.status == BookingStatus.CANCELLED:
            siblings = siblings.filter(
                Q(status=BookingStatus.PENDING)
                | Q(time_to__isnull=True)
                | Q(time_to__gt=timezone.now())
            )
        for part in siblings:
            part.status = booking.status
            if booking.status == BookingStatus.CONFIRMED:
                part.accepted_by = booking.accepted_by
            try:
                with transaction.atomic():
                    part.save(update_fields=["status", "accepted_by", "updated_at"])
            except IntegrityError as exc:
                error = _overlapping_booking_error(exc)
                if error is not None:
                    raise error from exc
                raise
            Message.objects.create(
                booking=part,
                sender=self.request.user,
                message=_("Booking status updated to {status}").format(
                    status=part.get_status_display()
                ),
            )

    # --- Fulfillment: confirm the physical exchange of the item ---------------

    SALE_TYPES = (SalesType.SELL, SalesType.DONATE)
    RENTAL_TYPES = (SalesType.RENT, SalesType.BORROW)

    # These actions act on the booking identified by the URL alone; declaring
    # request=None keeps the generated client from demanding a request body.
    @extend_schema(request=None, responses=BookingSerializer)
    @action(detail=True, methods=["post"])
    def confirm_received(self, request, id=None):  # noqa: A002
        """Booker confirms they received the item.

        For a sale this transfers ownership of the item to the booker and
        completes the booking. For a rental it starts the rental: the item
        becomes RENTED and the booking moves to IN_PROGRESS.
        """
        booking = self.get_object()

        if request.user != booking.user:
            raise PermissionDenied(
                _("Only the booker can confirm they received the item.")
            )
        if booking.status != BookingStatus.CONFIRMED:
            raise ValidationError(
                _("The item can only be confirmed as received for a confirmed booking.")
            )

        item = booking.item
        sales_type = item.sales_type

        with transaction.atomic():
            if sales_type in self.SALE_TYPES:
                item.transfer_ownership(booking.user)
                booking.status = BookingStatus.COMPLETED
            elif sales_type in self.RENTAL_TYPES:
                item.status = ItemStatus.RENTED
                item.save(update_fields=["status"])
                booking.status = BookingStatus.IN_PROGRESS
            else:
                raise ValidationError(
                    _("Fulfillment is not supported for this listing type.")
                )

            booking.save(update_fields=["status"])

        # The hand-over is recorded as a booking message: its sender and
        # created_at capture who confirmed and when.
        Message.objects.create(
            booking=booking,
            sender=request.user,
            message=_("Item confirmed as received."),
        )
        serializer = self.get_serializer(booking)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=None, responses=BookingSerializer)
    @action(detail=True, methods=["post"])
    def confirm_returned(self, request, id=None):  # noqa: A002
        """Owner confirms a rented item was returned, completing the rental.

        Any user with ``change_item`` permission (owner or co-owner) may confirm.
        The item becomes AVAILABLE again and the booking is COMPLETED.
        """
        booking = self.get_object()

        if not request.user.has_perm("change_item", booking.item):
            raise PermissionDenied(
                _("Only the item owner can confirm the item was returned.")
            )
        if booking.status != BookingStatus.IN_PROGRESS:
            raise ValidationError(
                _("Only an in-progress rental can be confirmed as returned.")
            )

        item = booking.item
        with transaction.atomic():
            item.status = ItemStatus.AVAILABLE
            item.save(update_fields=["status"])
            booking.status = BookingStatus.COMPLETED
            booking.save(update_fields=["status"])

        # The return is recorded as a booking message: its sender and created_at
        # capture who confirmed and when.
        Message.objects.create(
            booking=booking,
            sender=request.user,
            message=_("Item confirmed as returned."),
        )
        serializer = self.get_serializer(booking)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=None, responses=BookingSerializer)
    @action(detail=True, methods=["post"], url_path="return")
    def return_item(self, request, id=None):  # noqa: A002
        """Return the item of a running open-ended rental, ending it now.

        Open-ended rentals (e.g. started by scanning an item's QR code) have no
        end date, so instead of being cancelled they are ended here. The booker
        and the item's owners/co-owners may return the item; the booking is
        COMPLETED with ``time_to`` set to now and the item becomes available.
        """
        booking = self.get_object()

        if request.user != booking.user and not request.user.has_perm(
            "change_item", booking.item
        ):
            raise PermissionDenied(
                _("Only the booker or the item owner can return the item.")
            )
        if not is_open_ended_running(booking):
            raise ValidationError(
                _("Only a running rental without an end date can be returned.")
            )

        end_booking_now(booking, request.user, _("Item returned."))
        serializer = self.get_serializer(booking)
        return Response(serializer.data, status=status.HTTP_200_OK)


class MessageViewSet(viewsets.ModelViewSet):
    """ViewSet for messages related to bookings.

    List requires either `booking` (booking-uuid) or `user` (user id) query param
    to be provided to avoid returning global message lists.
    """

    lookup_field = "id"
    queryset = Message.objects.select_related("booking", "sender").all()
    serializer_class = MessageSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_class = MessageFilter
    ordering_fields = ["created_at", "sender"]
    ordering = ["-created_at"]
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        bookings_for_user = Booking.objects.get_for_user(self.request.user)
        return self.queryset.filter(booking__in=bookings_for_user)

    def perform_create(self, serializer):
        serializer.save(sender=self.request.user)

    def perform_update(self, serializer):
        if serializer.validated_data.get("is_read"):
            # Only allow marking as read, not un-reading
            if serializer.instance.is_read:
                return
            serializer.save(is_read=True)
        else:
            msg = _("Only 'is_read' field can be updated.")
            raise ValidationError(msg)
