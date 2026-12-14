import { useLanguage } from '@/contexts/LanguageContext';
import { useBookingQuota } from '@/hooks/useBookingQuota';
import { bookedHours, chargedHours, formatHours, isShorterThanMinimum } from '@/lib/bookingRules';
import { Alert, Stack, Text } from '@mantine/core';
import { AlertTriangle, Info } from 'lucide-react';
import { useEffect, useMemo } from 'react';

interface BookingRulesHintProps {
  itemId: string;
  /** Booking range as datetime-local strings ('' when not chosen yet). */
  timeFrom: string;
  timeTo: string;
  /** Only fetch while the dialog is open. */
  enabled?: boolean;
  /**
   * When editing an existing booking that already counts toward the limit:
   * its range, so its hours are not counted twice.
   */
  existingRange?: { timeFrom: string; timeTo: string } | null;
  /**
   * Reports whether the chosen range breaks a rule (to disable submitting).
   * Going over the booking limit doesn't: such a request is allowed but
   * needs the owner's approval.
   */
  onBlockingChange?: (blocking: boolean) => void;
}

/**
 * Explains the item's booking rules next to the date pickers: minimum
 * duration, how much of the booking limit is left in the period of the chosen
 * start, whether the booking is short-notice (and so doesn't count), and
 * whether it goes over the limit (then the owner has to approve it).
 * The server checks the same rules; this only gives early feedback.
 */
export const BookingRulesHint = ({
  itemId,
  timeFrom,
  timeTo,
  enabled = true,
  existingRange,
  onBlockingChange,
}: BookingRulesHintProps) => {
  const { t, language } = useLanguage();
  const at = timeFrom ? new Date(timeFrom).toISOString() : undefined;
  const { data: rules } = useBookingQuota(itemId, at, enabled);

  const hours = bookedHours(timeFrom, timeTo);

  const analysis = useMemo(() => {
    if (!rules) return null;
    const tooShort = hours != null && isShorterThanMinimum(hours, rules.min_booking_hours);
    const hasLimit = rules.limit_hours != null;
    const missingEnd = hasLimit && !!timeFrom && !timeTo;

    let periodLabel = '';
    let crossesPeriod = false;
    let overLimit = false;
    let balanceAfter = 0;
    if (hasLimit && rules.period_start && rules.period_end) {
      const start = new Date(rules.period_start);
      // Name the period after its middle: its start (midnight in the server's
      // time zone) can fall on the previous day — and year — in the browser's.
      const middle = new Date((start.getTime() + new Date(rules.period_end).getTime()) / 2);
      periodLabel =
        rules.period === 'month'
          ? middle.toLocaleDateString(language, { month: 'long', year: 'numeric' })
          : String(middle.getFullYear());
      if (rules.counts_toward_quota && timeFrom && timeTo && hours != null) {
        const periodEnd = new Date(rules.period_end);
        const end = new Date(timeTo);
        crossesPeriod = end > periodEnd;
        // Only the part inside this period is charged to it.
        const inPeriodHours = bookedHours(
          timeFrom,
          (crossesPeriod ? periodEnd : end).toISOString(),
        );
        let remaining = rules.remaining_hours ?? 0;
        if (existingRange) {
          const ownHours = bookedHours(existingRange.timeFrom, existingRange.timeTo);
          const ownStart = new Date(existingRange.timeFrom);
          if (ownHours != null && ownStart >= start && ownStart < periodEnd) {
            remaining += chargedHours(ownHours);
          }
        }
        const charged = inPeriodHours != null ? chargedHours(inPeriodHours) : 0;
        overLimit = charged > remaining + 1e-6;
        balanceAfter = remaining - charged;
      }
    }
    return {
      tooShort,
      hasLimit,
      missingEnd,
      periodLabel,
      crossesPeriod,
      overLimit,
      balanceAfter,
    };
  }, [rules, hours, timeFrom, timeTo, existingRange, language]);

  const blocking = !!analysis && (analysis.tooShort || analysis.missingEnd);
  useEffect(() => {
    onBlockingChange?.(blocking);
  }, [blocking]);

  if (!rules || !analysis) return null;
  if (rules.min_booking_hours == null && !analysis.hasLimit) return null;

  const errors: string[] = [];
  const warnings: string[] = [];
  const notes: string[] = [];

  if (rules.min_booking_hours != null) {
    const text = t('bookingRules.hint.minDuration', {
      duration: formatHours(rules.min_booking_hours, t),
    });
    (analysis.tooShort ? errors : notes).push(text);
  }

  if (analysis.hasLimit) {
    const limit = formatHours(rules.limit_hours!, t);
    if (analysis.missingEnd) errors.push(t('bookingRules.hint.endRequired'));
    if (timeFrom && !rules.counts_toward_quota) {
      notes.push(t('bookingRules.hint.shortNotice', { limit }));
    } else {
      const text = t('bookingRules.hint.remaining', {
        remaining: formatHours(rules.remaining_hours ?? 0, t),
        limit,
        period: analysis.periodLabel,
      });
      if (analysis.overLimit) {
        warnings.push(text);
        warnings.push(
          t('bookingRules.hint.overLimit', {
            period: analysis.periodLabel,
            after: formatHours(analysis.balanceAfter, t),
          }),
        );
        warnings.push(t('bookingRules.hint.overLimitTip'));
      } else {
        notes.push(text);
      }
      if (rules.short_notice_hours != null) {
        notes.push(
          t('bookingRules.hint.shortNoticeRule', {
            duration: formatHours(rules.short_notice_hours, t),
          }),
        );
      }
      if (analysis.crossesPeriod) {
        notes.push(
          t(
            rules.period === 'month'
              ? 'bookingRules.hint.splitMonth'
              : 'bookingRules.hint.splitYear',
          ),
        );
      }
    }
  }

  return (
    <Stack gap="xs">
      {errors.length > 0 && (
        <Alert color="red" icon={<AlertTriangle size={16} />} p="xs">
          {errors.map(text => (
            <Text key={text} size="sm">
              {text}
            </Text>
          ))}
        </Alert>
      )}
      {warnings.length > 0 && (
        <Alert color="orange" icon={<AlertTriangle size={16} />} p="xs">
          {warnings.map(text => (
            <Text key={text} size="sm">
              {text}
            </Text>
          ))}
        </Alert>
      )}
      {notes.length > 0 && (
        <Alert color="blue" icon={<Info size={16} />} p="xs">
          {notes.map(text => (
            <Text key={text} size="sm">
              {text}
            </Text>
          ))}
        </Alert>
      )}
    </Stack>
  );
};
