/**
 * Helpers for item booking rules (minimum duration, booking limit).
 *
 * Mirrors `backend/bubble/bookings/limits.py`: durations are configured in
 * whole hours, and a tolerance of one minute lets a booking "until 23:59"
 * count as a full day.
 */

export const TOLERANCE_HOURS = 1 / 60;

type Translate = (key: string, params?: Record<string, string | number>) => string;

/** Human-readable duration in whole days and hours, e.g. "1 day 12 hours". */
export const formatHours = (hours: number, t: Translate): string => {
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
