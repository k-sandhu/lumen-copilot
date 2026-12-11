/**
 * ScrollArea (#364) — the shared Radix scroll pane. By default it scrolls on
 * BOTH axes (wide tables such as the Documents list rely on horizontal scroll,
 * #776). A reading pane opts out of horizontal scroll with
 * `horizontal={false}`: Radix then sizes its content wrapper to the viewport
 * instead of `min-width: fit-content`, so one wide child can no longer stretch
 * the whole pane past a narrow (mobile) viewport and clip every sibling.
 */
import { describe, expect, it } from 'vitest';
import { render } from '@testing-library/react';
import { ScrollArea } from './ScrollArea';

function parts(container: HTMLElement) {
  const viewport = container.querySelector<HTMLElement>('[data-radix-scroll-area-viewport]');
  const content = container.querySelector<HTMLElement>('[data-radix-scroll-area-content]');
  if (!viewport || !content) throw new Error('Radix scroll-area parts not rendered');
  return { viewport, content };
}

describe('ScrollArea', () => {
  it('scrolls horizontally by default (wide tables keep their scroll)', () => {
    const { container } = render(
      <ScrollArea>
        <p>content</p>
      </ScrollArea>,
    );
    const { viewport } = parts(container);
    expect(viewport.style.overflowX).toBe('scroll');
    expect(viewport.style.overflowY).toBe('scroll');
  });

  it('with horizontal={false}, pins the content to the viewport width (#364)', () => {
    const { container } = render(
      <ScrollArea horizontal={false}>
        <p>content</p>
      </ScrollArea>,
    );
    const { viewport, content } = parts(container);
    // No horizontal scroll: the content wrapper is a plain block at the
    // viewport's width — it can no longer grow to fit its widest child.
    expect(viewport.style.overflowX).toBe('hidden');
    expect(viewport.style.overflowY).toBe('scroll');
    expect(content.style.minWidth).toBe('');
  });
});
