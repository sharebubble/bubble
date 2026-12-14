import { useLanguage } from '@/contexts/LanguageContext';
import { Anchor, Text } from '@mantine/core';
import { type ReactNode, useEffect, useRef, useState } from 'react';

interface ExpandableTextProps {
  children: ReactNode;
  /** Collapsed height in pixels. */
  collapsedHeight?: number;
}

/**
 * Long text clamped to `collapsedHeight` with a fade-out at the bottom.
 * Clicking the faded text or the "Read more" link reveals everything.
 * Short text renders unchanged, without any toggle.
 */
export const ExpandableText = ({ children, collapsedHeight = 160 }: ExpandableTextProps) => {
  const { t } = useLanguage();
  const ref = useRef<HTMLDivElement | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflowing, setOverflowing] = useState(false);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    // Leave some slack so text that only just exceeds the limit isn't clamped
    // for the sake of a line or two.
    const measure = () => setOverflowing(el.scrollHeight > collapsedHeight + 48);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [children, collapsedHeight]);

  const collapsed = overflowing && !expanded;

  return (
    <div>
      <Text
        component="div"
        c="dimmed"
        ref={ref}
        onClick={collapsed ? () => setExpanded(true) : undefined}
        style={{
          overflow: 'hidden',
          maxHeight: collapsed ? collapsedHeight : undefined,
          cursor: collapsed ? 'pointer' : undefined,
          maskImage: collapsed
            ? 'linear-gradient(to bottom, #000 55%, transparent 100%)'
            : undefined,
          WebkitMaskImage: collapsed
            ? 'linear-gradient(to bottom, #000 55%, transparent 100%)'
            : undefined,
        }}
      >
        {children}
      </Text>
      {overflowing && (
        <Anchor
          component="button"
          type="button"
          size="sm"
          fw={600}
          mt={4}
          aria-expanded={expanded}
          onClick={() => setExpanded(v => !v)}
        >
          {expanded ? t('itemDetail.readLess') : t('itemDetail.readMore')}
        </Anchor>
      )}
    </div>
  );
};
