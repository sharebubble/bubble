import { useInstallPrompt } from '@/hooks/useInstallPrompt';
import { getMobilePlatform } from '@/lib/platform';

/**
 * How this visitor can get Bubble onto their device: the browser's own install
 * prompt when there is one, otherwise instructions for their platform, plus the
 * APK download on Android where the deployment offers one.
 */
export function useInstallHint() {
  const installPrompt = useInstallPrompt();
  const platform = getMobilePlatform();

  const instructionsKey: 'pwa.installIosInstructions' | 'pwa.installManualInstructions' =
    platform === 'ios' ? 'pwa.installIosInstructions' : 'pwa.installManualInstructions';

  return {
    ...installPrompt,
    platform,
    instructionsKey,
    apkUrl: platform === 'android' ? window._env_?.ANDROID_APK_URL || null : null,
  };
}
