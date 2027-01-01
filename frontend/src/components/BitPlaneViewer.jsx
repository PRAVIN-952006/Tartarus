import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useEffectEvent,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  AlertTriangle,
  ArrowLeftRight,
  Check,
  ChevronLeft,
  ChevronRight,
  Columns2,
  Download,
  Grid2x2,
  ImageOff,
  Loader2,
  Maximize2,
  RefreshCw,
  RotateCcw,
  X,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import {
  CHANNEL_GROUPS,
  appendRetryParam,
  buildPlaneCatalog,
  downloadPlaneImage,
  fetchPlaneBlob,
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

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function clampZoom(value) {
  return Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, Math.round(value * 100) / 100));
}

function getPointerDistance(p1, p2) {
  return Math.hypot(p2.x - p1.x, p2.y - p1.y);
}

function getVisibleFocusableElements(container) {
  if (!container) return [];
  return Array.from(container.querySelectorAll(FOCUSABLE_SELECTOR)).filter(
    (el) => el.getClientRects().length > 0 && window.getComputedStyle(el).visibility !== 'hidden',
  );
}

function getPlaneSrc(plane, preferFull = false, retryCount = 0) {
  if (!plane) return '';
  if (plane.isSample) {
    return renderSamplePlaneDataUrl(plane.key);
  }
  const remote = preferFull ? plane.fullSrc || plane.previewSrc : plane.previewSrc || plane.fullSrc;
  if (!remote) return '';
  return appendRetryParam(remote, retryCount);
}

const ReadLimitContext = createContext(null);

function PreviewRetryButton({ alt, until, retry, className }) {
  const [now, setNow] = useState(Date.now);
  const waiting = now < until;

  useEffect(() => {
    if (!waiting) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [waiting]);

  return (
    <button
      type="button"
      className={className}
      aria-label={`Retry preview for ${alt}`}
      disabled={waiting}
      onClick={() => {
        if (Date.now() >= until) retry();
      }}
    >
      {waiting ? `Retry in ${Math.ceil((until - now) / 1000)}s` : 'Retry preview'}
    </button>
  );
}

// Native image errors hide the status and Retry-After header. Fetch remote
// images once and render a local URL for the lifetime of this preview.
function PlaneImage({ src, alt, onError, onDeferredRetry, ...props }) {
  const reportLimit = useContext(ReadLimitContext);
  const [image, setImage] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const [cooldown, setCooldown] = useState(null);
  const handleFailure = useEffectEvent(() => onError());
  const local = /^(data|blob):/.test(src);

  useEffect(() => {
    if (local || !src) return;
    const controller = new AbortController();
    let url;
    fetchPlaneBlob(src, alt, controller.signal)
      .then((blob) => {
        if (controller.signal.aborted) return;
        url = URL.createObjectURL(blob);
        setImage({ src, url });
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        if (error.rateLimit) {
          const retry = () => {
            if (controller.signal.aborted) return;
            setCooldown(null);
            onDeferredRetry?.(null);
            setAttempt((count) => count + 1);
          };
          if (reportLimit?.(error.rateLimit, retry)) return;
          const blocked = { src, until: error.rateLimit.until, retry };
          setCooldown(blocked);
          onDeferredRetry?.(blocked);
          return;
        }
        handleFailure();
      });
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [src, alt, local, reportLimit, attempt, onDeferredRetry]);

  if (!local && cooldown?.src === src) {
    return (
      <div className="relative flex h-full flex-col items-center justify-center gap-2 bg-paper-high p-2 text-center">
        <span className="text-xs text-ink-muted">Preview rate limited</span>
        {!onDeferredRetry && (
          <PreviewRetryButton alt={alt} {...cooldown} className="btn btn-outline btn-sm" />
        )}
      </div>
    );
  }
  if (!local && image?.src !== src) return null;
  return <img src={local ? src : image.url} alt={alt} onError={onError} {...props} />;
}

function PlaneTile({
  plane,
  suspended,
  compareSlot,
  compareMode,
  pixelated,
  isDownloading,
  onSelect,
  onDownload,
}) {
  const cardRef = useRef(null);
  const [inView, setInView] = useState(() => typeof IntersectionObserver === 'undefined');
  const [loaded, setLoaded] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [retryCount, setRetryCount] = useState(0);
  const [deferredRetry, setDeferredRetry] = useState(null);

  useEffect(() => {
    const node = cardRef.current;
    if (suspended || inView || !node || typeof IntersectionObserver === 'undefined') return undefined;

    const observer = new IntersectionObserver(
      (entries) => {
        const entry = entries[entries.length - 1];
        if (!entry) return;
        if (entry.isIntersecting) {
          setInView(true);
          observer.disconnect();
        }
      },
      { rootMargin: '250px' },
    );

    observer.observe(node);
    return () => observer.disconnect();
  }, [suspended, inView]);

  const imgSrc = useMemo(() => {
    if (!inView || !plane.available) return '';
    return getPlaneSrc(plane, false, retryCount);
  }, [inView, plane, retryCount]);

  const handleRetry = (e) => {
    e.stopPropagation();
    setLoadFailed(false);
    setLoaded(false);
    setRetryCount((count) => count + 1);
  };

  const isSelected = Boolean(compareSlot);
  const downloadDisabled = !plane.available || isDownloading;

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
        aria-pressed={compareMode ? isSelected : undefined}
        className="flex flex-1 flex-col text-left focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-crimson"
      >
        <span className="sr-only">
          {compareMode
            ? isSelected
              ? `Deselect ${plane.title} (Slot ${compareSlot})`
              : `Select ${plane.title} to compare`
            : `Inspect ${plane.title}`}
        </span>
        <div className="relative aspect-[7/5] w-full overflow-hidden bg-paper-high">
          {!plane.available ? (
            <div className="flex h-full w-full flex-col items-center justify-center gap-1 p-2 text-center text-ink-muted">
              <ImageOff className="h-5 w-5 opacity-70" aria-hidden="true" />
              <span className="font-mono text-[10px] font-semibold uppercase tracking-wide">
                Unavailable
              </span>
            </div>
          ) : loadFailed ? (
            <div className="flex h-full w-full flex-col items-center justify-center gap-1.5 p-2 text-center">
              <AlertTriangle className="h-4 w-4 text-crimson" aria-hidden="true" />
              <span className="text-[11px] font-medium text-ink">Failed to load</span>
            </div>
          ) : inView && imgSrc ? (
            <>
              {!loaded && (
                <div className="absolute inset-0 animate-pulse bg-paper-high" aria-hidden="true" />
              )}
              <PlaneImage
                key={`${plane.key}-${retryCount}`}
                src={imgSrc}
                alt=""
                loading="lazy"
                decoding="async"
                onDeferredRetry={setDeferredRetry}
                onLoad={() => {
                  setLoaded(true);
                  setLoadFailed(false);
                }}
                onError={() => {
                  setLoaded(true);
                  setLoadFailed(true);
                }}
                style={{ imageRendering: pixelated ? 'pixelated' : 'auto' }}
                className={`h-full w-full object-contain transition-opacity duration-200 ${
                  loaded ? 'opacity-100' : 'opacity-0'
                }`}
              />
            </>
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
              {!plane.available
                ? 'Artifact missing'
                : loadFailed
                  ? 'Thumbnail error'
                  : plane.onesRatio !== null
                    ? `${Math.round(plane.onesRatio * 100)}% white`
                    : plane.bit !== null
                      ? `Bit ${plane.bit}`
                      : plane.subtitle}
            </p>
          </div>
        </div>
      </button>

      {deferredRetry && deferredRetry.src === imgSrc && (
        <PreviewRetryButton
          alt={plane.title}
          {...deferredRetry}
          className="btn btn-outline btn-sm absolute top-1.5 right-1.5 bg-paper"
        />
      )}

      {loadFailed && plane.available && (
        <button
          type="button"
          onClick={handleRetry}
          aria-label={`Retry loading ${plane.title}`}
          className="absolute top-1.5 right-1.5 inline-flex cursor-pointer items-center gap-1 rounded-md border border-line bg-paper/95 px-2 py-1 font-mono text-[10px] font-semibold text-ink shadow-xs transition-colors hover:border-crimson hover:text-crimson focus-visible:outline-2 focus-visible:outline-crimson"
        >
          <RefreshCw className="h-3 w-3" aria-hidden="true" />
          Retry
        </button>
      )}

      <button
        type="button"
        disabled={downloadDisabled}
        onClick={(e) => {
          e.stopPropagation();
          onDownload(plane);
        }}
        title={
          !plane.available
            ? `Artifact unavailable for ${plane.title}`
            : isDownloading
              ? `Downloading ${plane.title}…`
              : plane.isPreviewOnly
                ? `Download preview (${plane.title})`
                : `Download ${plane.title}`
        }
        aria-label={
          !plane.available
            ? `Download unavailable for ${plane.title}`
            : plane.isPreviewOnly
              ? `Download preview for ${plane.title}`
              : `Download ${plane.title}`
        }
        className={`absolute right-1.5 bottom-1.5 inline-flex h-7 w-7 items-center justify-center rounded-lg border border-transparent transition-colors focus-visible:outline-2 focus-visible:outline-crimson ${
          downloadDisabled
            ? 'cursor-not-allowed text-ink-muted/40'
            : 'cursor-pointer text-ink-muted hover:border-line hover:bg-paper-high hover:text-ink'
        }`}
      >
        {isDownloading ? (
          <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
        ) : (
          <Download className="h-3.5 w-3.5" aria-hidden="true" />
        )}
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
  isDownloading,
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
  const [loadFailed, setLoadFailed] = useState(false);
  const [retryCount, setRetryCount] = useState(0);

  const src = useMemo(
    () => (plane && plane.available ? getPlaneSrc(plane, true, retryCount) : ''),
    [plane, retryCount],
  );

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

  const downloadDisabled = !plane.available || isDownloading;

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
            onClick={(e) => onInspect(plane, e.currentTarget)}
            title={`Open ${plane.title} in lightbox`}
            aria-label={`Open ${plane.title} in lightbox`}
            className="btn btn-ghost btn-sm h-7 px-2"
          >
            <Maximize2 className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
          <button
            type="button"
            disabled={downloadDisabled}
            onClick={() => onDownload(plane)}
            title={
              !plane.available
                ? `Artifact unavailable for ${plane.title}`
                : plane.isPreviewOnly
                  ? `Download preview (${plane.title})`
                  : `Download ${plane.title}`
            }
            aria-label={
              !plane.available
                ? `Download unavailable for ${plane.title}`
                : plane.isPreviewOnly
                  ? `Download preview for ${plane.title}`
                  : `Download ${plane.title}`
            }
            className="btn btn-ghost btn-sm h-7 px-2 disabled:cursor-not-allowed disabled:opacity-40"
          >
            {isDownloading ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <Download className="h-3.5 w-3.5" aria-hidden="true" />
            )}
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
        onPointerDown={plane.available && !loadFailed ? onPanStart : undefined}
        onPointerMove={plane.available && !loadFailed ? onPanMove : undefined}
        onPointerUp={plane.available && !loadFailed ? onPanEnd : undefined}
        onPointerCancel={plane.available && !loadFailed ? onPanEnd : undefined}
        onDoubleClick={plane.available && !loadFailed ? onDoubleClickZoom : undefined}
        className="relative flex h-[240px] touch-none items-center justify-center overflow-hidden bg-paper select-none sm:h-[300px]"
        style={{ cursor: plane.available && !loadFailed && zoom > 1 ? 'grab' : 'default' }}
      >
        {!plane.available ? (
          <div className="flex flex-col items-center gap-2 p-4 text-center text-ink-muted">
            <ImageOff className="h-6 w-6 opacity-70" aria-hidden="true" />
            <p className="text-xs font-medium text-ink">Artifact unavailable</p>
            <p className="max-w-xs text-[11px]">No file URL was returned for {plane.title}.</p>
          </div>
        ) : loadFailed ? (
          <div className="flex flex-col items-center gap-2 p-4 text-center">
            <AlertTriangle className="h-5 w-5 text-crimson" aria-hidden="true" />
            <p className="text-xs font-medium text-ink">Failed to load {plane.title}</p>
            <button
              type="button"
              onClick={() => {
                setLoadFailed(false);
                setRetryCount((c) => c + 1);
              }}
              className="btn btn-outline btn-sm"
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              Retry
            </button>
          </div>
        ) : (
          <PlaneImage
            key={`${plane.key}-${retryCount}`}
            src={src}
            alt={plane.title}
            draggable={false}
            onError={() => setLoadFailed(true)}
            style={{
              transform: `translate3d(${pan.x}px, ${pan.y}px, 0) scale(${zoom})`,
              imageRendering: pixelated ? 'pixelated' : 'auto',
            }}
            className="max-h-full max-w-full object-contain transition-transform duration-75 will-change-transform"
          />
        )}
      </div>
    </div>
  );
}

function LightboxModal({
  planes,
  suspended,
  activeIndex,
  pixelated,
  downloadingKey,
  downloadError,
  onDismissDownloadError,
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
  const [loadFailed, setLoadFailed] = useState(false);
  const [retryCount, setRetryCount] = useState(0);

  const modalRef = useRef(null);
  const stageRef = useRef(null);
  const dragOriginRef = useRef(null);
  const activePointersRef = useRef(new Map());
  const pinchRef = useRef(null);
  const closeBtnRef = useRef(null);

  const fullSrc = useMemo(
    () => (plane && plane.available ? getPlaneSrc(plane, true, retryCount) : ''),
    [plane, retryCount],
  );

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
    setLoadFailed(false);
    setRetryCount(0);
    onNavigate((activeIndex - 1 + planes.length) % planes.length);
  }, [activeIndex, onNavigate, planes.length, resetView]);

  const goNext = useCallback(() => {
    resetView();
    setLoadFailed(false);
    setRetryCount(0);
    onNavigate((activeIndex + 1) % planes.length);
  }, [activeIndex, onNavigate, planes.length, resetView]);

  useLayoutEffect(() => {
    if (suspended) return;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    closeBtnRef.current?.focus();
    return () => {
      document.body.style.overflow = prevOverflow;
    };
  }, [suspended]);

  useEffect(() => {
    if (suspended) return;
    const onKeyDown = (e) => {
      if (e.key === 'Tab') {
        const modal = modalRef.current;
        if (!modal) return;
        const focusables = getVisibleFocusableElements(modal);
        if (focusables.length === 0) {
          e.preventDefault();
          modal.focus();
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = document.activeElement;
        if (!modal.contains(active)) {
          e.preventDefault();
          (e.shiftKey ? last : first).focus();
        } else if (e.shiftKey && active === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && active === last) {
          e.preventDefault();
          first.focus();
        }
        return;
      }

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
  }, [goNext, goPrev, onClose, resetView, suspended, zoomIn, zoomOut]);

  useEffect(() => {
    if (suspended) return;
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
  }, [suspended]);

  const handlePointerDown = (e) => {
    if (!plane?.available || loadFailed) return;
    if (e.button !== 0 && e.pointerType === 'mouse') return;
    e.currentTarget.setPointerCapture(e.pointerId);
    activePointersRef.current.set(e.pointerId, { x: e.clientX, y: e.clientY });

    if (activePointersRef.current.size === 2) {
      const [p1, p2] = Array.from(activePointersRef.current.values());
      const initialDistance = getPointerDistance(p1, p2);
      dragOriginRef.current = null;
      setDragging(false);
      if (initialDistance > 0) {
        pinchRef.current = { initialDistance, initialZoom: zoom };
      }
    } else if (activePointersRef.current.size === 1) {
      pinchRef.current = null;
      dragOriginRef.current = { x: e.clientX - pan.x, y: e.clientY - pan.y };
      setDragging(true);
    }
  };

  const handlePointerMove = (e) => {
    if (!activePointersRef.current.has(e.pointerId)) return;
    activePointersRef.current.set(e.pointerId, { x: e.clientX, y: e.clientY });

    if (activePointersRef.current.size >= 2 && pinchRef.current) {
      const [p1, p2] = Array.from(activePointersRef.current.values());
      const currentDistance = getPointerDistance(p1, p2);
      if (currentDistance > 0) {
        const nextZoom = clampZoom(
          pinchRef.current.initialZoom * (currentDistance / pinchRef.current.initialDistance),
        );
        setZoom(nextZoom);
        if (nextZoom <= 1) {
          setPan({ x: 0, y: 0 });
        }
      }
      return;
    }

    if (!dragOriginRef.current) return;
    setPan({
      x: e.clientX - dragOriginRef.current.x,
      y: e.clientY - dragOriginRef.current.y,
    });
  };

  const handlePointerEnd = (e) => {
    activePointersRef.current.delete(e.pointerId);
    if (activePointersRef.current.size < 2) {
      pinchRef.current = null;
    }
    if (activePointersRef.current.size === 1) {
      const [remaining] = Array.from(activePointersRef.current.values());
      dragOriginRef.current = { x: remaining.x - pan.x, y: remaining.y - pan.y };
      setDragging(true);
    } else {
      dragOriginRef.current = null;
      setDragging(false);
    }
  };

  const handleDoubleClick = () => {
    if (!plane?.available || loadFailed) return;
    if (zoom > 1.05) {
      resetView();
    } else {
      setZoom(2.5);
    }
  };

  if (!plane) return null;

  const isDownloading = downloadingKey === plane.key;
  const downloadDisabled = !plane.available || isDownloading;

  return (
    <div
      ref={modalRef}
      role="dialog"
      aria-modal="true"
      aria-labelledby="bitplane-lightbox-title"
      tabIndex={-1}
      className="fixed inset-0 z-50 flex flex-col bg-paper/95 backdrop-blur-md focus:outline-none"
    >
      {/* Top Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-paper-raised px-3 py-2.5 sm:px-5">
        <div className="flex min-w-0 items-center gap-2.5">
          <span className="rounded-md bg-crimson px-2 py-0.5 font-mono text-xs font-bold text-paper">
            {plane.label}
          </span>
          <div className="min-w-0">
            <h3
              id="bitplane-lightbox-title"
              className="truncate font-sans text-sm font-semibold text-ink sm:text-base"
            >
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
            disabled={downloadDisabled}
            onClick={() => onDownload(plane)}
            title={
              !plane.available
                ? 'Artifact unavailable'
                : plane.isPreviewOnly
                  ? `Download preview (${plane.title})`
                  : `Download ${plane.title}`
            }
            className="btn btn-primary btn-sm h-8 disabled:cursor-not-allowed disabled:opacity-45"
          >
            {isDownloading ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <Download className="h-3.5 w-3.5" aria-hidden="true" />
            )}
            <span className="hidden sm:inline">
              {!plane.available
                ? 'Unavailable'
                : isDownloading
                  ? 'Downloading…'
                  : plane.isPreviewOnly
                    ? 'Download preview'
                    : 'Download'}
            </span>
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

      {/* Visible Download Error Inside Lightbox */}
      {downloadError && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 border-b border-crimson/30 bg-crimson/10 px-4 py-2 text-xs text-ink"
        >
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 shrink-0 text-crimson" aria-hidden="true" />
            <span>{downloadError.message}</span>
          </div>
          <div className="flex items-center gap-1.5">
            {downloadError.plane?.available && (
              <button
                type="button"
                onClick={() => onDownload(downloadError.plane)}
                className="btn btn-outline btn-sm h-7 px-2"
              >
                <RefreshCw className="h-3 w-3" aria-hidden="true" />
                Retry
              </button>
            )}
            <button
              type="button"
              onClick={onDismissDownloadError}
              aria-label="Dismiss download error"
              className="btn btn-ghost btn-sm h-7 px-2"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}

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
          style={{
            cursor: !plane.available || loadFailed ? 'default' : dragging ? 'grabbing' : 'grab',
          }}
        >
          {!plane.available ? (
            <div className="flex max-w-sm flex-col items-center gap-2 rounded-2xl border border-line bg-paper-raised p-6 text-center">
              <ImageOff className="h-8 w-8 text-ink-muted" aria-hidden="true" />
              <p className="text-sm font-semibold text-ink">Artifact unavailable</p>
              <p className="text-xs text-ink-muted">
                The analyzer did not provide an image file for {plane.title}.
              </p>
            </div>
          ) : loadFailed ? (
            <div className="flex max-w-sm flex-col items-center gap-3 rounded-2xl border border-crimson/40 bg-paper-raised p-6 text-center">
              <AlertTriangle className="h-7 w-7 text-crimson" aria-hidden="true" />
              <div className="space-y-1">
                <p className="text-sm font-semibold text-ink">Could not load full-resolution image</p>
                <p className="text-xs text-ink-muted">
                  The artifact request for {plane.title} failed. Check the backend server or retry.
                </p>
              </div>
              <button
                type="button"
                onClick={() => {
                  setLoadFailed(false);
                  setRetryCount((c) => c + 1);
                }}
                className="btn btn-outline btn-sm"
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                Retry image
              </button>
            </div>
          ) : (
            <PlaneImage
              key={`${plane.key}-${retryCount}`}
              src={fullSrc}
              alt={plane.title}
              draggable={false}
              onError={() => setLoadFailed(true)}
              style={{
                transform: `translate3d(${pan.x}px, ${pan.y}px, 0) scale(${zoom})`,
                imageRendering: pixelated ? 'pixelated' : 'auto',
              }}
              className="max-h-full max-w-full rounded border border-line/60 bg-paper-high object-contain shadow-lg transition-transform duration-75 will-change-transform"
            />
          )}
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
        <span>Drag to pan · Pinch, scroll, or double-click to zoom</span>
        <span className="font-mono text-[11px]">← / → navigate · + / - zoom · 0 reset · Esc close</span>
      </div>
    </div>
  );
}

/**
 * Interactive Bit-Plane Viewer Gallery.
 * Displays 32 channel bit planes (R, G, B, A × Bit 7..0) and 5 colour remaps/LSB views
 * with lazy loading, zoom/pan lightbox, side-by-side compare mode, and individual downloads.
 * Sample images are strictly opt-in via demoMode; real submissions show explicit error/retry states.
 */
export default function BitPlaneViewer({ onRateLimit, ...props }) {
  return (
    <ReadLimitContext value={onRateLimit}>
      <PlaneViewer {...props} />
    </ReadLimitContext>
  );
}

function PlaneViewer({
  toolResult = null,
  views = null,
  submissionId = '',
  fileBaseUrl = '',
  demoMode = false,
  onExitDemo = null,
  suspended = false,
}) {
  const reportLimit = useContext(ReadLimitContext);
  const catalog = useMemo(
    () => buildPlaneCatalog({ toolResult, views, submissionId, fileBaseUrl, demoMode }),
    [toolResult, views, submissionId, fileBaseUrl, demoMode],
  );

  const [activeFilter, setActiveFilter] = useState('all');
  const [pixelated, setPixelated] = useState(true);
  const [compareMode, setCompareMode] = useState(false);
  const [compareKeys, setCompareKeys] = useState([]);
  const [compareZoom, setCompareZoom] = useState(1);
  const [comparePan, setComparePan] = useState({ x: 0, y: 0 });
  const [lightboxKey, setLightboxKey] = useState(null);
  const [downloadingKey, setDownloadingKey] = useState(null);
  const [downloadError, setDownloadError] = useState(null);

  const compareDragRef = useRef(null);
  const comparePointersRef = useRef(new Map());
  const comparePinchRef = useRef(null);
  const lastTriggerRef = useRef(null);

  const planeByKey = useMemo(() => {
    const map = new Map();
    for (const item of catalog.items) {
      map.set(item.key, item);
    }
    return map;
  }, [catalog.items]);

  const lightboxIndex = useMemo(() => {
    if (!lightboxKey) return -1;
    return catalog.items.findIndex((item) => item.key === lightboxKey);
  }, [catalog.items, lightboxKey]);

  const comparePlaneA = compareKeys[0] ? planeByKey.get(compareKeys[0]) || null : null;
  const comparePlaneB = compareKeys[1] ? planeByKey.get(compareKeys[1]) || null : null;

  const handleOpenLightbox = useCallback((plane, triggerEl) => {
    lastTriggerRef.current = triggerEl || null;
    setLightboxKey(plane.key);
  }, []);

  const handleCloseLightbox = useCallback(() => {
    setLightboxKey(null);
    const trigger = lastTriggerRef.current;
    if (trigger && typeof trigger.focus === 'function') {
      requestAnimationFrame(() => trigger.focus());
    }
  }, []);

  const handleTileSelect = useCallback(
    (plane, triggerEl) => {
      if (compareMode) {
        setCompareKeys((prev) => {
          if (prev.includes(plane.key)) {
            return prev.filter((k) => k !== plane.key);
          }
          if (prev.length < 2) {
            return [...prev, plane.key];
          }
          return [prev[0], plane.key];
        });
        return;
      }
      lastTriggerRef.current = triggerEl || null;
      setLightboxKey(plane.key);
    },
    [compareMode],
  );

  const handleStartCompareFromLightbox = useCallback((plane) => {
    setCompareMode(true);
    setCompareKeys((prev) => {
      if (prev.includes(plane.key)) return prev;
      if (prev.length === 0) return [plane.key];
      return [prev[0], plane.key];
    });
    setLightboxKey(null);
  }, []);

  const handleDownload = useCallback(
    async function download(plane) {
      if (!plane?.available) {
        setDownloadError({
          plane,
          message: `Cannot download ${plane?.title || 'plane'}: artifact is unavailable.`,
        });
        return;
      }
      setDownloadError(null);
      setDownloadingKey(plane.key);
      try {
        await downloadPlaneImage(plane, submissionId);
      } catch (err) {
        if (err.rateLimit && reportLimit?.(err.rateLimit, () => download(plane))) {
          return;
        }
        setDownloadError({
          plane,
          message: err?.message || `Failed to download ${plane.title}.`,
        });
      } finally {
        setDownloadingKey((current) => (current === plane.key ? null : current));
      }
    },
    [submissionId, reportLimit],
  );

  const handleCompareReset = useCallback(() => {
    setCompareZoom(1);
    setComparePan({ x: 0, y: 0 });
  }, []);

  const handleCompareZoomIn = useCallback(() => {
    setCompareZoom((z) => clampZoom(z * ZOOM_STEP));
  }, []);

  const handleCompareZoomOut = useCallback(() => {
    setCompareZoom((z) => {
      const next = clampZoom(z / ZOOM_STEP);
      if (next <= 1) setComparePan({ x: 0, y: 0 });
      return next;
    });
  }, []);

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

  const handleComparePanStart = useCallback(
    (e) => {
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      e.currentTarget.setPointerCapture(e.pointerId);
      comparePointersRef.current.set(e.pointerId, { x: e.clientX, y: e.clientY });

      if (comparePointersRef.current.size === 2) {
        const [p1, p2] = Array.from(comparePointersRef.current.values());
        const initialDistance = getPointerDistance(p1, p2);
        compareDragRef.current = null;
        if (initialDistance > 0) {
          comparePinchRef.current = { initialDistance, initialZoom: compareZoom };
        }
      } else if (comparePointersRef.current.size === 1) {
        comparePinchRef.current = null;
        compareDragRef.current = { x: e.clientX - comparePan.x, y: e.clientY - comparePan.y };
      }
    },
    [comparePan.x, comparePan.y, compareZoom],
  );

  const handleComparePanMove = useCallback((e) => {
    if (!comparePointersRef.current.has(e.pointerId)) return;
    comparePointersRef.current.set(e.pointerId, { x: e.clientX, y: e.clientY });

    if (comparePointersRef.current.size >= 2 && comparePinchRef.current) {
      const [p1, p2] = Array.from(comparePointersRef.current.values());
      const currentDistance = getPointerDistance(p1, p2);
      if (currentDistance > 0) {
        const nextZoom = clampZoom(
          comparePinchRef.current.initialZoom *
            (currentDistance / comparePinchRef.current.initialDistance),
        );
        setCompareZoom(nextZoom);
        if (nextZoom <= 1) {
          setComparePan({ x: 0, y: 0 });
        }
      }
      return;
    }

    if (!compareDragRef.current) return;
    setComparePan({
      x: e.clientX - compareDragRef.current.x,
      y: e.clientY - compareDragRef.current.y,
    });
  }, []);

  const handleComparePanEnd = useCallback(
    (e) => {
      comparePointersRef.current.delete(e.pointerId);
      if (comparePointersRef.current.size < 2) {
        comparePinchRef.current = null;
      }
      if (comparePointersRef.current.size === 1) {
        const [remaining] = Array.from(comparePointersRef.current.values());
        compareDragRef.current = {
          x: remaining.x - comparePan.x,
          y: remaining.y - comparePan.y,
        };
      } else {
        compareDragRef.current = null;
      }
    },
    [comparePan.x, comparePan.y],
  );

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

      {/* Explicit Demo Mode Banner */}
      {catalog.isSample && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-gold/40 bg-paper-high/80 px-4 py-2.5 text-xs text-ink-muted">
          <span>
            <strong className="font-semibold text-ink">Demo mode:</strong> showing built-in sample
            decomposition ({catalog.dimensions.width}×{catalog.dimensions.height}{' '}
            {catalog.sourceMode}) — not a real submission. Inspect{' '}
            <strong className="font-mono text-crimson">R0</strong> to spot the sample flag.
          </span>
          <div className="flex items-center gap-2">
            <span className="font-mono text-[11px] text-ink">32 bit planes + 5 remaps</span>
            {onExitDemo && (
              <button
                type="button"
                onClick={onExitDemo}
                className="btn btn-outline btn-sm h-7 px-2.5"
              >
                Exit demo
              </button>
            )}
          </div>
        </div>
      )}

      {/* Real Submission Metadata Summary */}
      {!catalog.isSample && catalog.dimensions && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-line bg-paper-high/50 px-4 py-2 text-xs text-ink-muted">
          <span>
            Source image:{' '}
            <strong className="font-mono text-ink">
              {catalog.dimensions.width}×{catalog.dimensions.height}
            </strong>
            {catalog.sourceMode ? ` (${catalog.sourceMode})` : ''}
          </span>
          <span className="font-mono text-[11px] text-ink">
            {catalog.availableCount} / {catalog.items.length} artifacts available
          </span>
        </div>
      )}

      {/* Visible Download Error Banner */}
      {downloadError && lightboxIndex < 0 && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-crimson/40 bg-crimson/10 px-4 py-3 text-xs text-ink"
        >
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 shrink-0 text-crimson" aria-hidden="true" />
            <span>{downloadError.message}</span>
          </div>
          <div className="flex items-center gap-1.5">
            {downloadError.plane?.available && (
              <button
                type="button"
                onClick={() => handleDownload(downloadError.plane)}
                className="btn btn-outline btn-sm h-7 px-2.5"
              >
                <RefreshCw className="h-3 w-3" aria-hidden="true" />
                Retry
              </button>
            )}
            <button
              type="button"
              onClick={() => setDownloadError(null)}
              aria-label="Dismiss download error"
              className="btn btn-ghost btn-sm h-7 px-2"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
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
              key={`slot-a-${comparePlaneA?.key || 'empty'}-${comparePlaneA?.fullSrc || ''}`}
              slot="A"
              plane={comparePlaneA}
              zoom={compareZoom}
              pan={comparePan}
              pixelated={pixelated}
              isDownloading={Boolean(comparePlaneA && downloadingKey === comparePlaneA.key)}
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
              onInspect={handleOpenLightbox}
              onDownload={handleDownload}
              onRemove={(key) => setCompareKeys((prev) => prev.filter((k) => k !== key))}
            />
            <CompareViewport
              key={`slot-b-${comparePlaneB?.key || 'empty'}-${comparePlaneB?.fullSrc || ''}`}
              slot="B"
              plane={comparePlaneB}
              zoom={compareZoom}
              pan={comparePan}
              pixelated={pixelated}
              isDownloading={Boolean(comparePlaneB && downloadingKey === comparePlaneB.key)}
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
              onInspect={handleOpenLightbox}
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
                  key={`${plane.key}-${plane.previewSrc || plane.fullSrc || (plane.isSample ? 'demo' : 'missing')}`}
                  plane={plane}
                  suspended={suspended}
                  compareSlot={compareSlot}
                  compareMode={compareMode}
                  pixelated={pixelated}
                  isDownloading={downloadingKey === plane.key}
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
        <section aria-labelledby="channel-heading-remap" className="space-y-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-line pb-2">
            <div className="flex items-center gap-2">
              <span className="h-2.5 w-2.5 rounded-full bg-crimson" aria-hidden="true" />
              <h2 id="channel-heading-remap" className="font-sans text-base font-semibold text-ink">
                Combined LSB &amp; Colour Remaps
              </h2>
            </div>
            <span className="font-mono text-xs text-ink-muted">5 views</span>
          </div>

          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
            {remapPlanes.map((plane) => {
              const slotIdx = compareKeys.indexOf(plane.key);
              const compareSlot = slotIdx === 0 ? 'A' : slotIdx === 1 ? 'B' : null;
              return (
                <PlaneTile
                  key={`${plane.key}-${plane.previewSrc || plane.fullSrc || (plane.isSample ? 'demo' : 'missing')}`}
                  plane={plane}
                  suspended={suspended}
                  compareSlot={compareSlot}
                  compareMode={compareMode}
                  pixelated={pixelated}
                  isDownloading={downloadingKey === plane.key}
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
          planes={catalog.items}
          suspended={suspended}
          activeIndex={lightboxIndex}
          pixelated={pixelated}
          downloadingKey={downloadingKey}
          downloadError={downloadError}
          onDismissDownloadError={() => setDownloadError(null)}
          onTogglePixelated={() => setPixelated((p) => !p)}
          onNavigate={(idx) => setLightboxKey(catalog.items[idx]?.key || null)}
          onClose={handleCloseLightbox}
          onDownload={handleDownload}
          onStartCompare={handleStartCompareFromLightbox}
        />
      )}
    </div>
  );
}
