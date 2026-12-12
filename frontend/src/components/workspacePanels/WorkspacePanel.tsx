import {
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentPropsWithoutRef,
  type CSSProperties,
  type KeyboardEvent,
  type PointerEvent,
  type ReactNode,
} from 'react';
import { Icon } from '@/ui/Icon';
import { usePanelOptions } from './WorkspacePanelPreferences';
import './workspacePanels.css';

type Axis = 'width' | 'height';
type Size = Record<Axis, number>;

interface Geometry {
  width: { min: number; max: number; actual: number };
  height: { min: number; max: number; actual: number };
}

interface Options extends Omit<ComponentPropsWithoutRef<'section'>, 'children' | 'style'> {
  workspace: string;
  panel: string;
  label: string;
  className?: string;
  as?: 'div' | 'aside' | 'section';
  initialWidth?: number;
  initialHeight?: number;
  maxWideWidth?: number;
  clampParentHeight?: boolean;
  widthEdge?: 'start' | 'end';
  toolbar?: ReactNode;
  reveal?: boolean;
  canHide?: boolean;
  onVisibilityChange?: (hidden: boolean) => void;
  children: ReactNode;
}

interface Drag {
  handle: HTMLDivElement;
  axis: Axis;
  pointer: number;
  at: number;
  size: number;
  next: number;
  min: number;
  max: number;
  sign: number;
  identity: string;
  frame: number | null;
}

const STEP = 16;
const MIN_WIDTH = 168;
const MIN_HEIGHT = 120;

function clamp(value: number, { min, max }: { min: number; max: number }) {
  return Math.round(Math.max(min, Math.min(value, max)));
}

function pixels(value: string) {
  return Number.parseFloat(value) || 0;
}

function property(axis: Axis) {
  return `--lc-panel-${axis}`;
}

function release(drag: Drag) {
  if (drag.frame !== null) window.cancelAnimationFrame(drag.frame);
  if (drag.handle.hasPointerCapture?.(drag.pointer))
    drag.handle.releasePointerCapture(drag.pointer);
}

export function WorkspacePanel({
  workspace,
  panel,
  label,
  children,
  className,
  as: Element = 'section',
  initialWidth,
  initialHeight,
  maxWideWidth = 1,
  clampParentHeight = false,
  widthEdge = 'end',
  toolbar,
  reveal = false,
  canHide = true,
  onVisibilityChange,
  ...attributes
}: Options) {
  const id = useId();
  const root = useRef<HTMLElement | null>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const drag = useRef<Drag | null>(null);
  const { options, commit, identity, sizeClass } = usePanelOptions(workspace, panel);

  const [geometry, setGeometry] = useState<Geometry>(() => ({
    width: { min: MIN_WIDTH, max: 1200, actual: initialWidth ?? 360 },
    height: { min: MIN_HEIGHT, max: 800, actual: initialHeight ?? 360 },
  }));
  const [closedAfterReveal, setClosedAfterReveal] = useState(false);
  const hidden = canHide && options.hidden === true && (!reveal || closedAfterReveal);
  useLayoutEffect(() => onVisibilityChange?.(hidden), [hidden, onVisibilityChange]);

  useLayoutEffect(() => {
    const node = root.current;
    const parent = node?.parentElement;
    if (!node || !parent) return;
    const update = () => {
      if (drag.current) return;
      const box = parent.getBoundingClientRect();
      const shape = node.getBoundingClientRect();
      const style = getComputedStyle(parent);
      const insetWidth = pixels(style.paddingLeft) + pixels(style.paddingRight);
      const insetHeight = pixels(style.paddingTop) + pixels(style.paddingBottom);
      const parentWidth = parent.clientWidth || box.width || window.innerWidth;
      const viewportHeight = Math.max(1, window.innerHeight - 72);
      const parentHeight = parent.clientHeight || box.height || viewportHeight;
      const availableWidth = Math.max(1, Math.min(parentWidth - insetWidth, window.innerWidth));
      const maxWidth = Math.max(
        1,
        Math.floor(availableWidth * (sizeClass === 'wide' ? maxWideWidth : 1)),
      );
      const maxHeight = Math.max(
        1,
        Math.floor(
          clampParentHeight ? Math.min(parentHeight - insetHeight, viewportHeight) : viewportHeight,
        ),
      );
      const next = {
        width: {
          min: Math.min(MIN_WIDTH, maxWidth),
          max: Math.max(1, maxWidth),
          actual: Math.round((!hidden && shape.width) || initialWidth || 360),
        },
        height: {
          min: Math.min(MIN_HEIGHT, maxHeight),
          max: Math.max(1, maxHeight),
          actual: Math.round((!hidden && shape.height) || initialHeight || 360),
        },
      };
      setGeometry((current) =>
        current.width.max === next.width.max &&
        current.width.actual === next.width.actual &&
        current.height.max === next.height.max &&
        current.height.actual === next.height.actual
          ? current
          : next,
      );
    };
    update();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(update);
    observer?.observe(parent);
    observer?.observe(node);
    window.addEventListener('resize', update);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', update);
    };
  }, [clampParentHeight, hidden, initialHeight, initialWidth, maxWideWidth, sizeClass]);

  useLayoutEffect(
    () => () => {
      const active = drag.current;
      if (active) {
        drag.current = null;
        release(active);
      }
    },
    [identity],
  );

  const sizes: Size = {
    width: clamp(options.width ?? geometry.width.actual, geometry.width),
    height: clamp(options.height ?? geometry.height.actual, geometry.height),
  };

  const explicitWidth = options.width === undefined ? undefined : sizes.width;
  const explicitHeight = options.height === undefined ? undefined : sizes.height;
  useLayoutEffect(() => {
    const node = root.current;
    if (!node) return;
    if (explicitWidth === undefined) node.style.removeProperty(property('width'));
    else node.style.setProperty(property('width'), `${explicitWidth}px`);
    if (explicitHeight === undefined) node.style.removeProperty(property('height'));
    else node.style.setProperty(property('height'), `${explicitHeight}px`);
  }, [explicitHeight, explicitWidth, identity]);

  function setHidden(next: boolean) {
    if (next && reveal) setClosedAfterReveal(true);
    commit({ ...options, hidden: next });
    toggle.current?.focus();
  }

  function sign(axis: Axis) {
    if (axis === 'height') return 1;
    const node = root.current;
    const direction = (node && getComputedStyle(node).direction) || document.documentElement.dir;
    return (widthEdge === 'start' ? -1 : 1) * (direction === 'rtl' ? -1 : 1);
  }

  function stop(commitSize: boolean) {
    const active = drag.current;
    if (!active) return;
    drag.current = null;
    release(active);
    const node = root.current;
    if (options[active.axis] !== undefined)
      node?.style.setProperty(property(active.axis), `${sizes[active.axis]}px`);
    else node?.style.removeProperty(property(active.axis));
    active.handle.setAttribute('aria-valuenow', String(sizes[active.axis]));
    if (commitSize && active.identity === identity)
      commit({ ...options, [active.axis]: active.next });
  }

  function keyDown(axis: Axis, event: KeyboardEvent<HTMLDivElement>) {
    if (event.key === 'Escape' && drag.current) {
      event.preventDefault();
      stop(false);
      return;
    }
    if (event.key === 'Enter') {
      event.preventDefault();
      stop(false);
      if (canHide) setHidden(true);
      return;
    }

    const low = axis === 'width' ? 'ArrowLeft' : 'ArrowUp';
    const high = axis === 'width' ? 'ArrowRight' : 'ArrowDown';
    let next: number;
    if (event.key === 'Home') next = geometry[axis].min;
    else if (event.key === 'End') next = geometry[axis].max;
    else if (event.key === low || event.key === high) {
      const step = event.shiftKey ? STEP * 4 : STEP;
      next = sizes[axis] + step * sign(axis) * (event.key === high ? 1 : -1);
    } else return;
    event.preventDefault();
    commit({ ...options, [axis]: clamp(next, geometry[axis]) });
  }

  function pointerDown(axis: Axis, event: PointerEvent<HTMLDivElement>) {
    if (event.button !== 0 || drag.current) return;
    event.preventDefault();
    const handle = event.currentTarget;
    handle.focus();
    handle.setPointerCapture?.(event.pointerId);
    drag.current = {
      handle,
      axis,
      pointer: event.pointerId,
      at: axis === 'width' ? event.clientX : event.clientY,
      size: sizes[axis],
      next: sizes[axis],
      min: geometry[axis].min,
      max: geometry[axis].max,
      sign: sign(axis),
      identity,
      frame: null,
    };
  }

  function pointerMove(event: PointerEvent<HTMLDivElement>) {
    const active = drag.current;
    if (!active || active.pointer !== event.pointerId) return;
    const point = active.axis === 'width' ? event.clientX : event.clientY;
    active.next = clamp(active.size + (point - active.at) * active.sign, active);
    if (active.frame !== null) return;
    active.frame = window.requestAnimationFrame(() => {
      active.frame = null;
      root.current?.style.setProperty(property(active.axis), `${active.next}px`);
      active.handle.setAttribute('aria-valuenow', String(active.next));
    });
  }

  function separator(axis: Axis) {
    return (
      <div
        key={axis}
        role="separator"
        tabIndex={0}
        aria-orientation={axis === 'width' ? 'vertical' : 'horizontal'}
        aria-label={`Resize ${label} ${axis}`}
        title={`Resize ${label} ${axis}`}
        aria-controls={id}
        aria-valuemin={geometry[axis].min}
        aria-valuemax={geometry[axis].max}
        aria-valuenow={sizes[axis]}
        className={`lc-workspace-panel__handle lc-workspace-panel__handle--${axis}`}
        onKeyDown={(event) => keyDown(axis, event)}
        onPointerDown={(event) => pointerDown(axis, event)}
        onPointerMove={pointerMove}
        onPointerUp={(event) => {
          if (drag.current?.pointer === event.pointerId) stop(true);
        }}
        onPointerCancel={(event) => {
          if (drag.current?.pointer === event.pointerId) stop(false);
        }}
        onLostPointerCapture={(event) => {
          if (drag.current?.pointer === event.pointerId) stop(false);
        }}
      />
    );
  }

  const style: CSSProperties = {
    ...(initialWidth === undefined ? {} : { '--lc-panel-default-width': `${initialWidth}px` }),
    ...(initialHeight === undefined ? {} : { '--lc-panel-default-height': `${initialHeight}px` }),
    '--lc-panel-limit-width': `${geometry.width.max}px`,
    '--lc-panel-limit-height': `${geometry.height.max}px`,
  } as CSSProperties;

  return (
    <Element
      {...attributes}
      ref={(node) => {
        root.current = node;
      }}
      className={['lc-workspace-panel', className].filter(Boolean).join(' ')}
      style={style}
      data-panel={panel}
      data-panel-hidden={hidden}
      data-width-edge={widthEdge}
    >
      <div className="lc-workspace-panel__tools">
        <button
          type="button"
          ref={toggle}
          disabled={!canHide}
          title={`${hidden ? 'Show' : 'Hide'} ${label}`}
          aria-label={`${hidden ? 'Show' : 'Hide'} ${label}`}
          aria-expanded={!hidden}
          aria-controls={id}
          onClick={() => setHidden(!hidden)}
        >
          <Icon name={hidden ? 'plus' : 'minus'} />
          {hidden && <span>{`Show ${label}`}</span>}
        </button>
        {!hidden && (
          <button
            type="button"
            title={`Reset ${label} layout`}
            aria-label={`Reset ${label} layout`}
            onClick={() => {
              stop(false);
              commit({});
            }}
          >
            <Icon name="sliders" />
          </button>
        )}
        {toolbar}
      </div>
      <div id={id} className="lc-workspace-panel__body" hidden={hidden}>
        {children}
      </div>
      {!hidden && [separator('width'), separator('height')]}
    </Element>
  );
}
