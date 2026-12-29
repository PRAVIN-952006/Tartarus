import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import {
  AlertTriangle,
  ArrowLeft,
  Clock,
  FlaskConical,
  Layers,
  LayoutList,
  Loader2,
  RefreshCw,
} from 'lucide-react';
import BitPlaneViewer from '../components/BitPlaneViewer';
import { usePageTitle } from '../hooks/usePageTitle';
import { ROUTES } from '../lib/routes';

const RESULT_TABS = [
  { id: 'overview', label: 'Overview', icon: LayoutList },
  { id: 'bit-planes', label: 'Bit planes', icon: Layers },
];

const TERMINAL_STATUSES = new Set(['done', 'completed', 'failed', 'expired']);
const TRANSIENT_HTTP_STATUSES = new Set([408, 429]);
const POLL_INTERVAL_MS = 2000;
const MAX_BACKOFF_MS = 16000;
const MAX_TRANSIENT_RETRIES = 5;

function isTransientHttpStatus(status) {
  return status >= 500 || TRANSIENT_HTTP_STATUSES.has(status);
}

export default function ResultPage() {
  const { id } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  usePageTitle(`Result ${id}`);

  const tabParam = searchParams.get('tab');
  const activeTab = RESULT_TABS.some((t) => t.id === tabParam) ? tabParam : 'bit-planes';
  const demoMode = searchParams.get('demo') === '1';

  const [submission, setSubmission] = useState(null);
  const [fetchState, setFetchState] = useState('loading');
  const [errorDetail, setErrorDetail] = useState('');
  const [transientNotice, setTransientNotice] = useState('');
  const [reloadNonce, setReloadNonce] = useState(0);
  const tabRefs = useRef([]);

  useEffect(() => {
    if (!id || demoMode) return undefined;

    let cancelled = false;
    let pollTimer = null;
    let activeController = null;
    let transientFailures = 0;

    const schedulePoll = (delayMs = POLL_INTERVAL_MS) => {
      if (cancelled) return;
      pollTimer = window.setTimeout(() => {
        if (!cancelled) {
          fetchSubmission(true);
        }
      }, delayMs);
    };

    const handleTransientFailure = (reason) => {
      transientFailures += 1;
      if (transientFailures <= MAX_TRANSIENT_RETRIES) {
        const backoffMs = Math.min(
          POLL_INTERVAL_MS * 2 ** (transientFailures - 1),
          MAX_BACKOFF_MS,
        );
        const seconds = Math.round(backoffMs / 1000);
        setTransientNotice(
          `${reason} Retrying automatically in ${seconds}s (attempt ${transientFailures}/${MAX_TRANSIENT_RETRIES})…`,
        );
        schedulePoll(backoffMs);
        return;
      }
      setTransientNotice('');
      setErrorDetail(`${reason} Automatic retries exhausted.`);
      setFetchState('error');
    };

    async function fetchSubmission(isPoll = false) {
      if (!isPoll) {
        setFetchState('loading');
        setErrorDetail('');
        setTransientNotice('');
      }

      activeController?.abort();
      const controller = new AbortController();
      activeController = controller;

      try {
        const res = await fetch(`/api/submissions/${encodeURIComponent(id)}`, {
          signal: controller.signal,
        });
        if (cancelled) return;

        if (!res.ok) {
          let detail = `Server returned HTTP ${res.status}.`;
          try {
            const payload = await res.json();
            if (payload?.detail && typeof payload.detail === 'string') {
              detail = payload.detail;
            }
          } catch {
            // Keep default HTTP error message when response is not JSON.
          }

          if (isTransientHttpStatus(res.status)) {
            handleTransientFailure(detail);
            return;
          }

          setSubmission(null);
          setTransientNotice('');
          setErrorDetail(detail);
          setFetchState(res.status === 404 ? 'not_found' : 'error');
          return;
        }

        const data = await res.json();
        if (cancelled) return;

        transientFailures = 0;
        setSubmission(data);
        setErrorDetail('');
        setTransientNotice('');
        setFetchState('loaded');

        if (!TERMINAL_STATUSES.has(data?.status)) {
          schedulePoll(POLL_INTERVAL_MS);
        }
      } catch (err) {
        if (cancelled || err?.name === 'AbortError') return;
        handleTransientFailure(err?.message || 'Temporary network error.');
      }
    }

    fetchSubmission(false);

    return () => {
      cancelled = true;
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
      }
      activeController?.abort();
    };
  }, [id, demoMode, reloadNonce]);

  const bitPlanesResult = useMemo(() => {
    const results = submission?.results;
    if (!Array.isArray(results)) return null;
    return results.find((r) => r.tool === 'bitplanes') || null;
  }, [submission]);

  const handleSelectTab = (tabId) => {
    const next = new URLSearchParams(searchParams);
    next.set('tab', tabId);
    setSearchParams(next, { replace: true });
  };

  const handleSetDemoMode = (enabled) => {
    if (enabled) {
      setSubmission(null);
      setErrorDetail('');
      setTransientNotice('');
    }
    const next = new URLSearchParams(searchParams);
    if (enabled) {
      next.set('demo', '1');
    } else {
      next.delete('demo');
    }
    setSearchParams(next, { replace: true });
  };

  const handleRetryFetch = () => {
    setReloadNonce((n) => n + 1);
  };

  const handleTabKeyDown = (e, index) => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
    e.preventDefault();
    const delta = e.key === 'ArrowRight' ? 1 : -1;
    const nextIndex = (index + delta + RESULT_TABS.length) % RESULT_TABS.length;
    handleSelectTab(RESULT_TABS[nextIndex].id);
    tabRefs.current[nextIndex]?.focus();
  };

  const isPending =
    !demoMode &&
    fetchState === 'loaded' &&
    (submission?.status === 'queued' || submission?.status === 'running');

  const statusLabel = demoMode
    ? 'demo'
    : fetchState === 'loaded' && submission?.status
      ? submission.status
      : fetchState === 'loading'
        ? 'loading'
        : fetchState === 'not_found'
          ? 'not found'
          : 'error';

  const renderBitPlanesContent = () => {
    if (demoMode) {
      return (
        <BitPlaneViewer
          submissionId={id}
          demoMode
          onExitDemo={() => handleSetDemoMode(false)}
        />
      );
    }

    if (fetchState === 'loading') {
      return (
        <div className="flex flex-col items-center justify-center gap-3 rounded-2xl border border-line bg-paper-raised p-10 text-center">
          <Loader2 className="h-6 w-6 animate-spin text-crimson" aria-hidden="true" />
          <div className="space-y-1">
            <p className="text-sm font-semibold text-ink">Loading submission results…</p>
            <p className="text-xs text-ink-muted">
              Fetching bit-plane analyzer outputs for <span className="font-mono">{id}</span>.
            </p>
          </div>
        </div>
      );
    }

    if (fetchState === 'not_found' || fetchState === 'error') {
      return (
        <div
          role="alert"
          className="space-y-4 rounded-2xl border border-crimson/40 bg-paper-raised p-6"
        >
          <div className="flex items-start gap-3">
            <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-crimson" aria-hidden="true" />
            <div className="space-y-1">
              <h2 className="font-sans text-base font-semibold text-ink">
                {fetchState === 'not_found'
                  ? 'Submission not found'
                  : 'Could not load submission results'}
              </h2>
              <p className="text-sm text-ink-muted">
                {errorDetail || 'The backend API could not return results for this submission.'}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button type="button" onClick={handleRetryFetch} className="btn btn-primary btn-sm">
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              Retry
            </button>
            <button
              type="button"
              onClick={() => handleSetDemoMode(true)}
              className="btn btn-outline btn-sm"
            >
              <FlaskConical className="h-3.5 w-3.5" aria-hidden="true" />
              Open Demo Mode
            </button>
          </div>
        </div>
      );
    }

    if (submission?.status === 'expired') {
      return (
        <div className="space-y-3 rounded-2xl border border-line bg-paper-raised p-6">
          <div className="flex items-center gap-2 text-ink">
            <Clock className="h-5 w-5 text-gold" aria-hidden="true" />
            <h2 className="font-sans text-base font-semibold">Submission expired</h2>
          </div>
          <p className="text-sm text-ink-muted">
            Artifacts for <span className="font-mono text-ink">{id}</span> are no longer available
            because this submission has expired. Upload the image again to re-run bit-plane
            decomposition.
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <Link to={ROUTES.UPLOAD} className="btn btn-primary btn-sm">
              Upload new image
            </Link>
            <button
              type="button"
              onClick={() => handleSetDemoMode(true)}
              className="btn btn-outline btn-sm"
            >
              <FlaskConical className="h-3.5 w-3.5" aria-hidden="true" />
              Open Demo Mode
            </button>
          </div>
        </div>
      );
    }

    if (submission?.status === 'failed' && !bitPlanesResult) {
      return (
        <div
          role="alert"
          className="space-y-3 rounded-2xl border border-crimson/40 bg-paper-raised p-6"
        >
          <div className="flex items-center gap-2 text-ink">
            <AlertTriangle className="h-5 w-5 text-crimson" aria-hidden="true" />
            <h2 className="font-sans text-base font-semibold">Analysis failed</h2>
          </div>
          <p className="text-sm text-ink-muted">
            This submission failed before bit-plane outputs were generated. Try uploading the file
            again.
          </p>
          <Link to={ROUTES.UPLOAD} className="btn btn-primary btn-sm">
            Upload again
          </Link>
        </div>
      );
    }

    if (isPending && !bitPlanesResult) {
      return (
        <div className="flex flex-col items-center justify-center gap-3 rounded-2xl border border-line bg-paper-raised p-10 text-center">
          <Loader2 className="h-6 w-6 animate-spin text-crimson" aria-hidden="true" />
          <div className="space-y-1">
            <p className="text-sm font-semibold text-ink">
              {submission?.status === 'queued'
                ? 'Submission queued for analysis…'
                : 'Generating bit planes and colour remaps…'}
            </p>
            <p className="text-xs text-ink-muted">
              Polling automatically every {POLL_INTERVAL_MS / 1000}s ({submission?.completed_tools ?? 0}/
              {submission?.total_tools ?? 0} tools finished · {submission?.progress ?? 0}%).
            </p>
          </div>
        </div>
      );
    }

    if (!bitPlanesResult) {
      return (
        <div className="space-y-3 rounded-2xl border border-line bg-paper-raised p-6">
          <h2 className="font-sans text-base font-semibold text-ink">No bit-plane output</h2>
          <p className="text-sm text-ink-muted">
            Analysis completed without a <code className="font-mono text-ink">bitplanes</code>{' '}
            result for this submission.
          </p>
        </div>
      );
    }

    if (bitPlanesResult.status !== 'ok') {
      return (
        <div
          role="alert"
          className="space-y-2 rounded-2xl border border-crimson/40 bg-paper-raised p-6"
        >
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-5 w-5 text-crimson" aria-hidden="true" />
            <h2 className="font-sans text-base font-semibold text-ink">
              Bit-plane analyzer {bitPlanesResult.status}
            </h2>
          </div>
          <p className="text-sm text-ink-muted">{bitPlanesResult.summary}</p>
        </div>
      );
    }

    return <BitPlaneViewer toolResult={bitPlanesResult} submissionId={id} />;
  };

  return (
    <section className="space-y-6">
      {/* Header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-block rounded-full bg-paper-high px-3 py-1 text-xs font-semibold uppercase tracking-wide text-ink">
              Analysis Result
            </span>
            <span className="inline-flex items-center gap-1.5 rounded-full border border-line bg-paper-raised px-2.5 py-0.5 font-mono text-xs text-ink-muted">
              {isPending && <Loader2 className="h-3 w-3 animate-spin text-crimson" aria-hidden="true" />}
              {statusLabel}
            </span>
          </div>
          <h1 className="flex flex-wrap items-center gap-2 text-2xl sm:text-3xl">
            <span>Result</span>
            <code className="rounded-lg bg-paper-high px-2.5 py-0.5 font-mono text-lg text-crimson sm:text-xl">
              {id}
            </code>
          </h1>
        </div>

        <div className="flex flex-wrap items-center gap-2 self-start sm:self-auto">
          {!demoMode && (
            <button
              type="button"
              onClick={() => handleSetDemoMode(true)}
              className="btn btn-ghost btn-sm"
            >
              <FlaskConical className="h-3.5 w-3.5" aria-hidden="true" />
              Demo mode
            </button>
          )}
          <Link to={ROUTES.UPLOAD} className="btn btn-outline btn-sm">
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            New upload
          </Link>
        </div>
      </div>

      {/* Transient Network Retry Banner */}
      {!demoMode && transientNotice && (
        <div
          role="status"
          aria-live="polite"
          className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-gold/50 bg-paper-raised px-4 py-3 text-xs text-ink"
        >
          <div className="flex items-center gap-2">
            <Loader2 className="h-4 w-4 shrink-0 animate-spin text-gold" aria-hidden="true" />
            <span>{transientNotice}</span>
          </div>
          <button type="button" onClick={handleRetryFetch} className="btn btn-outline btn-sm h-7 px-2.5">
            <RefreshCw className="h-3 w-3" aria-hidden="true" />
            Retry now
          </button>
        </div>
      )}

      {/* Live Progress Banner while Queued or Running */}
      {isPending && (
        <div
          role="status"
          aria-live="polite"
          className="space-y-2 rounded-xl border border-line bg-paper-raised p-4"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
            <span className="font-semibold text-ink">
              {submission?.status === 'queued'
                ? 'Queued — waiting for worker…'
                : 'Analysis in progress — updating automatically'}
            </span>
            <span className="font-mono text-ink-muted">
              {submission?.completed_tools ?? 0}/{submission?.total_tools ?? 0} tools ·{' '}
              {submission?.progress ?? 0}%
            </span>
          </div>
          <div className="h-2 w-full overflow-hidden rounded-full bg-paper-high">
            <div
              className="h-full rounded-full bg-crimson transition-all duration-300"
              style={{ width: `${Math.max(4, submission?.progress ?? 0)}%` }}
            />
          </div>
        </div>
      )}

      {/* Tabs */}
      <div
        role="tablist"
        aria-label="Analysis result sections"
        className="flex flex-wrap gap-1 border-b border-line"
      >
        {RESULT_TABS.map((tab, index) => {
          const Icon = tab.icon;
          const isSelected = activeTab === tab.id;
          return (
            <button
              key={tab.id}
              ref={(el) => {
                tabRefs.current[index] = el;
              }}
              id={`result-tab-${tab.id}`}
              role="tab"
              type="button"
              aria-selected={isSelected}
              aria-controls={`result-panel-${tab.id}`}
              tabIndex={isSelected ? 0 : -1}
              onClick={() => handleSelectTab(tab.id)}
              onKeyDown={(e) => handleTabKeyDown(e, index)}
              className={`-mb-px inline-flex cursor-pointer items-center gap-2 border-b-2 px-4 py-2.5 text-sm font-semibold transition-colors focus-visible:outline-2 focus-visible:outline-crimson ${
                isSelected
                  ? 'border-crimson text-crimson'
                  : 'border-transparent text-ink-muted hover:border-line hover:text-ink'
              }`}
            >
              <Icon className="h-4 w-4" aria-hidden="true" />
              {tab.label}
            </button>
          );
        })}
      </div>

      {/* Overview Tab Panel */}
      {activeTab === 'overview' && (
        <div
          id="result-panel-overview"
          role="tabpanel"
          aria-labelledby="result-tab-overview"
          className="space-y-4"
        >
          {demoMode ? (
            <div className="space-y-3 rounded-2xl border border-line bg-paper-raised p-6">
              <h2 className="font-sans text-lg font-semibold text-ink">Demo mode active</h2>
              <p className="max-w-2xl text-sm text-ink-muted">
                You are viewing generated sample bit-plane data. Real submission results are hidden
                while demo mode is enabled.
              </p>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => handleSelectTab('bit-planes')}
                  className="btn btn-primary btn-sm"
                >
                  Open Bit Planes
                </button>
                <button
                  type="button"
                  onClick={() => handleSetDemoMode(false)}
                  className="btn btn-ghost btn-sm"
                >
                  Exit Demo Mode
                </button>
              </div>
            </div>
          ) : submission?.results?.length > 0 ? (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              {submission.results.map((result) => (
                <article
                  key={result.tool}
                  className="rounded-xl border border-line bg-paper-raised p-4"
                >
                  <div className="flex items-center justify-between gap-2">
                    <h2 className="font-mono text-sm font-semibold text-ink">{result.tool}</h2>
                    <span className="rounded-full bg-paper-high px-2 py-0.5 font-mono text-[11px] text-ink-muted">
                      {result.status} · {result.duration_ms}ms
                    </span>
                  </div>
                  <p className="mt-2 text-sm text-ink-muted">{result.summary}</p>
                </article>
              ))}
            </div>
          ) : (
            <div className="rounded-2xl border border-line bg-paper-raised p-6">
              <h2 className="font-sans text-lg font-semibold text-ink">Analysis summary</h2>
              <p className="mt-2 max-w-2xl text-sm text-ink-muted">
                {isPending
                  ? `Analysis for ${id} is currently ${submission?.status}. Results will appear here automatically as each analyzer finishes.`
                  : fetchState === 'error' || fetchState === 'not_found'
                    ? errorDetail || `Could not load analysis summary for ${id}.`
                    : `No tool results are available yet for ${id}.`}
              </p>
            </div>
          )}
        </div>
      )}

      {/* Bit Planes Tab Panel */}
      {activeTab === 'bit-planes' && (
        <div
          id="result-panel-bit-planes"
          role="tabpanel"
          aria-labelledby="result-tab-bit-planes"
        >
          {renderBitPlanesContent()}
        </div>
      )}
    </section>
  );
}
