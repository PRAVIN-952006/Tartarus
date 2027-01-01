import { useMemo, useRef } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import {
  AlertTriangle,
  ArrowLeft,
  Clock,
  FlaskConical,
  Layers,
  LayoutList,
  Loader2,
  Radio,
  RefreshCw,
} from 'lucide-react';
import BitPlaneViewer from '../components/BitPlaneViewer';
import BrushProgressLoader from '../components/BrushProgressLoader';
import RateLimitedPage from './RateLimitedPage';
import { usePageTitle } from '../hooks/usePageTitle';
import { POLL_INTERVAL_MS, useSubmission } from '../hooks/useSubmission';
import { ROUTES } from '../lib/routes';

const RESULT_TABS = [
  { id: 'overview', label: 'Overview', icon: LayoutList },
  { id: 'bit-planes', label: 'Bit planes', icon: Layers },
];

const CONNECTION_LABELS = {
  sse: 'Live SSE',
  reconnecting: 'Reconnecting…',
  polling: `Polling (${POLL_INTERVAL_MS / 1000}s)`,
};

export default function ResultPage() {
  const { id } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  usePageTitle(`Result ${id}`);

  const demoMode = searchParams.get('demo') === '1';
  const tabParam = searchParams.get('tab');
  const defaultTab = demoMode ? 'bit-planes' : 'overview';
  const activeTab = RESULT_TABS.some((t) => t.id === tabParam) ? tabParam : defaultTab;

  const {
    submission, fetchState, connectionMode, errorDetail, transientNotice, rateLimit, reportReadLimit, retry,
  } = useSubmission(id, { enabled: !demoMode });

  const tabRefs = useRef([]);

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
    const next = new URLSearchParams(searchParams);
    if (enabled) {
      next.set('demo', '1');
      next.set('tab', 'bit-planes');
    } else {
      next.delete('demo');
    }
    setSearchParams(next, { replace: true });
  };

  if (rateLimit && !rateLimit.retryArtifact) {
    return <RateLimitedPage limit={rateLimit} onRetry={retry} />;
  }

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

  const connectionLabel = isPending ? CONNECTION_LABELS[connectionMode] || null : null;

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
              Fetching analyzer outputs for <span className="font-mono">{id}</span>.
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
            <button type="button" onClick={retry} className="btn btn-primary btn-sm">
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
        <div className="flex flex-col items-center justify-center gap-4 rounded-2xl border border-line bg-paper-raised p-10 text-center">
          <BrushProgressLoader
            completedTools={submission?.completed_tools ?? 0}
            totalTools={submission?.total_tools ?? 0}
            progress={submission?.progress ?? 0}
            size={180}
          />
          <div className="space-y-1">
            <p className="text-sm font-semibold text-ink">
              {submission?.status === 'queued'
                ? 'Submission queued for analysis…'
                : 'Generating bit planes and colour remaps…'}
            </p>
            <p className="text-xs text-ink-muted">
              Updating live as analyzers finish ({submission?.completed_tools ?? 0}/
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

    return (
      <BitPlaneViewer
        key={id}
        toolResult={bitPlanesResult}
        submissionId={id}
        onRateLimit={reportReadLimit}
        suspended={Boolean(rateLimit)}
      />
    );
  };

  const result = (
    <section className="space-y-6" hidden={Boolean(rateLimit)}>
      {/* Header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-block rounded-full bg-paper-high px-3 py-1 text-xs font-semibold uppercase tracking-wide text-ink">
              Analysis Result
            </span>
            <span className="inline-flex items-center gap-1.5 rounded-full border border-line bg-paper-raised px-2.5 py-0.5 font-mono text-xs text-ink-muted">
              {isPending && (
                <Loader2 className="h-3 w-3 animate-spin text-crimson" aria-hidden="true" />
              )}
              {statusLabel}
            </span>
            {connectionLabel && (
              <span className="inline-flex items-center gap-1.5 rounded-full border border-line bg-paper-raised px-2.5 py-0.5 font-mono text-xs text-ink-muted">
                <Radio
                  className={`h-3 w-3 ${
                    connectionMode === 'sse' ? 'text-green' : 'text-gold'
                  }`}
                  aria-hidden="true"
                />
                {connectionLabel}
              </span>
            )}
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

      {/* Transient Network / Reconnect / Fallback Banner */}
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
          <button type="button" onClick={retry} className="btn btn-outline btn-sm h-7 px-2.5">
            <RefreshCw className="h-3 w-3" aria-hidden="true" />
            Retry now
          </button>
        </div>
      )}

      {/* Live Enso Brush-Circle Progress Card while Queued or Running */}
      {isPending && (
        <div
          role="status"
          aria-live="polite"
          className="flex flex-col items-center gap-6 rounded-2xl border border-line bg-paper-raised p-6 sm:flex-row sm:items-center"
        >
          <BrushProgressLoader
            completedTools={submission?.completed_tools ?? 0}
            totalTools={submission?.total_tools ?? 0}
            progress={submission?.progress ?? 0}
            size={156}
          />
          <div className="flex-1 space-y-2 text-center sm:text-left">
            <p className="text-base font-semibold text-ink">
              {submission?.status === 'queued'
                ? 'Queued — waiting for analysis worker…'
                : 'Analysis running — tool cards fill in live'}
            </p>
            <p className="text-sm text-ink-muted">
              {submission?.completed_tools ?? 0} of {submission?.total_tools ?? 0} analyzers
              finished ({submission?.progress ?? 0}%). Results stream in automatically without
              refreshing the page.
            </p>
            <div className="h-2 w-full overflow-hidden rounded-full bg-paper-high">
              <div
                className="h-full rounded-full bg-crimson transition-all duration-300"
                style={{ width: `${Math.max(4, submission?.progress ?? 0)}%` }}
              />
            </div>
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
              {tab.id === 'overview' && !demoMode && submission?.results?.length > 0 && (
                <span className="rounded-full bg-paper-high px-2 py-0.5 font-mono text-[11px] text-ink-muted">
                  {submission.results.length}
                </span>
              )}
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
          ) : fetchState === 'loading' ? (
            <div className="flex flex-col items-center justify-center gap-3 rounded-2xl border border-line bg-paper-raised p-10 text-center">
              <Loader2 className="h-6 w-6 animate-spin text-crimson" aria-hidden="true" />
              <p className="text-sm font-semibold text-ink">Connecting to live analysis stream…</p>
            </div>
          ) : fetchState === 'error' || fetchState === 'not_found' ? (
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
                    {errorDetail || `Could not load analysis summary for ${id}.`}
                  </p>
                </div>
              </div>
              <button type="button" onClick={retry} className="btn btn-primary btn-sm">
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                Retry
              </button>
            </div>
          ) : submission?.results?.length > 0 ? (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              {submission.results.map((result) => (
                <article
                  key={result.tool}
                  className="rounded-xl border border-line bg-paper-raised p-4 transition-colors hover:border-crimson/40"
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
                  ? `Analysis for ${id} is currently ${submission?.status}. Tool cards will appear here live as each analyzer finishes.`
                  : submission?.status === 'expired'
                    ? `Submission ${id} has expired and its results are no longer available.`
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

  return (
    <>
      {rateLimit?.retryArtifact && <RateLimitedPage limit={rateLimit} onRetry={retry} />}
      {result}
    </>
  );
}
