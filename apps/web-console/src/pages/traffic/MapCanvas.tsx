import { Maximize, Minus, Plus } from 'lucide-react';
import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type MouseEvent,
  type PointerEvent,
  type ReactNode,
} from 'react';
import { strings } from '../../i18n/strings';
import type { Layout } from '../../traffic/layout';
import type { Highlight } from '../../traffic/topology';
import { TrafficDiagram } from './TrafficDiagram';
import styles from './TrafficMap.module.css';

const t = strings.traffic;

export const MIN_ZOOM = 0.5;
export const MAX_ZOOM = 2.5;
/** The button and key steps; a wheel or pinch zoom can land between them. */
const STEPS = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2, 2.25, 2.5];
/** The drawing is never narrower than this at 100% (it scrolls sideways instead), as before zooming. */
const MIN_WIDTH = 900;
/** How far the pointer moves before a press becomes a drag (so a click on a node stays a click). */
const DRAG_SLOP = 4;
const ANNOUNCE_DELAY_MS = 300;

/** The scroll position that puts the gateway node, the middle of the map, at the vertical centre of the viewport. */
function topCentredOnGateway(layout: Layout, baseWidth: number, zoom: number, viewportHeight: number): number {
  const unit = (baseWidth / layout.width) * zoom;
  return Math.max(0, (layout.gateway.y + layout.gateway.h / 2) * unit - viewportHeight / 2);
}

const clampZoom = (zoom: number) => Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, Math.round(zoom * 100) / 100));
const stepUp = (zoom: number) => STEPS.find((s) => s > zoom + 0.001) ?? MAX_ZOOM;
const stepDown = (zoom: number) => [...STEPS].reverse().find((s) => s < zoom - 0.001) ?? MIN_ZOOM;

/** Where the zoom should stay put: a point of the viewport and the fraction of the drawing under it. */
interface Anchor {
  px: number;
  py: number;
  u: number;
  v: number;
}

interface Box {
  /** The viewport's width without a vertical scroll bar: the room the drawing has at 100%. */
  width: number;
  /** The height of the horizontal scroll bar, when there is one (0 with overlay scroll bars). */
  scrollbar: number;
}

interface Drag {
  pointerId: number;
  x: number;
  y: number;
  left: number;
  top: number;
  moved: boolean;
}

/**
 * The traffic map on a dotted canvas that zooms (50–250 %) and pans. Zoom resizes the vector drawing
 * itself, so text and lines stay crisp; panning is the viewport's own scrolling, so the arrow keys,
 * scroll bars and focus (a tabbed-to node scrolls into view) work as on any scroll area, and nothing
 * traps the keyboard. Dragging pans too. Ctrl + wheel and pinch zoom around the pointer; a plain
 * wheel still scrolls the page.
 */
export function MapCanvas({ layout, highlight }: { layout: Layout; highlight?: Highlight | null }) {
  const viewport = useRef<HTMLDivElement>(null);
  const anchor = useRef<Anchor | null>(null);
  const drag = useRef<Drag | null>(null);
  const swallowClick = useRef(false);
  const [zoom, setZoom] = useState(1);
  const [box, setBox] = useState<Box | null>(null);
  const [dragging, setDragging] = useState(false);
  const centred = useRef(false);
  const recentre = useRef(false);
  const [announced, setAnnounced] = useState(() => t.zoom.level(100));
  const hintId = useId();
  const percent = Math.round(zoom * 100);

  // The size of the drawing at 100%: the viewport's width, within MIN_WIDTH and the layout's own width.
  const baseWidth = box ? Math.max(MIN_WIDTH, Math.min(box.width, layout.width)) : 0;
  const baseHeight = (baseWidth * layout.height) / layout.width;
  const size = box ? { width: baseWidth * zoom, height: baseHeight * zoom } : undefined;
  const pannable = box !== null && size !== undefined && (size.width > box.width + 0.5 || zoom > 1);

  // Measure the viewport (the observer also reports once when it starts).
  useEffect(() => {
    const el = viewport.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      if (el.offsetWidth === 0) return; // hidden (phones get the list view)
      const next = { width: el.offsetWidth, scrollbar: el.offsetHeight - el.clientHeight };
      setBox((prev) => (prev && prev.width === next.width && prev.scrollbar === next.scrollbar ? prev : next));
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  // A drawing taller than the viewport (many upstreams) starts scrolled to the gateway, the middle of the map,
  // not to its empty top corner. Once, when the viewport is first measured.
  useLayoutEffect(() => {
    const el = viewport.current;
    if (!el || !box || centred.current) return;
    centred.current = true;
    el.scrollTop = topCentredOnGateway(layout, baseWidth, 1, el.clientHeight);
  }, [box, layout, baseWidth]);

  // After a zoom, scroll so the anchored point of the drawing is back under the pointer (or centre).
  useLayoutEffect(() => {
    const el = viewport.current;
    const at = anchor.current;
    anchor.current = null;
    if (el && recentre.current) {
      recentre.current = false;
      el.scrollLeft = 0;
      el.scrollTop = topCentredOnGateway(layout, baseWidth, zoom, el.clientHeight);
    }
    const svg = el?.querySelector('svg');
    if (!el || !at || !svg) return;
    const view = el.getBoundingClientRect();
    const drawing = svg.getBoundingClientRect();
    el.scrollLeft += drawing.left - view.left + at.u * drawing.width - at.px;
    el.scrollTop += drawing.top - view.top + at.v * drawing.height - at.py;
  }, [zoom, layout, baseWidth]);

  // Announce the level politely once it settles, not on every wheel tick.
  useEffect(() => {
    const timer = setTimeout(() => setAnnounced(t.zoom.level(percent)), ANNOUNCE_DELAY_MS);
    return () => clearTimeout(timer);
  }, [percent]);

  /** Zooms to `next(current)`, keeping the drawing point under (clientX, clientY), or the centre, still. */
  const zoomWith = useCallback((next: (current: number) => number, clientX?: number, clientY?: number) => {
    const el = viewport.current;
    const svg = el?.querySelector('svg');
    if (el && svg) {
      const view = el.getBoundingClientRect();
      const drawing = svg.getBoundingClientRect();
      const px = clientX === undefined ? el.clientWidth / 2 : clientX - view.left;
      const py = clientY === undefined ? el.clientHeight / 2 : clientY - view.top;
      if (drawing.width > 0 && drawing.height > 0) {
        anchor.current = {
          px,
          py,
          u: (view.left + px - drawing.left) / drawing.width,
          v: (view.top + py - drawing.top) / drawing.height,
        };
      }
    }
    setZoom((current) => clampZoom(next(current)));
  }, []);

  const zoomIn = () => zoomWith(stepUp);
  const zoomOut = () => zoomWith(stepDown);
  const reset = () => {
    anchor.current = null;
    const el = viewport.current;
    if (zoom === 1) {
      // Already at 100%: setZoom(1) would change nothing, so no render would come to act on a pending
      // re-centre (and a flag left set would jump the map at the next layout change). Re-centre now.
      if (el) {
        el.scrollLeft = 0;
        el.scrollTop = topCentredOnGateway(layout, baseWidth, 1, el.clientHeight);
      }
      return;
    }
    recentre.current = true;
    setZoom(1);
  };

  // Ctrl + wheel (a trackpad pinch arrives as one too) zooms; it needs a non-passive listener to stop
  // the browser zooming the page. Safari reports a pinch as gesture events instead.
  useEffect(() => {
    const el = viewport.current;
    if (!el) return;
    const onWheel = (event: WheelEvent) => {
      if (!event.ctrlKey) return;
      event.preventDefault();
      const delta = Math.max(-25, Math.min(25, event.deltaMode === 1 ? event.deltaY * 16 : event.deltaY));
      zoomWith((current) => current * Math.exp(-delta * 0.01), event.clientX, event.clientY);
    };
    let gestureStart = 1;
    type Gesture = Event & { scale: number; clientX: number; clientY: number };
    const onGestureStart = (event: Event) => {
      event.preventDefault();
      gestureStart = Number(el.dataset.zoom ?? 1);
    };
    const onGestureChange = (event: Event) => {
      event.preventDefault();
      const { scale, clientX, clientY } = event as Gesture;
      zoomWith(() => gestureStart * scale, clientX, clientY);
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    el.addEventListener('gesturestart', onGestureStart);
    el.addEventListener('gesturechange', onGestureChange);
    return () => {
      el.removeEventListener('wheel', onWheel);
      el.removeEventListener('gesturestart', onGestureStart);
      el.removeEventListener('gesturechange', onGestureChange);
    };
  }, [zoomWith]);

  // + / - / 0 while focus is anywhere on the map or its controls. Browser zoom (Ctrl/Cmd +) is left alone.
  const onKeyDown = (event: KeyboardEvent) => {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    const action = { '+': zoomIn, '=': zoomIn, '-': zoomOut, _: zoomOut, '0': reset }[event.key];
    if (!action) return;
    event.preventDefault();
    action();
  };

  // Drag to pan (mouse and pen; touch pans natively). Capture starts only once the press is a drag.
  const onPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    swallowClick.current = false;
    if (!pannable || event.button !== 0 || event.pointerType === 'touch') return;
    const el = event.currentTarget;
    drag.current = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, left: el.scrollLeft, top: el.scrollTop, moved: false };
  };
  const onPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.pointerId !== event.pointerId) return;
    const dx = event.clientX - d.x;
    const dy = event.clientY - d.y;
    if (!d.moved) {
      if (Math.hypot(dx, dy) < DRAG_SLOP) return;
      d.moved = true;
      event.currentTarget.setPointerCapture(event.pointerId);
      setDragging(true);
    }
    event.currentTarget.scrollLeft = d.left - dx;
    event.currentTarget.scrollTop = d.top - dy;
  };
  const endDrag = (event: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.pointerId !== event.pointerId) return;
    drag.current = null;
    if (d.moved) {
      swallowClick.current = true; // the click that ends a drag must not open the node under it
      setDragging(false);
    }
  };
  const onClickCapture = (event: MouseEvent) => {
    if (!swallowClick.current) return;
    swallowClick.current = false;
    event.preventDefault();
    event.stopPropagation();
  };

  const style = box
    ? ({
        // The drawing's height at 100%, the strip for the zoom controls, and a horizontal scroll bar if any;
        // never taller than --map-max-height, so a map with many upstreams scrolls inside its card.
        height: `min(calc(${baseHeight + box.scrollbar}px + var(--controls-room)), var(--map-max-height))`,
        '--zoom': zoom,
        '--scrollbar': `${box.scrollbar}px`,
      } as CSSProperties)
    : undefined;

  return (
    // The keys only add shortcuts while focus is in the region or on the zoom buttons.
    <div className={styles.canvas} onKeyDown={onKeyDown}>
      <div
        ref={viewport}
        className={`${styles.scroller} ${pannable ? styles.pannable : ''} ${dragging ? styles.dragging : ''}`}
        style={style}
        data-zoom={zoom}
        role="region"
        aria-label={t.region}
        aria-describedby={hintId}
        tabIndex={0}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onClickCapture={onClickCapture}
        onDragStart={(event) => event.preventDefault()}
      >
        <TrafficDiagram layout={layout} size={size} highlight={highlight} />
      </div>
      <p id={hintId} className="visually-hidden">
        {t.zoom.hint}
      </p>
      <div className={styles.zoomControls} role="group" aria-label={t.zoom.group}>
        <ZoomButton label={t.zoom.out} disabled={zoom <= MIN_ZOOM} onPress={zoomOut}>
          <Minus aria-hidden="true" />
        </ZoomButton>
        <span className={styles.zoomLevel} aria-hidden="true">
          {percent}%
        </span>
        <ZoomButton label={t.zoom.in} disabled={zoom >= MAX_ZOOM} onPress={zoomIn}>
          <Plus aria-hidden="true" />
        </ZoomButton>
        <ZoomButton label={t.zoom.reset} disabled={zoom === 1} onPress={reset}>
          <Maximize aria-hidden="true" />
        </ZoomButton>
        <span role="status" className="visually-hidden">
          {announced}
        </span>
      </div>
    </div>
  );
}

/**
 * At a limit the button stays focusable and says it is unavailable (aria-disabled) instead of being
 * disabled, so focus is never dropped from under a keyboard user who just pressed it.
 */
function ZoomButton({
  label,
  disabled,
  onPress,
  children,
}: {
  label: string;
  disabled: boolean;
  onPress: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      className={styles.zoomButton}
      aria-label={label}
      title={label}
      aria-disabled={disabled || undefined}
      onClick={() => {
        if (!disabled) onPress();
      }}
    >
      {children}
    </button>
  );
}
