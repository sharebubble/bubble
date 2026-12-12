import { useLanguage } from '@/contexts/LanguageContext';
import { FieldStates } from '@/hooks/useFieldAutoSave';
import { BookingQuotaPeriodEnum } from '@/services/django';
import { Group, NumberInput, Select, Text } from '@mantine/core';
import { Check, Loader2 } from 'lucide-react';
import { useEffect, useState } from 'react';

/** Form values of the booking rules, in whole hours ('' = not set). */
export type BookingRulesFormData = {
  min_booking_hours: number | '';
  booking_quota_hours: number | '';
  booking_quota_period: BookingQuotaPeriodEnum;
  booking_quota_short_notice_hours: number | '';
  rental_open_end: boolean;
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
}): Omit<BookingRulesFormData, 'rental_open_end'> => ({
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

type Unit = 'hours' | 'days';

const statusSection = (fieldName: string, fieldStates?: FieldStates) => {
  const state = fieldStates?.[fieldName];
  if (state?.status === 'saving') {
    return <Loader2 size={16} className="animate-spin" color="var(--mantine-color-dimmed)" />;
  }
  if (state?.status === 'success') {
    return <Check size={16} color="var(--mantine-color-green-6)" />;
  }
  return undefined;
};

interface DurationInputProps {
  id: string;
  label: string;
  description?: string;
  /** Value in hours, '' when not set. */
  value: number | '';
  onChange: (hours: number | '') => void;
  /** Called when the user is done editing (blur or unit change). */
  onCommit?: (hours: number | null) => void;
  disabled?: boolean;
  fieldStates?: FieldStates;
}

/** Number input with an hours / days unit picker; the value is kept in hours. */
const DurationInput = ({
  id,
  label,
  description,
  value,
  onChange,
  onCommit,
  disabled,
  fieldStates,
}: DurationInputProps) => {
  const { t } = useLanguage();
  const [unit, setUnit] = useState<Unit>(() =>
    value !== '' && value > 0 && value % 24 === 0 ? 'days' : 'hours',
  );

  // Switch to days once a value that is a whole number of days loads.
  useEffect(() => {
    if (value !== '' && value > 0 && value % 24 === 0) setUnit('days');
  }, [value === '']);

  const factor = unit === 'days' ? 24 : 1;
  const displayed = value === '' ? '' : value / factor;
  const state = fieldStates?.[id];

  return (
    <Group align="flex-end" gap="xs" wrap="nowrap">
      <NumberInput
        id={id}
        className="flex-1"
        label={label}
        description={description}
        value={displayed}
        min={0}
        step={1}
        allowDecimal={unit === 'days'}
        decimalScale={unit === 'days' ? 2 : 0}
        onChange={next => {
          onChange(next === '' ? '' : Math.round(Number(next) * factor));
        }}
        onBlur={() => onCommit?.(value === '' || value === 0 ? null : value)}
        disabled={disabled}
        rightSection={statusSection(id, fieldStates)}
        error={state?.status === 'error' ? state.errorMessage || true : undefined}
      />
      <Select
        aria-label={t('bookingRules.unit')}
        className="w-28"
        value={unit}
        onChange={next => {
          if (next) setUnit(next as Unit);
        }}
        data={[
          { value: 'hours', label: t('time.hours') },
          { value: 'days', label: t('time.days') },
        ]}
        allowDeselect={false}
        disabled={disabled}
      />
    </Group>
  );
};

interface BookingRulesFieldsProps {
  formData: BookingRulesFormData;
  setFormData: (updater: (prev: any) => any) => void;
  disabled?: boolean;
  fieldStates?: FieldStates;
  /** Auto-save a single field (null clears it). */
  onFieldChange?: (fieldName: string, value: unknown) => void;
}

/**
 * Booking rules of a rent / borrow item: minimum booking duration and a
 * booking limit per person and year (or month). Short-notice bookings can be
 * exempted from the limit. The limit applies to owners and co-owners too.
 */
export const BookingRulesFields = ({
  formData,
  setFormData,
  disabled,
  fieldStates,
  onFieldChange,
}: BookingRulesFieldsProps) => {
  const { t } = useLanguage();
  const hasQuota = formData.booking_quota_hours !== '' && formData.booking_quota_hours > 0;

  const set = (name: keyof BookingRulesFormData) => (hours: number | '') =>
    setFormData(prev => ({ ...prev, [name]: hours }));
  const commit = (name: keyof BookingRulesFormData) => (hours: number | null) =>
    onFieldChange?.(name, hours);

  return (
    <div className="space-y-4">
      <Text size="sm" c="dimmed">
        {t('bookingRules.description')}
      </Text>

      <DurationInput
        id="min_booking_hours"
        label={t('bookingRules.minDuration')}
        description={t('bookingRules.minDurationHint')}
        value={formData.min_booking_hours}
        onChange={set('min_booking_hours')}
        onCommit={commit('min_booking_hours')}
        disabled={disabled}
        fieldStates={fieldStates}
      />

      <div className="grid grid-cols-1 md:grid-cols-[1fr_auto] gap-4 items-end">
        <DurationInput
          id="booking_quota_hours"
          label={t('bookingRules.quota')}
          description={
            formData.rental_open_end
              ? t('bookingRules.quotaOpenEndConflict')
              : t('bookingRules.quotaHint')
          }
          value={formData.booking_quota_hours}
          onChange={set('booking_quota_hours')}
          onCommit={commit('booking_quota_hours')}
          disabled={disabled || formData.rental_open_end}
          fieldStates={fieldStates}
        />
        <Select
          id="booking_quota_period"
          label={t('bookingRules.period')}
          value={formData.booking_quota_period}
          onChange={value => {
            if (!value) return;
            setFormData(prev => ({ ...prev, booking_quota_period: value }));
            onFieldChange?.('booking_quota_period', value);
          }}
          data={[
            { value: 'year', label: t('bookingRules.period.year') },
            { value: 'month', label: t('bookingRules.period.month') },
          ]}
          allowDeselect={false}
          disabled={disabled || !hasQuota}
          rightSection={statusSection('booking_quota_period', fieldStates)}
        />
      </div>

      <DurationInput
        id="booking_quota_short_notice_hours"
        label={t('bookingRules.shortNotice')}
        description={t('bookingRules.shortNoticeHint')}
        value={formData.booking_quota_short_notice_hours}
        onChange={set('booking_quota_short_notice_hours')}
        onCommit={commit('booking_quota_short_notice_hours')}
        disabled={disabled || !hasQuota}
        fieldStates={fieldStates}
      />
    </div>
  );
};
