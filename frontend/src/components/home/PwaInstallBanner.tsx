import { useLanguage } from '@/contexts/LanguageContext';
import { useIsMobile } from '@/hooks/use-mobile';
import { useInstallHint } from '@/hooks/useInstallHint';
import { useDismissPwaInstallPrompt, useProfile } from '@/hooks/useProfile';
import { Button, CloseButton, Group, Paper, Text } from '@mantine/core';
import { Download } from 'lucide-react';
import { useState } from 'react';

/**
 * Tells mobile visitors how to install Bubble as an app. Browsers that hand us
 * an install prompt (Chromium) get a button. Everyone else on a phone or tablet
 * gets instructions, because iOS and Firefox only install from their own menus.
 * Android visitors are also offered the APK if the deployment has one.
 *
 * Dismissing is permanent and account-wide: it's recorded on the profile
 * rather than just this device, so the prompt doesn't come back on a
 * reinstall or a different phone. The local `dismissed` state hides it
 * immediately rather than waiting on that round trip.
 */
export const PwaInstallBanner = () => {
  const { t } = useLanguage();
  const isMobile = useIsMobile();
  const { canInstall, installed, promptInstall, platform, instructionsKey, apkUrl } =
    useInstallHint();
  const { data: profile, isLoading: profileLoading } = useProfile();
  const dismissPrompt = useDismissPwaInstallPrompt();
  const [dismissed, setDismissed] = useState(false);

  // Wait for the profile before deciding — otherwise an already-dismissed
  // account would see the banner flash for the instant it takes to load.
  if (
    !(platform || (isMobile && canInstall)) ||
    installed ||
    dismissed ||
    profileLoading ||
    profile?.pwa_install_dismissed
  ) {
    return null;
  }

  const handleDismiss = () => {
    setDismissed(true);
    dismissPrompt.mutate();
  };

  return (
    <Paper withBorder radius="md" p="sm" mb="md">
      <Group gap="sm" wrap="nowrap" align="flex-start">
        <Download
          size={20}
          className="shrink-0"
          color="light-dark(var(--mantine-color-green-6), var(--mantine-color-green-4))"
          aria-hidden="true"
        />
        <div className="min-w-0 flex-1">
          <Text size="sm" fw={600}>
            {t('pwa.installBannerTitle')}
          </Text>
          <Text size="xs" c="dimmed">
            {t('pwa.installBannerMessage')}
          </Text>
          {!canInstall && (
            <Text size="xs" mt={4}>
              {t(instructionsKey)}
            </Text>
          )}
          {(canInstall || apkUrl) && (
            <Group gap="xs" mt="xs">
              {canInstall && (
                <Button size="xs" onClick={() => void promptInstall()}>
                  {t('pwa.install')}
                </Button>
              )}
              {apkUrl && (
                <Button size="xs" variant="default" component="a" href={apkUrl}>
                  {t('pwa.downloadApk')}
                </Button>
              )}
            </Group>
          )}
          {apkUrl && (
            <Text size="xs" c="dimmed" mt={4}>
              {t('pwa.downloadApkHint')}
            </Text>
          )}
        </div>
        <CloseButton
          className="shrink-0"
          aria-label={t('pwa.installBannerDismiss')}
          onClick={handleDismiss}
        />
      </Group>
    </Paper>
  );
};
