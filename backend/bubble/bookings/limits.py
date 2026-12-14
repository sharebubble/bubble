"""Per-item booking rules: a minimum duration and a booking limit (quota).

An item owner can configure, for rent / borrow items:

- ``min_booking_hours``: the shortest booking allowed (e.g. 24 h for a guest
  room). A tolerance of one minute lets "until 23:59" count as a full day.
- ``booking_quota_hours`` per ``booking_quota_period`` (calendar year or
  month): how many hours one booker may book the item in that period. The
  rule applies to everyone, owners and co-owners included.
- ``booking_quota_short_notice_hours``: bookings made at most this long before
  they start are *short-notice* and do not count toward the limit, so an item
  that would otherwise stay unused can still be booked.

A booking beyond the limit is not refused: it is flagged ``exceeds_quota``,
never auto-confirmed, and waits for an owner or co-owner to approve it. Once
approved it counts like any other booking, so the booker's remaining balance
goes negative (e.g. "-2 days").

The quota is not stored anywhere: it is computed from the booker's bookings,
so cancelling, rejecting or editing a booking frees or uses up the limit with
no bookkeeping. Whether a booking counts is decided when it is made (or
rescheduled) and stored in ``Booking.counts_toward_quota``, because
"short-notice" depends on when the booking was made.

A counted booking that crosses into a new period (e.g. 30 Dec - 2 Jan) is
split into one booking per period by the REST API, so that each part is
charged to its own period. Channels that map one booking to one external
object (CalDAV, federation) refuse such bookings instead.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from django.db.models import Q
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from bubble.items.models import BookingQuotaPeriod, Item, SalesType

if TYPE_CHECKING:
    from bubble.bookings.models import Booking

TOLERANCE = timedelta(minutes=1)
RULE_SALES_TYPES = (SalesType.RENT, SalesType.BORROW)


def _counted_statuses():
    from bubble.bookings.models import BookingStatus  # noqa: PLC0415

    return (
        BookingStatus.PENDING,
        BookingStatus.CONFIRMED,
        BookingStatus.IN_PROGRESS,
        BookingStatus.COMPLETED,
    )


class BookingRuleError(Exception):
    """A booking breaks one of the item's booking rules."""

    def __init__(self, message: str, *, code: str, field: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.field = field

    def as_dict(self) -> dict:
        return {self.field or "non_field_errors": [self.message]}


@dataclass
class BookingPlan:
    """The outcome of checking a booking against the item's rules."""

    counts_toward_quota: bool
    # True when the booking goes beyond the booker's limit: it is still
    # allowed, but needs the owner's approval.
    exceeds_quota: bool = False
    # Explanation of the overrun, for the booking's message thread.
    quota_note: str = ""
    # One (time_from, time_to) range per booking to create. More than one
    # when a counted booking crosses into a new quota period.
    pieces: list[tuple[datetime, datetime | None]] = field(default_factory=list)

    @property
    def is_split(self) -> bool:
        return len(self.pieces) > 1


@dataclass
class QuotaStatus:
    limit: timedelta
    used: timedelta
    period: str
    period_start: datetime
    period_end: datetime
    short_notice: timedelta | None

    @property
    def remaining(self) -> timedelta:
        """Time left in the period; negative once the owner approved more."""
        return self.limit - self.used


# --- configuration helpers ---------------------------------------------------


def rules_apply(item: Item) -> bool:
    return item.sales_type in RULE_SALES_TYPES


def has_quota(item: Item) -> bool:
    return rules_apply(item) and bool(item.booking_quota_hours)


def quota_limit(item: Item) -> timedelta:
    return timedelta(hours=item.booking_quota_hours or 0)


def short_notice_window(item: Item) -> timedelta | None:
    if item.booking_quota_short_notice_hours is None:
        return None
    return timedelta(hours=item.booking_quota_short_notice_hours)


def period_bounds(item: Item, moment: datetime) -> tuple[datetime, datetime]:
    """The quota period containing ``moment``, in the instance's time zone."""
    tz = timezone.get_default_timezone()
    local = timezone.localtime(moment, tz)
    if item.booking_quota_period == BookingQuotaPeriod.MONTH:
        start = datetime(local.year, local.month, 1, tzinfo=tz)
        if local.month == 12:  # noqa: PLR2004
            end = datetime(local.year + 1, 1, 1, tzinfo=tz)
        else:
            end = datetime(local.year, local.month + 1, 1, tzinfo=tz)
    else:
        start = datetime(local.year, 1, 1, tzinfo=tz)
        end = datetime(local.year + 1, 1, 1, tzinfo=tz)
    return start, end


def period_label(item: Item, start: datetime) -> str:
    local = timezone.localtime(start)
    if item.booking_quota_period == BookingQuotaPeriod.MONTH:
        return date_format(local, "F Y")
    return str(local.year)


def per_period(item: Item) -> str:
    """Return "per year" or "per month", for messages about the limit."""
    if item.booking_quota_period == BookingQuotaPeriod.MONTH:
        return _("per month")
    return _("per year")


def is_short_notice(item: Item, time_from: datetime, now: datetime) -> bool:
    window = short_notice_window(item)
    return window is not None and time_from - now <= window


def charged(time_from: datetime, time_to: datetime) -> timedelta:
    """Time a booking uses up of the quota (one minute of tolerance)."""
    return max(time_to - time_from - TOLERANCE, timedelta(0))


def format_duration(value: timedelta) -> str:
    """Human-readable duration in whole days and hours, e.g. "1 day 12 hours".

    Negative durations (an approved overrun of the limit) get a leading minus,
    e.g. "-2 days".
    """
    seconds = value.total_seconds()
    if seconds < 0:
        # An overrun is rounded up, so the one-minute tolerance doesn't turn
        # "-1 day" into "-23 hours".
        overrun = timedelta(hours=math.ceil(-seconds / 3600))
        return "-" + format_duration(overrun)
    total_hours = math.floor(seconds / 3600)
    days, hours = divmod(total_hours, 24)
    parts = []
    if days:
        parts.append(ngettext("%(n)d day", "%(n)d days", days) % {"n": days})
    if hours or not parts:
        parts.append(ngettext("%(n)d hour", "%(n)d hours", hours) % {"n": hours})
    return " ".join(parts)


def split_at_period_boundaries(
    item: Item, time_from: datetime, time_to: datetime
) -> list[tuple[datetime, datetime]]:
    """Split ``[time_from, time_to)`` into one range per quota period.

    Slivers of at most :data:`TOLERANCE` (e.g. a booking ending at 00:00:30 on
    New Year's Day) are merged into the neighbouring part rather than becoming
    a booking of their own.
    """
    pieces = []
    start = time_from
    while True:
        _period_start, period_end = period_bounds(item, start)
        if time_to <= period_end:
            pieces.append((start, time_to))
            break
        pieces.append((start, period_end))
        start = period_end

    if len(pieces) > 1 and pieces[-1][1] - pieces[-1][0] <= TOLERANCE:
        last = pieces.pop()
        pieces[-1] = (pieces[-1][0], last[1])
    if len(pieces) > 1 and pieces[0][1] - pieces[0][0] <= TOLERANCE:
        first = pieces.pop(0)
        pieces[0] = (first[0], pieces[0][1])
    return pieces


# --- quota accounting --------------------------------------------------------


def _booker_q(user=None, remote_actor=None) -> Q:
    if user is not None:
        return Q(user=user)
    return Q(remote_booker_actor=remote_actor)


def quota_used(  # noqa: PLR0913
    item: Item,
    *,
    user=None,
    remote_actor=None,
    period_start: datetime,
    period_end: datetime,
    exclude_pks=(),
) -> timedelta:
    from bubble.bookings.models import Booking  # noqa: PLC0415

    bookings = (
        Booking.objects.filter(
            _booker_q(user, remote_actor),
            item=item,
            counts_toward_quota=True,
            status__in=_counted_statuses(),
            time_from__gte=period_start,
            time_from__lt=period_end,
            time_to__isnull=False,
        )
        .exclude(pk__in=list(exclude_pks))
        .values_list("time_from", "time_to")
    )
    return sum((charged(f, t) for f, t in bookings), timedelta(0))


def quota_status(
    item: Item, *, user=None, remote_actor=None, at: datetime | None = None
) -> QuotaStatus | None:
    """Usage of the item's quota by one booker in the period containing ``at``."""
    if not has_quota(item):
        return None
    start, end = period_bounds(item, at or timezone.now())
    used = quota_used(
        item,
        user=user,
        remote_actor=remote_actor,
        period_start=start,
        period_end=end,
    )
    return QuotaStatus(
        limit=quota_limit(item),
        used=used,
        period=item.booking_quota_period,
        period_start=start,
        period_end=end,
        short_notice=short_notice_window(item),
    )


# --- the check ---------------------------------------------------------------


def _check_min_duration(item, time_from, time_to):
    if not item.min_booking_hours or time_to is None:
        return
    minimum = timedelta(hours=item.min_booking_hours)
    if time_to - time_from < minimum - TOLERANCE:
        raise BookingRuleError(
            _("Bookings for this item must last at least %(duration)s.")
            % {"duration": format_duration(minimum)},
            code="min_duration",
            field="time_to",
        )


def plan_booking(  # noqa: PLR0913
    item: Item,
    time_from: datetime,
    time_to: datetime | None,
    *,
    user=None,
    remote_actor=None,
    instance: Booking | None = None,
    now: datetime | None = None,
    allow_split: bool = True,
) -> BookingPlan:
    """Check a new or rescheduled booking against the item's rules.

    Raises :class:`BookingRuleError` when a rule is broken. Otherwise returns
    whether the booking counts toward the quota, whether it goes beyond the
    booker's limit (allowed, but only with the owner's approval) and the
    ranges of the booking(s) to create.

    Locks the item row while counting, so two requests by the same booker
    can't both pass; call it inside a transaction.
    """
    now = now or timezone.now()
    if not rules_apply(item):
        return BookingPlan(counts_toward_quota=True, pieces=[(time_from, time_to)])

    _check_min_duration(item, time_from, time_to)

    if not has_quota(item):
        return BookingPlan(counts_toward_quota=True, pieces=[(time_from, time_to)])

    if time_to is None:
        raise BookingRuleError(
            _("This item has a booking limit, so every booking needs an end time."),
            code="quota_open_end",
            field="time_to",
        )

    counts = not is_short_notice(item, time_from, now)
    if not counts:
        return BookingPlan(counts_toward_quota=False, pieces=[(time_from, time_to)])

    pieces = split_at_period_boundaries(item, time_from, time_to)
    if len(pieces) > 1 and not allow_split:
        raise BookingRuleError(
            _(
                "This booking crosses into a new booking-limit period. "
                "Please make a separate booking for each period."
            ),
            code="quota_period_span",
            field="time_to",
        )

    # Serialise concurrent quota checks for this item.
    Item.objects.select_for_update().filter(pk=item.pk).first()

    limit = quota_limit(item)
    exclude = [instance.pk] if instance is not None and instance.pk else []
    notes = []
    for piece_from, piece_to in pieces:
        start, end = period_bounds(item, piece_from)
        used = quota_used(
            item,
            user=user,
            remote_actor=remote_actor,
            period_start=start,
            period_end=end,
            exclude_pks=exclude,
        )
        if used + charged(piece_from, piece_to) > limit:
            notes.append(
                _(
                    "This request goes beyond the booking limit of %(limit)s "
                    "%(per)s (%(remaining)s left in %(period)s) and needs the "
                    "owner's approval. If approved, the booker's balance for "
                    "%(period)s becomes %(after)s."
                )
                % {
                    "limit": format_duration(limit),
                    "per": per_period(item),
                    "remaining": format_duration(limit - used),
                    "period": period_label(item, start),
                    "after": format_duration(
                        limit - used - charged(piece_from, piece_to)
                    ),
                }
            )

    return BookingPlan(
        counts_toward_quota=True,
        exceeds_quota=bool(notes),
        quota_note=" ".join(notes),
        pieces=pieces,
    )


def split_offer(offer, pieces):
    """Share ``offer`` among the parts of a split booking by their length.

    Amounts are rounded to cents; the last part takes the rounding remainder so
    the parts add up to the original offer.
    """
    if offer is None:
        return [None] * max(len(pieces), 1)
    if len(pieces) <= 1:
        return [offer]
    total = sum((t - f).total_seconds() for f, t in pieces)
    if total <= 0:
        return [offer] + [offer * 0] * (len(pieces) - 1)
    cent = Decimal("0.01")
    amounts = [
        (offer.amount * Decimal(str((t - f).total_seconds() / total))).quantize(cent)
        for f, t in pieces[:-1]
    ]
    amounts.append(offer.amount - sum(amounts, Decimal(0)))
    return [type(offer)(amount, offer.currency) for amount in amounts]
