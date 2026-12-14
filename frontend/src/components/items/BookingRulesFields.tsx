import { useLanguage } from '@/contexts/LanguageContext';
import { FieldStates } from '@/hooks/useFieldAutoSave';
import { type BookingRulesFormData } from '@/lib/bookingRules';
import { Group, Input, NumberInput, Select, Text } from '@mantine/core';
import { Check, Loader2 } from 'lucide-react';
import { ReactNode, useEffect, useRef, useState } from 'react';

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
  /**
   * Unit to show by default, from the item's rental period; null while the
   * rental period is not known yet (e.g. the item is still loading).
   */
  defaultUnit: Unit | null;
  /** Extra controls shown after the unit picker (e.g. the period select). */
  children?: ReactNode;
}

/** The default unit, unless the value is not a whole number of days. */
const unitFor = (hours: number | '', preferred: Unit): Unit =>
  preferred === 'days' && hours !== '' && hours % 24 !== 0 ? 'hours' : preferred;

/** Hourly items count in hours, daily and weekly items in days. */
const unitForRentalPeriod = (rentalPeriod?: string): Unit | null => {
  if (rentalPeriod === 'd' || rentalPeriod === 'w') return 'days';
  if (rentalPeriod === 'h') return 'hours';
  return null;
};

const toCommitted = (hours: number | '') => (hours === '' || hours === 0 ? null : hours);

/**
 * Compact number input with an hours / days unit select; the value is kept in
 * hours. Switching the unit keeps the typed number ("1" stays 1, now in days).
 */
const DurationInput = ({
  id,
  label,
  description,
  value,
  onChange,
  onCommit,
  disabled,
  fieldStates,
  defaultUnit,
  children,
}: DurationInputProps) => {
  const { t } = useLanguage();
  const preferredUnit = defaultUnit ?? 'hours';
  const [unit, setUnit] = useState<Unit>(() => unitFor(value, preferredUnit));

  // Follow the item's rental period: when it changes, switch the unit.
  const [prevDefaultUnit, setPrevDefaultUnit] = useState(defaultUnit);
  if (prevDefaultUnit !== defaultUnit) {
    setPrevDefaultUnit(defaultUnit);
    // The rental period arriving with the loaded item is not a change by the
    // user: show the saved value as it is (whole days in days).
    setUnit(prevDefaultUnit === null ? unitFor(value, preferredUnit) : preferredUnit);
  }
  // A whole number of days just converts (48 hours -> 2 days). Anything else
  // keeps the typed number, like a manual unit change ("4 hours" -> "4 days"),
  // and that new value is saved. Done in an effect: it updates the parent.
  const lastDefaultUnit = useRef(defaultUnit);
  useEffect(() => {
    const previous = lastDefaultUnit.current;
    if (previous === defaultUnit) return;
    lastDefaultUnit.current = defaultUnit;
    if (previous === null) return;
    if (defaultUnit === 'days' && value !== '' && value % 24 !== 0) {
      const hours = value * 24;
      onChange(hours);
      onCommit?.(toCommitted(hours));
    }
    // Only react to rental period changes, not to every value change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [defaultUnit]);

  // When a saved value first arrives (the item loads after mount), show it in
  // the default unit unless it is not a whole number of days. Typing doesn't
  // count as arriving.
  const [awaitingValue, setAwaitingValue] = useState(value === '');
  if (awaitingValue && value !== '') {
    setAwaitingValue(false);
    setUnit(unitFor(value, preferredUnit));
  }

  const factor = unit === 'days' ? 24 : 1;
  const displayed = value === '' ? '' : Math.round((value / factor) * 100) / 100;
  const state = fieldStates?.[id];

  const changeUnit = (next: Unit) => {
    if (next === unit) return;
    setUnit(next);
    if (displayed === '') return;
    const hours = Math.round(displayed * (next === 'days' ? 24 : 1));
    onChange(hours);
    onCommit?.(toCommitted(hours));
  };

  return (
    <Input.Wrapper
      id={id}
      label={label}
      description={description}
      error={state?.status === 'error' ? state.errorMessage : undefined}
      inputWrapperOrder={['label', 'input', 'description', 'error']}
      // Keep the help text narrow so the field stays compact; the controls
      // take their natural width.
      styles={{ description: { maxWidth: 300 } }}
    >
      <Group gap="xs" wrap="wrap" mb={4}>
        <NumberInput
          id={id}
          w={76}
          value={displayed}
          min={0}
          step={1}
          hideControls
          allowDecimal={unit === 'days'}
          decimalScale={unit === 'days' ? 2 : 0}
          placeholder="–"
          onChange={next => {
            setAwaitingValue(false);
            onChange(next === '' ? '' : Math.round(Number(next) * factor));
          }}
          onBlur={() => onCommit?.(toCommitted(value))}
          disabled={disabled}
          rightSection={statusSection(id, fieldStates)}
          error={state?.status === 'error'}
        />
        <Select
          aria-label={t('bookingRules.unit')}
          w={110}
          value={unit}
          onChange={next => {
            if (next) changeUnit(next as Unit);
          }}
          data={[
            { value: 'hours', label: t('time.hours') },
            { value: 'days', label: t('time.days') },
          ]}
          allowDeselect={false}
          disabled={disabled}
        />
        {children}
      </Group>
    </Input.Wrapper>
  );
};

interface BookingRulesFieldsProps<T extends BookingRulesFormData> {
  formData: T;
  setFormData: (updater: (prev: T) => T) => void;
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
export const BookingRulesFields = <T extends BookingRulesFormData>({
  formData,
  setFormData,
  disabled,
  fieldStates,
  onFieldChange,
}: BookingRulesFieldsProps<T>) => {
  const { t } = useLanguage();
  const hasQuota = formData.booking_quota_hours !== '' && formData.booking_quota_hours > 0;
  const defaultUnit = unitForRentalPeriod(formData.rental_period);

  const set = (name: keyof BookingRulesFormData) => (hours: number | '') =>
    setFormData(prev => ({ ...prev, [name]: hours }) as T);
  const commit = (name: keyof BookingRulesFormData) => (hours: number | null) =>
    onFieldChange?.(name, hours);

  return (
    <div className="space-y-4">
      <Text size="sm" c="dimmed">
        {t('bookingRules.description')}
      </Text>

      <div className="flex flex-wrap gap-x-12 gap-y-5">
        <DurationInput
          id="min_booking_hours"
          label={t('bookingRules.minDuration')}
          description={t('bookingRules.minDurationHint')}
          value={formData.min_booking_hours}
          onChange={set('min_booking_hours')}
          onCommit={commit('min_booking_hours')}
          disabled={disabled}
          fieldStates={fieldStates}
          defaultUnit={defaultUnit}
        />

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
          defaultUnit={defaultUnit}
        >
          <Group gap="xs" wrap="nowrap">
            <Text size="sm" c="dimmed">
              {t('bookingRules.per')}
            </Text>
            <Select
              id="booking_quota_period"
              aria-label={t('bookingRules.period')}
              w={110}
              value={formData.booking_quota_period}
              onChange={value => {
                if (!value) return;
                setFormData(prev => ({ ...prev, booking_quota_period: value }) as T);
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
          </Group>
        </DurationInput>

        <DurationInput
          id="booking_quota_short_notice_hours"
          label={t('bookingRules.shortNotice')}
          description={t('bookingRules.shortNoticeHint')}
          value={formData.booking_quota_short_notice_hours}
          onChange={set('booking_quota_short_notice_hours')}
          onCommit={commit('booking_quota_short_notice_hours')}
          disabled={disabled || !hasQuota}
          fieldStates={fieldStates}
          defaultUnit={defaultUnit}
        />
      </div>
    </div>
  );
};
