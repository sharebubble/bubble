import { BookingDialog } from '@/components/items/BookingDialog';
import { CalendarSubscribeButton } from '@/components/calendar/CalendarSubscribeButton';
import { FavoriteButton } from '@/components/items/FavoriteButton';
import { ItemComments } from '@/components/items/ItemComments';
import { PreviousRentals } from '@/components/items/PreviousRentals';
import { BookingStatsDialog } from '@/components/items/BookingStatsDialog';
import { ItemImageCarousel } from '@/components/items/ItemImageCarousel';
import { RentalCalendar } from '@/components/items/RentalCalendar';
import { ShareButton } from '@/components/items/ShareButton';
import {
  getSalesTypeBadgeProps,
  getStatusLabel,
  getStatusMantineColor,
} from '@/components/items/status';
import { AddToCollectionPopover } from '@/components/collections/AddToCollectionPopover';
import { BackButton } from '@/components/layout/BackButton';
import OwnerLink from '@/components/users/OwnerLink';
import { useLanguage } from '@/contexts/LanguageContext';
import { useAuth } from '@/hooks/useAuth';
import { ItemNotFoundError, useItem } from '@/hooks/useItem';
import { ItemNotFound } from '@/components/items/ItemNotFound';
import { useDeleteItem } from '@/hooks/useMyItems';
import { useDownloadQuickRentPdf } from '@/hooks/useQuickRent';
import { useItemCollections } from '@/hooks/useCollections';
import { convertLineBreaks } from '@/lib/convertLineBreaks';
import { formatPrice, getRentalPeriodSuffixKey } from '@/lib/currency';
import { cn } from '@/lib/utils';
import { getCategoryIcon, getCategoryTranslationKey } from '@/lib/categoryIcons';
import { ActionIcon, Badge, Button, Text, Tooltip } from '@mantine/core';
import { modals } from '@mantine/modals';
import { formatDistanceToNow } from 'date-fns';
import {
  BookMarked,
  Calendar,
  ChartBar,
  Edit3,
  History,
  MapPin,
  QrCode,
  Trash2,
  Zap,
} from 'lucide-react';
import { createElement, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom';

const ItemDetail = () => {
  const { itemUuid } = useParams<{ itemUuid: string }>();
  const navigate = useNavigate();
  const { user } = useAuth();
  const { t } = useLanguage();
  const { data: item, isLoading, error } = useItem(itemUuid);
  const deleteItemMutation = useDeleteItem();
  const downloadQuickRentPdf = useDownloadQuickRentPdf();
  const { data: itemCollections } = useItemCollections(user ? itemUuid : undefined);

  const [selectedStartDate, setSelectedStartDate] = useState<Date | undefined>();
  const [selectedEndDate, setSelectedEndDate] = useState<Date | undefined>();
  const [showBookingDialog, setShowBookingDialog] = useState(false);
  const [showStats, setShowStats] = useState(false);

  const location = useLocation();
  const rentalCalendarRef = useRef<HTMLDivElement | null>(null);

  const isOwner = useMemo(() => {
    if (!user || !item) return false;
    return item.user === user.id;
  }, [user, item]);

  const handleDateRangeSelect = (start: Date, end: Date) => {
    setSelectedStartDate(start);
    setSelectedEndDate(end);
  };

  const handleBookNowFromCalendar = (start: Date, end: Date) => {
    setSelectedStartDate(start);
    setSelectedEndDate(end);
    setShowBookingDialog(true);
  };

  // If the URL contains #booking, scroll to the booking calendar and reveal it.
  useEffect(() => {
    if (location.hash === '#booking' && rentalCalendarRef.current) {
      rentalCalendarRef.current.scrollIntoView({ behavior: 'smooth', block: 'start' });
      history.replaceState(null, '', location.pathname + location.search);
    }
  }, [location.hash, location.pathname, location.search]);

  const handleDelete = async () => {
    if (!item) return;
    await deleteItemMutation.mutateAsync(item.id, {
      onSuccess: () => navigate('/my-items'),
    });
  };

  const openDeleteConfirm = () =>
    modals.openConfirmModal({
      title: t('itemDetail.deleteConfirmTitle'),
      children: <Text size="sm">{t('itemDetail.deleteConfirmDescription')}</Text>,
      labels: { confirm: t('common.delete'), cancel: t('common.cancel') },
      confirmProps: { color: 'red' },
      onConfirm: () => void handleDelete(),
    });

  if (isLoading) {
    return (
      <div className="container mx-auto px-4 py-8 text-center text-[var(--mantine-color-dimmed)]">
        {t('common.loading')}
      </div>
    );
  }

  if (error instanceof ItemNotFoundError || (!error && !item)) {
    return <ItemNotFound />;
  }

  if (error || !item) {
    return (
      <div className="container mx-auto px-4 py-16 text-center">
        <Text c="red">{error?.message}</Text>
        <Button component={Link} to="/" mt="md" variant="light">
          {t('common.back')}
        </Button>
      </div>
    );
  }

  const {
    name,
    description,
    category,
    condition,
    sales_type,
    price,
    price_currency,
    created_at,
    images,
  } = item;

  // Canonical link to this item — without any hash/query of the current URL.
  const shareUrl = `${window.location.origin}/item/${item.id}`;

  const isRental = sales_type === 'rent' || sales_type === 'borrow';
  const isWanted = sales_type === 'want_buy' || sales_type === 'want_rent';
  const hasImages = images.length > 0;

  // Rating aggregates are exposed by the item API; the generated type may not
  // include them yet, so read them through a narrow cast.
  const ratings = item as typeof item & {
    average_rating?: number | null;
    rating_count?: number;
    comment_count?: number;
  };

  const conditionMap: Record<number, string> = {
    0: t('condition.new'),
    1: t('condition.used'),
    2: t('condition.broken'),
  };
  const conditionLabel =
    (condition !== undefined ? conditionMap[condition] : undefined) ?? t('condition.unknown');

  // `location_detail` is added by the backend serializer; the generated SDK
  // type doesn't include it yet (regenerate with `npm run types:openapi`).
  const locationDetail = (item as { location_detail?: { name?: string; section?: string } | null })
    .location_detail;
  const currentLocation = locationDetail?.name
    ? [locationDetail.section, locationDetail.name].filter(Boolean).join(' · ')
    : null;

  const properties = Object.entries(
    (item.properties && typeof item.properties === 'object' && !Array.isArray(item.properties)
      ? item.properties
      : {}) as Record<string, unknown>,
  )
    .filter(([key]) => key !== 'metadata')
    .sort(([a], [b]) => a.localeCompare(b));

  // Booking action: label + whether it is disabled for the current viewer.
  const actionLabel = (() => {
    switch (sales_type) {
      case 'rent':
        return t('itemDetail.rentNow');
      case 'borrow':
        return t('itemDetail.borrowNow');
      case 'donate':
        return t('itemDetail.requestDonate');
      case 'want_buy':
      case 'want_rent':
        return t('itemDetail.contactOwner');
      default:
        return t('itemDetail.buyNow');
    }
  })();

  const buyingAllowed = item.status === 2 || item.status === 3; // 2 = available, 3 = reserved
  const bookingDisabled =
    !user ||
    (isWanted
      ? false
      : (isOwner && !!price && !isRental) || (!buyingAllowed && !!price && !isRental));
  const showBookingAction = !isOwner || isRental || isWanted;
  const hasDescription = description !== undefined && description !== null && description !== '';
  // Scan-to-rent QR codes need auto-approval (nobody confirms a scan by hand)
  // and open-ended rentals (the return time is only known at the next scan).
  const supportsQuickRent = isRental && !!item.rental_self_service && !!item.rental_open_end;

  const formatPropertyValue = (value: unknown) => {
    if (value === null || value === undefined) return '—';
    if (Array.isArray(value)) return value.join(', ');
    if (typeof value === 'object') return JSON.stringify(value);
    return String(value);
  };

  const bookingDialog = (
    <BookingDialog
      itemUuid={item.id}
      itemName={name}
      price={price}
      priceCurrency={price_currency || undefined}
      salesType={sales_type}
      rentalPeriod={item.rental_period}
      rentalOpenEnd={item.rental_open_end ?? false}
      preselectedStartDate={selectedStartDate}
      preselectedEndDate={selectedEndDate}
      controlledOpen={showBookingDialog}
      onControlledOpenChange={setShowBookingDialog}
      triggerLabel={actionLabel}
      disabled={bookingDisabled}
    />
  );

  return (
    <div className="container mx-auto max-w-4xl px-4 py-8">
      <div className="mb-4 flex items-start justify-between gap-2">
        {/* Back button with the item's category and status badges below it */}
        <div className="flex min-w-0 flex-col items-start gap-3">
          <BackButton />
          <div className="flex flex-wrap items-center gap-2">
            <Badge leftSection={createElement(getCategoryIcon(category), { size: 14 })}>
              {t(getCategoryTranslationKey(category))}
            </Badge>
            <Badge variant="light" color="gray">
              {conditionLabel}
            </Badge>
            {item.status !== undefined && item.status !== null && (
              <Badge color={getStatusMantineColor(item.status)}>
                {getStatusLabel(item.status) ? t(getStatusLabel(item.status)!) : ''}
              </Badge>
            )}
            {sales_type && (
              <Badge {...getSalesTypeBadgeProps(sales_type)}>
                {t(`item.salesType.badge.${sales_type}`)}
              </Badge>
            )}
            {item.rental_self_service && (
              <Tooltip
                multiline
                w={240}
                label={
                  <div>
                    <Text size="sm" fw={500}>
                      {t('item.instantRental')}
                    </Text>
                    <Text size="xs">{t('item.instantRentalTooltip')}</Text>
                  </div>
                }
              >
                <Badge color="yellow" className="cursor-default">
                  <Zap size={12} className="fill-current block" />
                </Badge>
              </Tooltip>
            )}
          </div>
        </div>
        <div className="flex flex-col items-end gap-2">
          <div className="flex items-center gap-2">
            {/* Favorites are per user, so the heart is only offered once signed in. */}
            {user && itemUuid && <FavoriteButton itemId={itemUuid} />}
            {user && itemUuid && (
              <AddToCollectionPopover
                itemId={itemUuid}
                iconOnly
                iconSize="lg"
                iconVariant="light"
              />
            )}
            <ShareButton url={shareUrl} title={name} text={description || undefined} />
            {/* Calendar subscription — any logged-in user, bookable items only */}
            {user && isRental && itemUuid && <CalendarSubscribeButton kind="item" id={itemUuid} />}
          </div>
          {/* Owner actions, below the item icons */}
          {isOwner && (
            <div className="flex items-center gap-2">
              <Tooltip label={t('common.edit')}>
                <ActionIcon
                  component={Link}
                  to={category === 'books' ? `/edit-book/${item.id}` : `/edit-item/${item.id}`}
                  variant="outline"
                  size="lg"
                  aria-label={t('common.edit')}
                >
                  <Edit3 size={16} />
                </ActionIcon>
              </Tooltip>
              <Tooltip label={t('common.delete')}>
                <ActionIcon
                  variant="filled"
                  color="red"
                  size="lg"
                  onClick={openDeleteConfirm}
                  aria-label={t('common.delete')}
                >
                  <Trash2 size={16} />
                </ActionIcon>
              </Tooltip>
            </div>
          )}
        </div>
      </div>

      {/* `grid-cols-1` (minmax(0, 1fr)) on mobile rather than the implicit `auto`
          track: an auto track grows to its content's min-content, so the weekly
          calendar's 700px inner width would widen the page past the screen
          instead of scrolling inside its own overflow container. */}
      <div className={cn('grid grid-cols-1 gap-8', hasImages && 'md:grid-cols-2')}>
        {hasImages && <ItemImageCarousel images={images} itemName={name} />}

        {/* Item details */}
        <div className="flex flex-col gap-6">
          <div className="space-y-3">
            <h1 className="text-3xl font-bold leading-tight">{name}</h1>

            <Text component="div" size="sm" c="dimmed" className="flex items-center gap-2">
              <Calendar size={16} />
              <span>
                {t('itemDetail.listedSince', {
                  time: formatDistanceToNow(new Date(created_at), { addSuffix: true }),
                })}
                {user && (
                  <>
                    {' '}
                    <OwnerLink userUuid={item.user} />
                  </>
                )}
              </span>
            </Text>

            {currentLocation && (
              <Text component="div" size="sm" c="dimmed" className="flex items-center gap-2">
                <MapPin size={16} />
                <span>
                  {t('itemDetail.location')}: {currentLocation}
                </span>
              </Text>
            )}

            {price && (
              <p className="text-2xl font-bold">
                {formatPrice(price, price_currency)}
                {isRental && (
                  <span className="ml-1 text-base font-normal">
                    {t(getRentalPeriodSuffixKey(item.rental_period))}
                  </span>
                )}
              </p>
            )}

            <ItemComments
              itemId={item.id}
              ownerId={item.user}
              averageRating={ratings.average_rating}
              ratingCount={ratings.rating_count}
              commentCount={ratings.comment_count}
            />
          </div>

          {/* Description, with the booking action on its right. */}
          {(hasDescription || showBookingAction) && (
            <div className="flex flex-wrap items-start justify-between gap-4">
              {hasDescription && (
                <Text c="dimmed" className="min-w-0 flex-1 basis-60">
                  {convertLineBreaks(description)}
                </Text>
              )}
              {showBookingAction && (
                <div className="ml-auto shrink-0">
                  {user ? (
                    bookingDialog
                  ) : (
                    <Tooltip label={t('auth.loginRequired')}>
                      <span className="inline-block">{bookingDialog}</span>
                    </Tooltip>
                  )}
                </div>
              )}
            </div>
          )}

          {properties.length > 0 && (
            <div className="space-y-2">
              <Text size="sm" fw={600} c="dimmed" tt="uppercase" className="tracking-wide">
                {t('itemDetail.properties')}
              </Text>
              <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
                {properties.map(([key, value]) => (
                  <div key={key} className="contents">
                    <dt className="font-medium capitalize text-[var(--mantine-color-dimmed)]">
                      {key}
                    </dt>
                    <dd className="break-words">{formatPropertyValue(value)}</dd>
                  </div>
                ))}
              </dl>
            </div>
          )}

          {/* Quick-rent QR code for the owner */}
          {isOwner && supportsQuickRent && (
            <div className="flex flex-wrap items-center gap-2 pt-2">
              <Tooltip label={t('quickRent.downloadPdfTooltip')} multiline w={240}>
                <Button
                  variant="outline"
                  leftSection={<QrCode size={16} />}
                  loading={downloadQuickRentPdf.isPending}
                  onClick={() =>
                    downloadQuickRentPdf.mutate({
                      itemId: item.id,
                      fileName: `quick-rent-${item.slug || item.id}.pdf`,
                    })
                  }
                >
                  {t('quickRent.downloadPdf')}
                </Button>
              </Tooltip>
            </div>
          )}

          {/* Collections this item appears in */}
          {user && itemCollections && itemCollections.length > 0 && (
            <div className="space-y-2">
              <Text component="div" size="sm" c="dimmed" className="flex items-center gap-2">
                <BookMarked size={16} />
                <span>{t('collections.appearsIn')}</span>
              </Text>
              <div className="flex flex-wrap gap-2">
                {itemCollections.map(col => (
                  <Link
                    key={col.id}
                    to={`/collections/${col.id}`}
                    onClick={e => e.stopPropagation()}
                  >
                    <Badge variant="light" color="gray" className="cursor-pointer">
                      {col.name}
                    </Badge>
                  </Link>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Rental calendar — only for rental items and logged-in users */}
      {isRental && !!user && (
        <div className="mt-10" id="booking" ref={rentalCalendarRef}>
          <RentalCalendar
            itemUuid={itemUuid}
            rentalPeriod={item.rental_period}
            onDateRangeSelect={handleDateRangeSelect}
            selectedStart={selectedStartDate}
            selectedEnd={selectedEndDate}
            onBookNow={handleBookNowFromCalendar}
          />
        </div>
      )}

      {/* Previous rentals — logged-in users can see who rented a rental
          item and for how long. Other items link to the full history. */}
      <div className="mt-10 flex flex-wrap items-start justify-between gap-4">
        {isRental && user ? (
          <div className="min-w-0 flex-1">
            <PreviousRentals itemId={item.id} />
          </div>
        ) : (
          <div>
            <Button
              component={Link}
              to={`/item/${item.id}/bookings`}
              variant="light"
              leftSection={<History size={16} />}
            >
              {t('itemBookings.viewHistory')}
            </Button>
          </div>
        )}
        {user && (
          <Button
            variant="outline"
            size="sm"
            className="ml-auto shrink-0"
            leftSection={<ChartBar size={16} />}
            onClick={() => setShowStats(true)}
          >
            {t('itemBookings.statsButton')}
          </Button>
        )}
      </div>

      {user && <BookingStatsDialog itemId={item.id} open={showStats} onOpenChange={setShowStats} />}
    </div>
  );
};

export default ItemDetail;
