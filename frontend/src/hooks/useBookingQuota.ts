import { bookingsQuotaRetrieve } from '@/services/django';
import { useQuery } from '@tanstack/react-query';

/**
 * The item's booking rules and how much of its booking limit the current user
 * has used in the period containing `at` (default: now).
 */
export const useBookingQuota = (itemId?: string, at?: string, enabled = true) => {
  return useQuery({
    queryKey: ['bookings', 'quota', itemId, at ?? null],
    queryFn: async () => {
      const response = await bookingsQuotaRetrieve({
        query: { item: itemId!, ...(at ? { at } : {}) },
      });
      return response.data;
    },
    enabled: !!itemId && enabled,
    staleTime: 30_000,
  });
};
