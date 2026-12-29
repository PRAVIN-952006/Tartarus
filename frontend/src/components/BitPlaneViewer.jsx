import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowLeftRight,
  Check,
  ChevronLeft,
  ChevronRight,
  Columns2,
  Download,
  Grid2x2,
  Maximize2,
  RotateCcw,
  X,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import {
  CHANNEL_GROUPS,
  buildPlaneCatalog,
  downloadPlaneImage,
  renderSamplePlaneDataUrl,
} from './bitPlaneHelpers';

const MIN_ZOOM = 0.5;
const MAX_ZOOM = 8;
const ZOOM_STEP = 1.25;

const FILTER_OPTIONS = [
  { id: 'all', label: 'All (37)' },
  { id: 'r', label: 'Red (8)' },
  { id: 'g', label: 'Green (8)' },
  { id: 'b', label: 'Blue (8)' },
  { id: 'a', label: 'Alpha (8)' },
  { id: 'remap', label: 'Remaps (5)' },
];

function clampZoom(value) {
  return Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, Math.round(value * 100) / 100));
}

function getPlaneSrc(plane, preferFull = false) {
  if (!plane) return '';
  const remote = preferFull ? plane.fullSrc || plane.previewSrc : plane.previewSrc || plane.fullSrc;
  if (remote) return remote;
  return renderSamplePlaneDataUrl(plane.key);
}

function PlaneTile({
  plane,
  compareSlot,
  compareMode,
  pixelated,
  onSelect,
  onDownload,
}) {
  const cardRef = useRef(null);
  const [inView, setInView] = useState(() => typeof IntersectionObserver === 'undefined');
  const [loaded, setLoaded] = useState(false);
  const [useFallback, setUseFallback] = useState(false);

  useEffect(() => {
    if (inView) return undefined;
    const node = cardRef.current;
    if (!node || typeof IntersectionObserver === 'undefined') return undefined;

    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setInView(true);
          observer.disconnect();
        }
      },
      { rootMargin: '180px' },
    );

    observer.observe(node);
    return () => observer.disconnect();
  }, [inView]);

  const imgSrc = useMemo(() => {
    if (!inView) return '';
    return useFallback ? renderSamplePlaneDataUrl(plane.key) : getPlaneSrc(plane, false);
  }, [inView, plane, useFallback]);

  const isSelected = Boolean(compareSlot);

  return (
    <div
      ref={cardRef}
      className={`group relative flex flex-col overflow-hidden rounded-xl border transition-colors ${
        isSelected
          ? 'border-crimson bg-blossom/25 ring-2 ring-crimson/40'
          : 'border-line bg-paper-raised hover:border-ink/40'
      }`}
    >
      <button
        type="button"
        onClick={(e) => onSelect(plane, e.currentTarget)}
        aria-label={
          compareMode
            ? `${isSelected ? `Deselect ${plane.title} (Slot ${compareSlot})` : `Select ${plane.title} to compare`}`
            : `Inspect ${plane.title}`
        }
        aria-pressed={compareMode ? isSelected : undefined}
        className="flex flex-1 flex-col text-left focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-crimson"
      >
        <div className="relative aspect-[7/5] w-full overflow-hidden bg-paper-high">
          {inView && imgSrc ? (
            <img
              src={imgSrc}
              alt={plane.title}
              loading="lazy"
              decoding="async"
              onLoad={() => setLoaded(true)}
              onError={() => {
                if (!useFallback) setUseFallback(true);
                setLoaded(true);
              }}
              style={{ imageRendering: pixelated ? 'pixelated' : 'auto' }}
              className={`h-full w-full object-contain transition-opacity duration-200 ${
                loaded ? 'opacity-100' : 'opacity-0'
              }`}
            />
          ) : (
            <div className="h-full w-full animate-pulse bg-paper-high" aria-hidden="true" />
          )}

          {compareSlot && (
            <span className="absolute top-1.5 left-1.5 inline-flex items-center gap-1 rounded-md bg-crimson px-1.5 py-0.5 font-mono text-[11px] font-bold text-paper shadow-sm">
              <Check className="h-3 w-3" aria-hidden="true" />
              {compareSlot}
            </span>
          )}

          {plane.bitTag && !compareSlot && (
            <span className="absolute top-1.5 left-1.5 rounded bg-paper/90 px-1.5 py-0.5 font-mono text-[10px] font-semibold tracking-wide text-ink backdrop-blur-xs">
              {plane.bitTag}
            </span>
          )}
        </div>

        <div className="flex items-center justify-between gap-1 px-2.5 py-2 pr-9">
          <div className="min-w-0">
            <p className="truncate font-mono text-xs font-semibold text-ink">{plane.label}</p>
            <p className="truncate text-[11px] text-ink-muted">
              {plane.onesRatio !== null
                ? `${Math.round(plane.onesRatio * 100)}% white`
                : plane.bit !== null
                  ? `Bit ${plane.bit}`
                  : plane.subtitle}
            </p>
          </div>
        </div>
      </button>

      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          onDownload(plane);
        }}
        title={`Download ${plane.title}`}
        aria-label={`Download ${plane.title}`}
        className="absolute right-1.5 bottom-1.5 inline-flex h-7 w-7 cursor-pointer items-center justify-center rounded-lg border border-transparent text-ink-muted transition-colors hover:border-line hover:bg-paper-high hover:text-ink focus-visible:outline-2 focus-visible:outline-crimson"
      >
        <Download className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
    </div>
  );
}

function CompareViewport({
  slot,
  plane,
  zoom,
  pan,
  pixelated,
  onPanStart,
  onPanMove,
  onPanEnd,
  onWheelZoom,
  onDoubleClickZoom,
  onInspect,
  onDownload,
  onRemove,
}) {
  const stageRef = useRef(null);
  const src = useMemo(() => (plane ? getPlaneSrc(plane, true) : ''), [plane]);

  useEffect(() => {
    const node = stageRef.current;
    if (!node || !plane) return undefined;
    const handleWheel = (e) => {
      e.preventDefault();
      onWheelZoom(e.deltaY);
    };
    node.addEventListener('wheel', handleWheel, { passive: false });
    return () => node.removeEventListener('wheel', handleWheel);
  }, [onWheelZoom, plane]);

  if (!plane) {
    return (
      <div className="flex min-h-[220px] flex-col items-center justify-center rounded-xl border border-dashed border-line bg-paper p-6 text-center sm:min-h-[280px]">
        <span className="mb-2 inline-flex h-7 w-7 items-center justify-center rounded-full bg-paper-high font-mono text-xs font-bold text-ink-muted">
          {slot}
        </span>
        <p className="text-sm font-medium text-ink">Select Plane {slot}</p>
        <p className="mt-1 max-w-xs text-xs text-ink-muted">
          Click any bit plane or colour remap below to place it in slot {slot}.
        </p>
      </div>
    );
  }

  return (
    <div className="flex flex-col overflow-hidden rounded-xl border border-line bg-paper-raised">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-paper-high/60 px-3 py-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded bg-crimson font-mono text-[11px] font-bold text-paper">
            {slot}
          </span>
          <div className="min-w-0">
            <p className="truncate font-mono text-xs font-semibold text-ink">{plane.title}</p>
            {plane.entropyBits !== null && (
              <p className="font-mono text-[11px] text-ink-muted">
                H = {plane.entropyBits.toFixed(3)} bits
              </p>
            )}
          </div>
        </div>

        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => onInspect(plane)}
            title={`Open ${plane.title} in lightbox`}
            aria-label={`Open ${plane.title} in lightbox`}
            className="btn btn-ghost btn-sm h-7 px-2"
          >
            <Maximize2 className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
          <button
            type="button"
            onClick={() => onDownload(plane)}
            title={`Download ${plane.title}`}
            aria-label={`Download ${plane.title}`}
            className="btn btn-ghost btn-sm h-7 px-2"
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
          <button
            type="button"
            onClick={() => onRemove(plane.key)}
            title={`Remove ${plane.title} from compare`}
            aria-label={`Remove ${plane.title} from compare`}
            className="btn btn-ghost btn-sm h-7 px-2"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      </div>

      <div
        ref={stageRef}
        onPointerDown={onPanStart}
        onPointerMove={onPanMove}
        onPointerUp={onPanEnd}
        onPointerCancel={onPanEnd}
        onDoubleClick={onDoubleClickZoom}
        className="relative flex h-[240px] touch-none items-center justify-center overflow-hidden bg-paper select-none sm:h-[300px]"
        style={{ cursor: zoom > 1 ? 'grab' : 'default' }}
      >
        <img
          src={src}
          alt={plane.title}
          draggable={false}
          style={{
            transform: `translate3d(${pan.x}px, ${pan.y}px, 0) scale(${zoom})`,
            imageRendering: pixelated ? 'pixelated' : 'auto',
          }}
          className="max-h-full max-w-full object-contain transition-transform duration-75 will-change-transform"
        />
      </div>
    </div>
  );
}

function LightboxModal({
  planes,
  activeIndex,
  pixelated,
  onTogglePixelated,
  onNavigate,
  onClose,
  onDownload,
  onStartCompare,
}) {
  const plane = planes[activeIndex];
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [dragging, setDragging] = useState(false);

  const stageRef = useRef(null);
  const dragOriginRef = useRef(null);
  const closeBtnRef = useRef(null);

  const fullSrc = useMemo(() => getPlaneSrc(plane, true), [plane]);

  const resetView = useCallback(() => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
  }, []);

  const zoomIn = useCallback(() => {
    setZoom((z) => clampZoom(z * ZOOM_STEP));
  }, []);

  const zoomOut = useCallback(() => {
    setZoom((z) => {
      const next = clampZoom(z / ZOOM_STEP);
      if (next <= 1) setPan({ x: 0, y: 0 });
      return next;
    });
  }, []);

  const goPrev = useCallback(() => {
    resetView();
    onNavigate((activeIndex - 1 + planes.length) % planes.length);
  }, [activeIndex, onNavigate, planes.length, resetView]);

  const goNext = useCallback(() => {
    resetView();
    onNavigate((activeIndex + 1) % planes.length);
  }, [activeIndex, onNavigate, planes.length, resetView]);

  // Lock background scroll and focus close button on mount
  useEffect(() => {
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    closeBtnRef.current?.focus();
    return () => {
      document.body.style.overflow = prevOverflow;
    };
  }, []);

  // Keyboard navigation: Escape, Left/Right arrows, +/-, 0
  useEffect(() => {
    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose();
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        goNext();
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        goPrev();
      } else if (e.key === '+' || e.key === '=') {
        e.preventDefault();
        zoomIn();
      } else if (e.key === '-' || e.key === '_') {
        e.preventDefault();
        zoomOut();
      } else if (e.key === '0') {
        e.preventDefault();
        resetView();
      }
    };

    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [goNext, goPrev, onClose, resetView, zoomIn, zoomOut]);

  // Wheel zoom on the lightbox stage
  useEffect(() => {
    const node = stageRef.current;
    if (!node) return undefined;
    const handleWheel = (e) => {
      e.preventDefault();
      if (e.deltaY < 0) {
        setZoom((z) => clampZoom(z * 1.15));
      } else {
        setZoom((z) => {
          const next = clampZoom(z / 1.15);
          if (next <= 1) setPan({ x: 0, y: 0 });
          return next;
        });
      }
    };
    node.addEventListener('wheel', handleWheel, { passive: false });
    return () => node.removeEventListener('wheel', handleWheel);
  }, []);

  const handlePointerDown = (e) => {
    if (e.button !== 0 && e.pointerType === 'mouse') return;
    dragOriginRef.current = { x: e.clientX - pan.x, y: e.clientY - pan.y };
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragging(true);
  };

  const handlePointerMove = (e) => {
    if (!dragOriginRef.current) return;
    setPan({
      x: e.clientX - dragOriginRef.current.x,
      y: e.clientY - dragOriginRef.current.y,
    });
  };

  const handlePointerEnd = () => {
    dragOriginRef.current = null;
    setDragging(false);
  };

  const handleDoubleClick = () => {
    if (zoom > 1.05) {
      resetView();
    } else {
      setZoom(2.5);
    }
  };

  if (!plane) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="bitplane-lightbox-title"
      className="fixed inset-0 z-50 flex flex-col bg-paper/95 backdrop-blur-md"
    >
      {/* Top Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-paper-raised px-3 py-2.5 sm:px-5">
        <div className="flex min-w-0 items-center gap-2.5">
          <span className="rounded-md bg-crimson px-2 py-0.5 font-mono text-xs font-bold text-paper">
            {plane.label}
          </span>
          <div className="min-w-0">
            <h3 id="bitplane-lightbox-title" className="truncate font-sans text-sm font-semibold text-ink sm:text-base">
              {plane.title}
            </h3>
            <p className="truncate font-mono text-[11px] text-ink-muted">
              {activeIndex + 1} / {planes.length}
              {plane.onesRatio !== null ? ` · ${(plane.onesRatio * 100).toFixed(1)}% white` : ''}
              {plane.entropyBits !== null ? ` · H=${plane.entropyBits.toFixed(3)}b` : ''}
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <div className="inline-flex items-center rounded-lg border border-line bg-paper p-0.5">
            <button
              type="button"
              onClick={zoomOut}
              disabled={zoom <= MIN_ZOOM}
              aria-label="Zoom out"
              title="Zoom out (-)"
              className="btn btn-ghost btn-sm h-7 px-2"
            >
              <ZoomOut className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
            <span className="min-w-[46px] text-center font-mono text-xs font-medium text-ink">
              {Math.round(zoom * 100)}%
            </span>
            <button
              type="button"
              onClick={zoomIn}
              disabled={zoom >= MAX_ZOOM}
              aria-label="Zoom in"
              title="Zoom in (+)"
              className="btn btn-ghost btn-sm h-7 px-2"
            >
              <ZoomIn className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={resetView}
              aria-label="Reset zoom and pan"
              title="Reset view (0)"
              className="btn btn-ghost btn-sm h-7 px-2"
            >
              <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>

          <button
            type="button"
            onClick={onTogglePixelated}
            aria-pressed={pixelated}
            className={`btn btn-sm h-8 ${pixelated ? 'btn-secondary' : 'btn-outline'}`}
          >
            <Grid2x2 className="h-3.5 w-3.5" aria-hidden="true" />
            <span className="hidden sm:inline">Crisp</span>
          </button>

          <button
            type="button"
            onClick={() => onStartCompare(plane)}
            className="btn btn-outline btn-sm h-8"
          >
            <Columns2 className="h-3.5 w-3.5" aria-hidden="true" />
            <span className="hidden sm:inline">Compare</span>
          </button>

          <button
            type="button"
            onClick={() => onDownload(plane)}
            className="btn btn-primary btn-sm h-8"
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" />
            <span className="hidden sm:inline">Download</span>
          </button>

          <button
            ref={closeBtnRef}
            type="button"
            onClick={onClose}
            aria-label="Close lightbox"
            title="Close (Esc)"
            className="btn btn-ghost btn-sm h-8 px-2"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      </div>

      {/* Interactive Pan/Zoom Stage */}
      <div className="relative flex flex-1 overflow-hidden">
        <button
          type="button"
          onClick={goPrev}
          aria-label="Previous plane"
          title="Previous plane (Left arrow)"
          className="absolute top-1/2 left-2 z-10 inline-flex h-10 w-10 -translate-y-1/2 cursor-pointer items-center justify-center rounded-full border border-line bg-paper-raised/90 text-ink shadow-sm transition-colors hover:bg-blossom focus-visible:outline-2 focus-visible:outline-crimson sm:left-4"
        >
          <ChevronLeft className="h-5 w-5" aria-hidden="true" />
        </button>

        <div
          ref={stageRef}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerEnd}
          onPointerCancel={handlePointerEnd}
          onDoubleClick={handleDoubleClick}
          className="flex h-full w-full touch-none items-center justify-center overflow-hidden p-6 select-none sm:p-12"
          style={{ cursor: dragging ? 'grabbing' : 'grab' }}
        >
          <img
            src={fullSrc}
            alt={plane.title}
            draggable={false}
            style={{
              transform: `translate3d(${pan.x}px, ${pan.y}px, 0) scale(${zoom})`,
              imageRendering: pixelated ? 'pixelated' : 'auto',
            }}
            className="max-h-full max-w-full rounded border border-line/60 bg-paper-high object-contain shadow-md will-change-transform"
          />
        </div>

        <button
          type="button"
          onClick={goNext}
          aria-label="Next plane"
          title="Next plane (Right arrow)"
          className="absolute top-1/2 right-2 z-10 inline-flex h-10 w-10 -translate-y-1/2 cursor-pointer items-center justify-center rounded-full border border-line bg-paper-raised/90 text-ink shadow-sm transition-colors hover:bg-blossom focus-visible:outline-2 focus-visible:outline-crimson sm:right-4"
        >
          <ChevronRight className="h-5 w-5" aria-hidden="true" />
        </button>
      </div>

      {/* Footer Hint Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line bg-paper-raised px-4 py-2 text-xs text-ink-muted">
        <span>{plane.subtitle}</span>
        <span className="hidden font-mono text-[11px] sm:inline">
          ← → Navigate · + / - Zoom · Drag Pan · Double-click Toggle Zoom · 0 Reset · Esc Close
        </span>
      </div>
    </div>
  );
}

export default function BitPlaneViewer({
  toolResult = null,
  views = null,
  submissionId = '',
  fileBaseUrl = '',
}) {
  const catalog = useMemo(
    () => buildPlaneCatalog({ toolResult, views, submissionId, fileBaseUrl }),
    [toolResult, views, submissionId, fileBaseUrl],
  );

  const [activeFilter, setActiveFilter] = useState('all');
  const [pixelated, setPixelated] = useState(true);
  const [compareMode, setCompareMode] = useState(false);
  const [compareKeys, setCompareKeys] = useState([]);
  const [compareZoom, setCompareZoom] = useState(1);
  const [comparePan, setComparePan] = useState({ x: 0, y: 0 });
  const [lightboxKey, setLightboxKey] = useState(null);

  const compareDragRef = useRef(null);
  const lastTriggerRef = useRef(null);

  const planeByKey = useMemo(() => {
    const map = new Map();
    for (const item of catalog.items) {
      map.set(item.key, item);
    }
    return map;
  }, [catalog.items]);

  const visiblePlanes = useMemo(() => {
    if (activeFilter === 'all') return catalog.items;
    return catalog.items.filter((item) => item.group === activeFilter);
  }, [activeFilter, catalog.items]);

  const lightboxIndex = useMemo(() => {
    if (!lightboxKey) return -1;
    const idx = visiblePlanes.findIndex((p) => p.key === lightboxKey);
    if (idx !== -1) return idx;
    return catalog.items.findIndex((p) => p.key === lightboxKey);
  }, [catalog.items, lightboxKey, visiblePlanes]);

  const lightboxList = useMemo(() => {
    if (!lightboxKey) return visiblePlanes;
    return visiblePlanes.some((p) => p.key === lightboxKey) ? visiblePlanes : catalog.items;
  }, [catalog.items, lightboxKey, visiblePlanes]);

  const handleCloseLightbox = useCallback(() => {
    setLightboxKey(null);
    window.requestAnimationFrame(() => {
      lastTriggerRef.current?.focus();
    });
  }, []);

  const handleDownload = useCallback(
    (plane) => {
      downloadPlaneImage(plane, submissionId);
    },
    [submissionId],
  );

  const handleToggleCompareSelection = useCallback((plane) => {
    setCompareKeys((prev) => {
      if (prev.includes(plane.key)) {
        return prev.filter((k) => k !== plane.key);
      }
      if (prev.length >= 2) {
        return [prev[0], plane.key];
      }
      return [...prev, plane.key];
    });
  }, []);

  const handleTileSelect = useCallback(
    (plane, triggerEl) => {
      if (compareMode) {
        handleToggleCompareSelection(plane);
        return;
      }
      lastTriggerRef.current = triggerEl || null;
      setLightboxKey(plane.key);
    },
    [compareMode, handleToggleCompareSelection],
  );

  const handleStartCompareFromLightbox = useCallback((plane) => {
    setLightboxKey(null);
    setCompareMode(true);
    setCompareKeys((prev) => {
      if (prev.includes(plane.key)) return prev;
      if (prev.length === 0) return [plane.key];
      return [prev[0], plane.key];
    });
  }, []);

  const handleCompareZoomIn = () => setCompareZoom((z) => clampZoom(z * ZOOM_STEP));
  const handleCompareZoomOut = () =>
    setCompareZoom((z) => {
      const next = clampZoom(z / ZOOM_STEP);
      if (next <= 1) setComparePan({ x: 0, y: 0 });
      return next;
    });
  const handleCompareReset = () => {
    setCompareZoom(1);
    setComparePan({ x: 0, y: 0 });
  };

  const handleCompareWheel = useCallback((deltaY) => {
    if (deltaY < 0) {
      setCompareZoom((z) => clampZoom(z * 1.15));
    } else {
      setCompareZoom((z) => {
        const next = clampZoom(z / 1.15);
        if (next <= 1) setComparePan({ x: 0, y: 0 });
        return next;
      });
    }
  }, []);

  const handleComparePanStart = (e) => {
    if (e.button !== 0 && e.pointerType === 'mouse') return;
    compareDragRef.current = { x: e.clientX - comparePan.x, y: e.clientY - comparePan.y };
    e.currentTarget.setPointerCapture(e.pointerId);
  };

  const handleComparePanMove = (e) => {
    if (!compareDragRef.current) return;
    setComparePan({
      x: e.clientX - compareDragRef.current.x,
      y: e.clientY - compareDragRef.current.y,
    });
  };

  const handleComparePanEnd = () => {
    compareDragRef.current = null;
  };

  const comparePlaneA = compareKeys[0] ? planeByKey.get(compareKeys[0]) || null : null;
  const comparePlaneB = compareKeys[1] ? planeByKey.get(compareKeys[1]) || null : null;

  const visibleChannelGroups = useMemo(
    () =>
      CHANNEL_GROUPS.filter((g) => activeFilter === 'all' || activeFilter === g.id).map((g) => ({
        ...g,
        planes: catalog.items.filter((item) => item.group === g.id),
      })),
    [activeFilter, catalog.items],
  );

  const showRemaps = activeFilter === 'all' || activeFilter === 'remap';
  const remapPlanes = useMemo(
    () => catalog.items.filter((item) => item.group === 'remap'),
    [catalog.items],
  );

  return (
    <div className="space-y-6">
      {/* Toolbar */}
      <div className="flex flex-col gap-3 rounded-2xl border border-line bg-paper-raised p-4 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between">
        <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Filter bit planes by channel">
          {FILTER_OPTIONS.map((opt) => {
            const active = activeFilter === opt.id;
            return (
              <button
                key={opt.id}
                type="button"
                onClick={() => setActiveFilter(opt.id)}
                aria-pressed={active}
                className={`cursor-pointer rounded-lg px-3 py-1.5 text-xs font-semibold transition-colors focus-visible:outline-2 focus-visible:outline-crimson ${
                  active
                    ? 'bg-crimson text-paper'
                    : 'bg-paper-high text-ink hover:bg-blossom'
                }`}
              >
                {opt.label}
              </button>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setPixelated((p) => !p)}
            aria-pressed={pixelated}
            className={`btn btn-sm ${pixelated ? 'btn-secondary' : 'btn-outline'}`}
          >
            <Grid2x2 className="h-3.5 w-3.5" aria-hidden="true" />
            Crisp pixels
          </button>

          <button
            type="button"
            onClick={() => setCompareMode((m) => !m)}
            aria-pressed={compareMode}
            className={`btn btn-sm ${compareMode ? 'btn-primary' : 'btn-outline'}`}
          >
            <Columns2 className="h-3.5 w-3.5" aria-hidden="true" />
            {compareMode ? `Compare (${compareKeys.length}/2)` : 'Compare'}
          </button>
        </div>
      </div>

      {/* Info Banner for Sample Preview Mode */}
      {catalog.isSample && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-line bg-paper-high/70 px-4 py-2.5 text-xs text-ink-muted">
          <span>
            Showing built-in sample decomposition ({catalog.dimensions.width}×{catalog.dimensions.height}{' '}
            {catalog.sourceMode}) — inspect <strong className="font-mono text-crimson">R0</strong> to
            spot the hidden flag.
          </span>
          <span className="font-mono text-[11px] text-ink">32 bit planes + 5 remaps</span>
        </div>
      )}

      {/* Side-by-Side Compare Panel */}
      {compareMode && (
        <section
          aria-label="Compare selected bit planes"
          className="space-y-3 rounded-2xl border border-crimson/40 bg-paper-raised p-4"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="font-sans text-base font-semibold text-ink">Side-by-Side Compare</h2>
              <p className="text-xs text-ink-muted">
                Click any two tiles below to inspect them together. Zoom and pan stay synced.
              </p>
            </div>

            <div className="flex flex-wrap items-center gap-1.5">
              <div className="inline-flex items-center rounded-lg border border-line bg-paper p-0.5">
                <button
                  type="button"
                  onClick={handleCompareZoomOut}
                  disabled={compareZoom <= MIN_ZOOM}
                  aria-label="Zoom out compare view"
                  className="btn btn-ghost btn-sm h-7 px-2"
                >
                  <ZoomOut className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
                <span className="min-w-[44px] text-center font-mono text-xs text-ink">
                  {Math.round(compareZoom * 100)}%
                </span>
                <button
                  type="button"
                  onClick={handleCompareZoomIn}
                  disabled={compareZoom >= MAX_ZOOM}
                  aria-label="Zoom in compare view"
                  className="btn btn-ghost btn-sm h-7 px-2"
                >
                  <ZoomIn className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  onClick={handleCompareReset}
                  aria-label="Reset compare zoom and pan"
                  className="btn btn-ghost btn-sm h-7 px-2"
                >
                  <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>

              <button
                type="button"
                disabled={compareKeys.length < 2}
                onClick={() => setCompareKeys(([a, b]) => [b, a])}
                className="btn btn-outline btn-sm h-8"
              >
                <ArrowLeftRight className="h-3.5 w-3.5" aria-hidden="true" />
                Swap
              </button>

              <button
                type="button"
                disabled={compareKeys.length === 0}
                onClick={() => {
                  setCompareKeys([]);
                  handleCompareReset();
                }}
                className="btn btn-ghost btn-sm h-8"
              >
                Clear
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <CompareViewport
              slot="A"
              plane={comparePlaneA}
              zoom={compareZoom}
              pan={comparePan}
              pixelated={pixelated}
              onPanStart={handleComparePanStart}
              onPanMove={handleComparePanMove}
              onPanEnd={handleComparePanEnd}
              onWheelZoom={handleCompareWheel}
              onDoubleClickZoom={() => {
                if (compareZoom > 1.05) {
                  handleCompareReset();
                } else {
                  setCompareZoom(2.5);
                }
              }}
              onInspect={(p) => setLightboxKey(p.key)}
              onDownload={handleDownload}
              onRemove={(key) => setCompareKeys((prev) => prev.filter((k) => k !== key))}
            />
            <CompareViewport
              slot="B"
              plane={comparePlaneB}
              zoom={compareZoom}
              pan={comparePan}
              pixelated={pixelated}
              onPanStart={handleComparePanStart}
              onPanMove={handleComparePanMove}
              onPanEnd={handleComparePanEnd}
              onWheelZoom={handleCompareWheel}
              onDoubleClickZoom={() => {
                if (compareZoom > 1.05) {
                  handleCompareReset();
                } else {
                  setCompareZoom(2.5);
                }
              }}
              onInspect={(p) => setLightboxKey(p.key)}
              onDownload={handleDownload}
              onRemove={(key) => setCompareKeys((prev) => prev.filter((k) => k !== key))}
            />
          </div>
        </section>
      )}

      {/* Channel Groups: R, G, B, A × Bit 7 to 0 */}
      {visibleChannelGroups.map((group) => (
        <section key={group.id} aria-labelledby={`channel-heading-${group.id}`} className="space-y-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-line pb-2">
            <div className="flex items-center gap-2">
              <span className={`h-2.5 w-2.5 rounded-full ${group.dotClass}`} aria-hidden="true" />
              <h2
                id={`channel-heading-${group.id}`}
                className="font-sans text-base font-semibold text-ink"
              >
                {group.name} Channel ({group.short})
              </h2>
            </div>
            <span className="font-mono text-xs text-ink-muted">Bit 7 (MSB) → Bit 0 (LSB)</span>
          </div>

          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-8">
            {group.planes.map((plane) => {
              const slotIdx = compareKeys.indexOf(plane.key);
              const compareSlot = slotIdx === 0 ? 'A' : slotIdx === 1 ? 'B' : null;
              return (
                <PlaneTile
                  key={plane.key}
                  plane={plane}
                  compareSlot={compareSlot}
                  compareMode={compareMode}
                  pixelated={pixelated}
                  onSelect={handleTileSelect}
                  onDownload={handleDownload}
                />
              );
            })}
          </div>
        </section>
      ))}

      {/* Colour Remaps & Combined RGB LSB */}
      {showRemaps && (
        <section aria-labelledby="channel-heading-remaps" className="space-y-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-line pb-2">
            <div className="flex items-center gap-2">
              <span
                className="h-2.5 w-2.5 rounded-full bg-gradient-to-tr from-crimson via-gold to-green"
                aria-hidden="true"
              />
              <h2 id="channel-heading-remaps" className="font-sans text-base font-semibold text-ink">
                Colour Remaps &amp; Combined LSB
              </h2>
            </div>
            <span className="font-mono text-xs text-ink-muted">RGB LSB + 4 palette remaps</span>
          </div>

          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
            {remapPlanes.map((plane) => {
              const slotIdx = compareKeys.indexOf(plane.key);
              const compareSlot = slotIdx === 0 ? 'A' : slotIdx === 1 ? 'B' : null;
              return (
                <PlaneTile
                  key={plane.key}
                  plane={plane}
                  compareSlot={compareSlot}
                  compareMode={compareMode}
                  pixelated={pixelated}
                  onSelect={handleTileSelect}
                  onDownload={handleDownload}
                />
              );
            })}
          </div>
        </section>
      )}

      {/* Lightbox Modal */}
      {lightboxIndex >= 0 && (
        <LightboxModal
          planes={lightboxList}
          activeIndex={lightboxIndex}
          pixelated={pixelated}
          onTogglePixelated={() => setPixelated((p) => !p)}
          onNavigate={(nextIndex) => {
            const nextPlane = lightboxList[nextIndex];
            if (nextPlane) setLightboxKey(nextPlane.key);
          }}
          onClose={handleCloseLightbox}
          onDownload={handleDownload}
          onStartCompare={handleStartCompareFromLightbox}
        />
      )}
    </div>
  );
}
