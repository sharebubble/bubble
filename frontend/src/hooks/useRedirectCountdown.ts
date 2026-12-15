import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';

/**
 * Navigates to `to` (replacing the current history entry) once `durationMs` has
 * passed since `startedAt`, and returns the whole seconds left for a countdown.
 *
 * The deadline is an absolute timestamp, so a page that was backgrounded (where
 * timers are paused or throttled) or reloaded after the deadline redirects right
 * away instead of starting over. Pass `startedAt = undefined` to disable it.
 */
export const useRedirectCountdown = (
  startedAt: number | undefined,
  durationMs: number,
  to: string,
): number | null => {
  const navigate = useNavigate();
  const [now, setNow] = useState(() => Date.now());
  const deadline = startedAt === undefined ? undefined : startedAt + durationMs;

  useEffect(() => {
    if (deadline === undefined) return;

    const tick = () => {
      const current = Date.now();
      if (current >= deadline) {
        navigate(to, { replace: true });
      } else {
        setNow(current);
      }
    };

    tick();
    const interval = window.setInterval(tick, 250);
    // Timers do not run while the app is in the background: check again as
    // soon as it becomes visible.
    document.addEventListener('visibilitychange', tick);
    window.addEventListener('pageshow', tick);
    return () => {
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', tick);
      window.removeEventListener('pageshow', tick);
    };
  }, [deadline, navigate, to]);

  if (deadline === undefined) return null;
  const remainingMs = Math.min(durationMs, Math.max(0, deadline - now));
  return Math.ceil(remainingMs / 1000);
};
