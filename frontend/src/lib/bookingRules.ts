/**
 * Helpers for item booking rules (minimum duration, booking limit).
 *
 * Mirrors `backend/bubble/bookings/limits.py`: durations are configured in
 * whole hours, and a tolerance of one minute lets a booking "until 23:59"
 * count as a full day.
 */

import type { TranslationKey } from '@/contexts/LanguageContext';
import type { RentalPeriod } from '@/lib/currency';
import { BookingQuotaPeriodEnum } from '@/services/django';

export const TOLERANCE_HOURS = 1 / 60;

type Translate = (key: TranslationKey, params?: Record<string, string | number>) => string;

/**
 * Human-readable duration in whole days and hours, e.g. "1 day 12 hours".
 * A negative balance (an approved overrun of the limit) gets a minus sign and
 * is rounded up, e.g. "-2 days".
 */
export const formatHours = (hours: number, t: Translate): string => {
  if (hours < -1e-9) return `-${formatHours(Math.ceil(-hours - 1e-9), t)}`;
  const total = Math.max(Math.floor(hours + 1e-9), 0);
  const days = Math.floor(total / 24);
  const rest = total % 24;
  const parts: string[] = [];
  if (days) parts.push(`${days} ${days === 1 ? t('time.day') : t('time.days')}`);
  if (rest || parts.length === 0) {
    parts.push(`${rest} ${rest === 1 ? t('time.hour') : t('time.hours')}`);
  }
  return parts.join(' ');
};

/**
 * Length of a booking in the item's rental period: weeks for weekly items,
 * days for daily items (e.g. "2 days" rather than "48 hours"), hours
 * otherwise. Whatever does not fill a whole period is added in the next
 * smaller unit ("1 week 2 days", "1 day 3 hours"). A booking until 23:59
 * rounds up to the full hour.
 */
export const formatRentalDuration = (
  hours: number,
  rentalPeriod: RentalPeriod,
  t: Translate,
): string => {
  let rest = Math.max(Math.round(hours), 0);
  const parts: string[] = [];
  const push = (count: number, one: TranslationKey, many: TranslationKey) => {
    if (count) parts.push(`${count} ${count === 1 ? t(one) : t(many)}`);
  };
  if (rentalPeriod === 'w') {
    push(Math.floor(rest / 168), 'time.week', 'time.weeks');
    rest %= 168;
  }
  if (rentalPeriod === 'w' || rentalPeriod === 'd') {
    push(Math.floor(rest / 24), 'time.day', 'time.days');
    rest %= 24;
  }
  push(rest, 'time.hour', 'time.hours');
  if (parts.length === 0) parts.push(`0 ${t('time.hours')}`);
  return parts.join(' ');
};

/** Booked hours between two date strings, or null when the range is invalid. */
export const bookedHours = (timeFrom: string, timeTo: string): number | null => {
  if (!timeFrom || !timeTo) return null;
  const hours = (new Date(timeTo).getTime() - new Date(timeFrom).getTime()) / 3_600_000;
  return Number.isFinite(hours) && hours > 0 ? hours : null;
};

/** Hours a booking uses up of the booking limit (one minute of tolerance). */
export const chargedHours = (hours: number): number => Math.max(hours - TOLERANCE_HOURS, 0);

export const isShorterThanMinimum = (hours: number, minHours: number | null | undefined) =>
  !!minHours && hours < minHours - TOLERANCE_HOURS;

/** Form values of the booking rules, in whole hours ('' = not set). */
export type BookingRulesFormData = {
  min_booking_hours: number | '';
  booking_quota_hours: number | '';
  booking_quota_period: BookingQuotaPeriodEnum;
  booking_quota_short_notice_hours: number | '';
  rental_open_end: boolean;
  /** The item's rental period ('h', 'd', 'w'); sets the default unit. */
  rental_period?: string;
};

export const EMPTY_BOOKING_RULES = {
  min_booking_hours: '' as const,
  booking_quota_hours: '' as const,
  booking_quota_period: 'year' as BookingQuotaPeriodEnum,
  booking_quota_short_notice_hours: '' as const,
};

/** Map item API values (null = not set) to form values. */
export const bookingRulesFromItem = (item: {
  min_booking_hours?: number | null;
  booking_quota_hours?: number | null;
  booking_quota_period?: BookingQuotaPeriodEnum;
  booking_quota_short_notice_hours?: number | null;
}): Omit<BookingRulesFormData, 'rental_open_end' | 'rental_period'> => ({
  min_booking_hours: item.min_booking_hours ?? '',
  booking_quota_hours: item.booking_quota_hours ?? '',
  booking_quota_period: item.booking_quota_period ?? 'year',
  booking_quota_short_notice_hours: item.booking_quota_short_notice_hours ?? '',
});

/** Map form values to the item API payload (null = not set). */
export const bookingRulesPayload = (formData: Partial<BookingRulesFormData>) => ({
  min_booking_hours: formData.min_booking_hours === '' ? null : formData.min_booking_hours,
  booking_quota_hours: formData.booking_quota_hours === '' ? null : formData.booking_quota_hours,
  booking_quota_period: formData.booking_quota_period,
  booking_quota_short_notice_hours:
    formData.booking_quota_short_notice_hours === ''
      ? null
      : formData.booking_quota_short_notice_hours,
});
