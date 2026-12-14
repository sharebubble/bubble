# Booking limits: quota per person and period, minimum duration

Status: **implemented** (backend, API, frontend).

## 1. Requirements

1. An item owner can cap how much **one person** may book an item **per
   year** (or per month), e.g. "at most 4 days per person per year" for a
   guest room.
2. The cap applies only to bookings **made in advance**. **Short-notice**
   bookings (e.g. made 2 days or less before the start) do not count, so an
   item that would otherwise sit empty can still be used.
3. A user who has used up their quota can ask another user to book for them.
   That booking counts against the other user's quota.
4. An owner can set a **minimum booking duration**, e.g. 24 h for a guest room.
   Picking 23:59 as the end time must still count as a full day.
5. The rules apply to **everyone**, owners and co-owners included.

## 2. Approach: a computed quota, not a credit ledger

| | **A. Computed quota** (chosen) | **B. Credit ledger** |
| --- | --- | --- |
| Idea | Count the person's bookings for this item in the period and compare the total with the item's limit | Each person gets N credits per item and year in a ledger table. A booking debits credits and a cancellation refunds them |
| New tables | none (only new fields on `Item` and `Booking`) | `CreditAccount`, `CreditTransaction`, yearly grant job |
| Cancel, reject or edit | nothing to do: the next count simply leaves the booking out | must refund or re-debit, with drift and reconciliation bugs |
| Changing the limit mid-year | applies at once | needs a re-grant of every account |
| "Ask a friend to book for me" | works naturally: the friend's booking counts against the friend | needs a transfer feature, or works the same way as A |

The requirements describe a **limit**, not a currency. All of the logic sits
behind one module (`backend/bubble/bookings/limits.py`), so a ledger could
replace it later if real credits (earned, transferable or pooled) are ever
needed.

## 3. Decisions

These choices were confirmed while the feature was being planned:

| Question | Decision |
| --- | --- |
| Do owners and co-owners follow the rules? | **Yes**, the same as everyone else |
| Do pending requests count? | **Yes**. A rejected or cancelled booking frees its hours again |
| A booking crosses into a new period (30 Dec to 2 Jan) | It is **split automatically** into one booking per period, and each part is charged to its own period |
| Open-ended bookings on items with a limit | **Never** allowed. This also turns off QR quick-rent, which creates open-ended bookings |
| Extras | A **"booked for"** note on a booking, and a **monthly** period besides the yearly one |
| A request goes over the limit | It is **still allowed**, but never auto-confirmed: an owner or co-owner has to approve it. Once approved it counts like any booking, so the booker's balance goes negative (e.g. "-2 days") |

## 4. Data model

### `Item` (rent / borrow items; tracked by `simple-history`)

| Field | Meaning |
| --- | --- |
| `min_booking_hours` | Shortest allowed booking, in hours. Null means no minimum |
| `booking_quota_hours` | Max. hours per person and period (e.g. 96 = 4 days). Null means no limit |
| `booking_quota_period` | `year` (calendar year, the default) or `month` |
| `booking_quota_short_notice_hours` | Bookings made at most this long before they start don't count. Null means every booking counts |

Item validation refuses combining `booking_quota_hours` with
`rental_open_end`.

### `Booking`

| Field | Meaning |
| --- | --- |
| `counts_toward_quota` | Set when the booking is made, and again when its times change or it is revived from cancelled or rejected. `False` for short-notice bookings |
| `booked_for` | Optional free text, e.g. "for my sister Anna". It doesn't affect the quota |
| `split_from` | Set on the later parts of a split booking and points to the first part |
| `exceeds_quota` | Set together with `counts_toward_quota`: the booking goes beyond the booker's limit. It stays set after approval, as a record that the limit was overridden |

Index: `(item, user, counts_toward_quota, time_from)`.

## 5. Rules (`bubble/bookings/limits.py`)

- **Tolerance:** 1 minute. A booking of 23:59 h meets a 24 h minimum, and a
  booking uses up `duration - 1 min` of the quota.
- **Minimum duration** applies to every booking with an end time, including
  short-notice bookings.
- **Short-notice:** `time_from - now <= booking_quota_short_notice_hours`
  makes a booking exempt (`counts_toward_quota = False`).
- **Usage** is the sum of `duration - tolerance` over the person's bookings
  of the item that count, with status pending, confirmed, in progress or
  completed, whose `time_from` falls in the period. Periods follow the
  instance time zone.
- **Check:** for each period a booking touches, usage plus the booking's own
  part is compared with the limit. When a booking is edited, it is left out of
  its own usage. Going over doesn't refuse the booking: it sets
  `exceeds_quota` and adds a message explaining the overrun and the balance
  after approval.
- **Approval:** a booking that exceeds the limit is never auto-confirmed, not
  even for owners or on self-service items. Any owner or co-owner can approve
  it. When the booker moves or extends a confirmed booking beyond the limit,
  it goes back to pending; when an owner does, it stays confirmed.
- **Balance:** `limit - usage`, which is negative after an approved overrun.
- **Concurrency:** the item row is locked (`select_for_update`) while
  counting, so two requests by the same person can't both pass.
- **Remote bookers** (federation) are counted per `remote_booker_actor`.

## 6. Where the rules are enforced

| Channel | Behaviour |
| --- | --- |
| REST `POST/PATCH /api/bookings/` | `BookingSerializer` runs the check on create, on time changes, and when a booking is revived (cancelled to pending). Errors on `time_to` (minimum duration, end time missing, period crossing on edit). Over the limit: created as pending with `exceeds_quota` |
| REST create crossing a period | `BookingViewSet.perform_create` creates one booking per period. The parts share the offer by duration and are auto-confirmed together (judged on the whole stay). Each part gets a message saying it was split |
| REST status change on a split part | Confirming, rejecting or cancelling one part does the same to the other parts that were in the same state. Parts that have already ended are not cancelled |
| CalDAV PUT | Same check. Refused with `403` on a violation, including a booking that crosses a period, because one calendar event maps to one booking. Over the limit: pending with `exceeds_quota` |
| Federation inbound offer | Same check. On a violation the booking is stored as rejected and a `Reject` activity is sent back. Over the limit: pending with `exceeds_quota`, for the owner to decide |
| QR quick-rent | Not offered on items with a limit (it creates open-ended bookings) |

### API

- Item serializers expose the four item fields, so the SDK has them.
- `GET /api/bookings/quota/?item=<uuid>&at=<datetime>` returns
  `{min_booking_hours, limit_hours, period, period_start, period_end,
  used_hours, remaining_hours, short_notice_hours, counts_toward_quota}` for
  the requesting user. `at` defaults to now. The booking dialog passes the
  chosen start time.

## 7. Frontend

- **Item editor** (`EditItem`, and through it `EditBook`): a collapsible
  **"Booking rules"** section for rent / borrow items
  (`components/items/BookingRulesFields.tsx`). It has duration inputs with
  an hours / days unit picker and auto-saves like the other fields. "Allow
  open-ended rental" is disabled while a limit is set, and the reverse.
- **Booking dialog and booking edit dialog:** `BookingRulesHint` (backed by
  the `useBookingQuota` hook) shows:
  - the minimum duration
  - "Your balance for 2027: X (limit: Y)" (negative after an approved overrun)
  - that short-notice bookings don't count
  - that a booking will be split at the new year or month

  It flags a too-short booking and disables submitting. A booking over the
  limit can still be sent: an orange warning says the owner has to approve
  it and shows the balance after approval, and suggests booking at short
  notice or asking someone else instead. The server stays the authority.
- **Booking conversation panel:** a booking with `exceeds_quota` shows a
  warning: to the owner, that approving it overrides the limit; to the
  booker, that it waits for approval (or was approved, leaving a negative
  balance).
- **"Booked for"** is an optional field in the booking dialog, and it is
  shown in the booking conversation panel together with a note on split
  parts.
- EN and DE translations are included.

## 8. Possible follow-ups

- **Quota pools:** several items share one quota (e.g. "guest room A or B,
  4 days in total"). This needs a `BookingQuotaGroup` that items point to.
  Only the "bookings to count" query in `limits.py` changes.
- **Real credits:** earning credits by lending your own items, or
  transferring them. A ledger could be built behind the same
  `plan_booking` / `quota_status` interface.
- **Late-cancellation rule:** count bookings cancelled less than X before the
  start.
- **Rolling window** (last 365 days) as another period choice.

## 9. Tests

`backend/bubble/bookings/tests/test_booking_limits.py` covers:

- the helpers: tolerance, period bounds, splitting (year, month, slivers),
  sharing the offer
- the minimum duration, including for owners and short-notice bookings
- the limit and the period, which statuses count, owners and co-owners, a
  friend booking on someone's behalf
- going over the limit: flagged and pending (also for owners and
  self-service), owner approval leaving a negative balance, rescheduling
  beyond the limit by the booker or the owner
- short-notice exemption and rescheduling, edits, reviving a cancelled
  booking, refusing open-ended bookings
- splitting at new year and month, auto-confirming and carrying status over
  to the parts, refusing a split on edit
- the quota endpoint, and the item validation
- CalDAV and federation
