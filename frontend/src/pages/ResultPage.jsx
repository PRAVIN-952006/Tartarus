import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { ArrowLeft, Layers, LayoutList } from 'lucide-react';
import BitPlaneViewer from '../components/BitPlaneViewer';
import { usePageTitle } from '../hooks/usePageTitle';
import { ROUTES } from '../lib/routes';

const RESULT_TABS = [
  { id: 'overview', label: 'Overview', icon: LayoutList },
  { id: 'bit-planes', label: 'Bit planes', icon: Layers },
];

export default function ResultPage() {
  const { id } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  usePageTitle(`Result ${id}`);

  const tabParam = searchParams.get('tab');
  const activeTab = RESULT_TABS.some((t) => t.id === tabParam) ? tabParam : 'bit-planes';

  const [submission, setSubmission] = useState(null);
  const [fetchState, setFetchState] = useState('loading');
  const tabRefs = useRef([]);

  useEffect(() => {
    if (!id) return undefined;
    const controller = new AbortController();

    async function loadSubmission() {
      try {
        const res = await fetch(`/api/submissions/${encodeURIComponent(id)}`, {
          signal: controller.signal,
        });
        if (!res.ok) {
          setSubmission(null);
          setFetchState('preview');
          return;
        }
        const data = await res.json();
        setSubmission(data);
        setFetchState('loaded');
      } catch (err) {
        if (err?.name === 'AbortError') return;
        setSubmission(null);
        setFetchState('preview');
      }
    }

    loadSubmission();
    return () => controller.abort();
  }, [id]);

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

  const handleTabKeyDown = (e, index) => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
    e.preventDefault();
    const delta = e.key === 'ArrowRight' ? 1 : -1;
    const nextIndex = (index + delta + RESULT_TABS.length) % RESULT_TABS.length;
    handleSelectTab(RESULT_TABS[nextIndex].id);
    tabRefs.current[nextIndex]?.focus();
  };

  const statusLabel =
    fetchState === 'loaded' && submission?.status
      ? submission.status
      : fetchState === 'loading'
        ? 'loading'
        : 'preview';

  return (
    <section className="space-y-6">
      {/* Header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-block rounded-full bg-paper-high px-3 py-1 text-xs font-semibold uppercase tracking-wide text-ink">
              Analysis Result
            </span>
            <span className="inline-block rounded-full border border-line bg-paper-raised px-2.5 py-0.5 font-mono text-xs text-ink-muted">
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

        <Link to={ROUTES.UPLOAD} className="btn btn-outline btn-sm self-start sm:self-auto">
          <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
          New upload
        </Link>
      </div>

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
          {submission?.results?.length > 0 ? (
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
                Steganalysis tool cards, hex inspection, and extracted downloads for analysis ID{' '}
                <span className="font-mono font-medium text-ink">{id}</span> will appear here once
                the backend worker finishes. Switch to the{' '}
                <button
                  type="button"
                  onClick={() => handleSelectTab('bit-planes')}
                  className="cursor-pointer font-semibold text-crimson underline underline-offset-2"
                >
                  Bit planes
                </button>{' '}
                tab to browse all 32 bit planes and colour remaps.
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
          <BitPlaneViewer toolResult={bitPlanesResult} submissionId={id} />
        </div>
      )}
    </section>
  );
}
