export type MobilePlatform = 'android' | 'ios';

/** The phone/tablet OS this browser runs on, or null on anything else. */
export function getMobilePlatform(): MobilePlatform | null {
  const { userAgent, maxTouchPoints } = navigator;
  if (/android/i.test(userAgent)) return 'android';
  if (/iphone|ipad|ipod/i.test(userAgent)) return 'ios';
  // iPadOS asks for desktop sites by default and then claims to be a Mac; no
  // real Mac has a touch screen.
  if (/macintosh/i.test(userAgent) && maxTouchPoints > 1) return 'ios';
  return null;
}
