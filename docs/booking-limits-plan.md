# Booking limits: yearly quota per user and minimum duration

Status: **proposal**, nothing implemented yet.

## 1. Requirements

1. An item owner can cap how much **one booker** may book an item **per year**,
   e.g. "at most 4 days per user per year" for a guest room.
2. The cap applies only to bookings **made in advance**. **Short-notice**
   bookings (e.g. made 2 days or less before the start) do not count, so an
   item that would otherwise sit empty can still be used.
3. A user who has used up their quota can ask another user to book for them.
   That booking counts against the other user's quota.
4. An owner can set a **minimum booking duration**, e.g. 24 h for a guest room.
   Picking 23:59 as the end time must still count as a full day.

## 2. Recommendation: a computed quota, not a credit ledger

Two approaches came up:

| | **A. Computed quota** (recommended) | **B. Credit ledger** |
| --- | --- | --- |
| Idea | Count the user's bookings for this item in the period and compare the total with the item's limit | Each user gets N credits per item and year in a ledger table. A booking debits credits and a cancellation refunds them |
| New tables | none (only new fields on `Item` and `Booking`) | `CreditAccount`, `CreditTransaction`, yearly grant job |
| Source of truth | the bookings themselves | a second copy of the same facts |
| Cancel, reject or edit | nothing to do: the next count simply leaves the booking out | must refund or re-debit, with drift and reconciliation bugs |
| Changing the limit mid-year | applies at once | needs a migration or re-grant of every account |
| "Ask a friend to book for me" | works naturally: the friend's booking counts against the friend | needs a transfer feature, or works the same way as A |
| Cross-item pools, transferable credits | possible later (see §8) | built in |

The requirements describe a **limit**, not a currency. Nobody earns, buys or
trades credits. A computed quota follows the bookings by construction, keeps
cancellations and edits correct for free, and needs no background job. All
logic sits behind one small module (`bubble/bookings/limits.py`), so a ledger
can still replace it later if real credits (earning, transferring, pooling)
are ever needed.

## 3. Data model

### 3.1 `Item` (new fields, tracked by `simple-history` automatically)

| Field | Type | Meaning |
| --- | --- | --- |
| `booking_quota` | `PositiveSmallIntegerField(null=True, blank=True)` | Max. units per booker and period. Null means no limit. The unit is the item's `rental_period` (hour, day or week), so for a daily guest room `4` means 4 days |
| `booking_quota_period` | `CharField(choices=QuotaPeriod, default=YEAR)` | `year` (calendar year, the default) or `month`. Kept as a choice so more periods can be added without a schema change |
| `booking_quota_short_notice` | `DurationField(null=True, blank=True)` | Bookings that start within this time after they are made are **exempt** from the quota, e.g. `2 days`. Null means every booking counts |
| `min_booking_duration` | `DurationField(null=True, blank=True)` | Shortest allowed booking, e.g. `24h`. Null means no minimum |

(Optional, cheap to add at the same time: `max_booking_duration`, the
mirror image of the minimum.)

A model `clean()` and a DB check constraint make sure that
`booking_quota_short_notice` and `booking_quota_period` are only meaningful
when `booking_quota` is set. All help texts use `gettext_lazy`.

### 3.2 `Booking` (new field)

| Field | Type | Meaning |
| --- | --- | --- |
| `counts_toward_quota` | `BooleanField(default=True)` | Set when the booking is created, and again whenever `time_from` or `time_to` changes: `False` if the booking was short-notice at that moment, or was made by an owner or co-owner |

**Why store it?** "Short-notice" depends on *when the booking was made*. If it
were derived on the fly from `created_at`, edits would be ambiguous. Storing
it also keeps the quota query a single indexed `SUM`.

Index: `(item, user, counts_toward_quota, time_from)` (and the same with
`remote_booker_actor` for federated bookers).

## 4. Rules (exact semantics)

Let `now` be the moment the booking is created or its time range is changed.

1. **Exempt bookers:** owners and co-owners (`has_perm("change_item")`) are
   never limited.
2. **Short-notice:** `time_from - now <= booking_quota_short_notice` means the
   booking is exempt (`counts_toward_quota = False`). Quick-rent bookings
   (`quick_rent.py`, they start "now") are therefore always exempt.
3. **Charged units per booking:**
   `ceil((time_to - time_from - TOLERANCE) / unit)`, where `unit` comes from
   `rental_period` and `TOLERANCE = 1 minute`. So 23:59 h on a daily item is
   1 day, 24 h is 1 day, and 25 h is 2 days. Charging whole units matches how
   people think about a guest room ("nights"). Hourly items are charged by the
   hour.
4. **Which bookings count:** status in `PENDING, CONFIRMED, IN_PROGRESS,
   COMPLETED` and `counts_toward_quota = True`. Cancelled and rejected
   bookings free their units again. Pending ones are counted so a user cannot
   flood an owner with requests beyond the quota. Only one pending request
   per item and user is allowed today anyway.
5. **Period attribution:** a booking belongs to the period that contains its
   `time_from`, in the instance's `TIME_ZONE`. A booking from 30 Dec to 2 Jan
   is charged fully to the old year. This is predictable and easy to show in
   the UI. Splitting across years is not worth the complexity.
6. **Check:** `used(period of new time_from) + units(new booking) <= booking_quota`.
   On an edit, the booking being edited is excluded from `used`.
7. **Open-ended bookings** (`time_to = NULL`) cannot be measured in advance.
   On items with a quota, an open-ended booking is allowed only when it is
   short-notice (this covers quick-rent). Otherwise `time_to` is required.
8. **Minimum duration:** `time_to - time_from >= min_booking_duration - TOLERANCE`.
   It applies to everyone except owners and co-owners, and also to
   short-notice bookings. It does not apply to open-ended bookings, which are
   checked when the item is returned. The return action must not be refused,
   so a too-short return is allowed and recorded in the booking messages.
9. **Federated bookers:** count per `remote_booker_actor` instead of per
   `user`. The same query works because the two fields are mutually
   exclusive.

## 5. "Ask another user to book for me"

With the computed quota this needs **no extra mechanism**. The other user makes
the booking with their own account, so it counts against **their** quota. The
owner sees who booked and can talk to them in the booking conversation as
usual.

Optional, small and worth it for guest rooms: a free-text field
`Booking.guest_note` (or `booked_for`), e.g. "for my sister Anna". The owner
then knows who will actually come. It has no effect on the quota. If owners
want to forbid booking on someone else's behalf, that is a house rule for the
item description, not something the system can enforce.

## 6. Backend implementation

### 6.1 `bubble/bookings/limits.py` (new)

```python
TOLERANCE = timedelta(minutes=1)

def is_exempt_booker(item, user) -> bool
def is_short_notice(item, time_from, now) -> bool
def charged_units(item, time_from, time_to) -> int
def period_bounds(item, moment) -> tuple[datetime, datetime]
def quota_used(item, *, user=None, remote_actor=None, period_start, period_end,
               exclude_booking=None) -> int
def quota_status(item, booker, moment=None) -> QuotaStatus  # limit, used, remaining, period
def validate_booking_rules(item, booker, time_from, time_to, *, instance=None,
                           now=None) -> bool  # raises ValidationError, returns counts_toward_quota
```

`quota_used` sums `charged_units` in Python over the matching bookings, which
are few per user and item. That keeps the rounding rule in one place. It can be
moved to SQL later (`Ceil(Extract(epoch from range) / unit)`) if needed.

### 6.2 Where the rules are enforced

- `BookingSerializer.validate()` calls `validate_booking_rules(...)` on
  create, and on update when `time_from`/`time_to` change. It stores the
  returned flag in `attrs["counts_toward_quota"]`. Errors:
  - `{"time_to": ["Bookings for this item must last at least 1 day."]}` (code `min_duration`)
  - `{"non_field_errors": ["You can book this item for at most 4 days per year when booking in advance. You have 1 day left in 2027."]}` (code `quota_exceeded`)
- `BookingViewSet.perform_create` / `perform_update`: wrap in
  `transaction.atomic()` and lock the item row with
  `Item.objects.select_for_update().get(pk=item.pk)` before the check, so two
  parallel requests from the same user cannot both pass. This uses the same
  pattern as the existing `IntegrityError` handling for overlaps.
- `quick_rent.toggle_quick_rent`: no quota check is needed (always
  short-notice), but it sets `counts_toward_quota=False` explicitly.
- CalDAV (`bubble/caldav/views.py`, `_create_booking` and event updates):
  calls the same `validate_booking_rules`. A violation returns `403` with the
  message, as the existing open-ended check does.
- Federation inbox (`bubble/federation/tasks.py`, `_handle_offer_booking`):
  calls the same `validate_booking_rules` with the remote actor. A violation
  is answered with a `Reject` activity, so remote users cannot get around the
  limit.
- Changing an item's quota does **not** touch existing bookings. A lower
  limit only blocks new bookings.

### 6.3 API

- `ItemSerializer` (and the book serializers, which extend it) exposes the 4
  new fields, writable for owners.
- New read-only action `GET /api/items/{id}/booking-quota/`, returning
  `{limit, unit, period, period_start, period_end, used, remaining,
  short_notice}` for the requesting user (`null` limit when no quota is
  set). An optional `?at=<datetime>` query parameter lets the dialog show the
  right year when the user picks a date in another year.
- Regenerate the SDK (`npm run types:openapi`).

### 6.4 Admin

Add the new fields to the item admin. A list filter on
`counts_toward_quota` in the booking admin helps with support questions.

## 7. Frontend implementation

- **`ItemFormFields.tsx`**: a collapsible **"Booking rules"** section, shown
  for `rent`/`borrow` items:
  - `NumberInput` "Max. per person" plus the unit label from `rental_period`
    plus a `Select` for year or month
  - `NumberInput` "Short-notice bookings don't count if made less than … days
    before start" (only enabled when a max. is set)
  - Minimum duration: `NumberInput` plus a unit `Select` (hours or days)
  - All styling from the Mantine theme, with Tailwind for spacing only.
- **`useBookingQuota(itemId, at?)`** hook in `src/hooks/` (React Query, SDK
  call).
- **`BookingDialog.tsx`** and **`BookingEditDialog.tsx`**:
  - Show a hint such as "You have 3 of 4 days left in 2027" next to the date
    pickers, and "Short-notice bookings (≤ 2 days ahead) don't count" when
    that applies.
  - Live client-side check of the minimum duration and the remaining quota.
    It shows the same messages as the server, which stays the authority.
  - When the quota is exceeded, show a short tip: *"You can still book this
    item at short notice, or ask someone else to book it."*
- **`RentalCalendar.tsx`**: when the minimum is 24 h and the user picks a
  single day, default the end to the next day, same hour (or 23:59). This
  avoids accidental "too short" errors.
- Translations for all new strings (DE/EN via `LanguageContext`).

## 8. Possible follow-ups (not in scope)

- **Quota pools:** several items share one quota (e.g. "guest room A or B,
  4 days in total"). This needs a `BookingQuotaGroup` model that items point
  to. The `limits.py` interface already accepts an item, so only the
  "bookings to count" query changes.
- **Real credits:** earning credits by lending your own items, or transferring
  them to friends. This is where a ledger (approach B) becomes worth it, and
  it can be built behind the same `quota_status`/`validate_booking_rules`
  interface.
- **Late-cancellation rule:** count bookings cancelled less than X before the
  start, so users don't block a slot in advance and release it at the last
  minute.
- **Rolling window** (last 365 days) as another `QuotaPeriod` choice.

## 9. Tests

Backend (`bubble/bookings/tests/test_booking_limits.py`):

- `charged_units`: 23:59 h counts as 1 day, 24 h as 1, 24:01 h as 2, and the
  hourly and weekly cases.
- Quota: under the limit, exactly at it, and over it. Cancelled and rejected
  bookings don't count, pending ones do. Owners and co-owners are exempt.
- Short-notice: exempt inside the window, counted outside it. Moving a
  short-notice booking further out makes it count, and the reverse.
- Period attribution at year boundaries in the instance time zone. A
  `month` period.
- Editing a booking excludes it from its own `used`.
- Open-ended bookings: refused when made in advance on quota items, allowed
  at short notice. Quick-rent is unaffected.
- Minimum duration: refused when too short, allowed with the 1-minute
  tolerance, exempt for owners.
- A second user booking "on behalf" succeeds and is charged to that user.
- Concurrency: two parallel creates by the same user cannot both pass (use
  `TransactionTestCase` with threads, or assert that the lock is taken).
- `booking-quota` endpoint: response shape, `?at=` parameter, no-limit case.
- Federation and CalDAV: a remote actor and a CalDAV client are limited the
  same way.

Frontend: unit tests for the hint and validation helpers, and one e2e flow
(set a quota on an item, then book until the limit is reached and see the
error).

## 10. Rollout steps

1. Migration: new `Item` fields (all nullable or with defaults) and
   `Booking.counts_toward_quota` (default `True`). For existing bookings, a
   data migration sets `counts_toward_quota=False` where the booker owns the
   item. All existing items have no limit, so nothing changes for current
   users.
2. `limits.py` and the serializer and viewset integration, with tests.
3. The quota endpoint, then SDK regeneration.
4. Frontend: item form, hook, booking dialogs.
5. Changelog entry. The feature is off by default for every item.
