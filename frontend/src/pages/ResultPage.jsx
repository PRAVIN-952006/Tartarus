import { useLayoutEffect, useMemo, useRef } from 'react';
import { Link, useLocation, useParams, useSearchParams } from 'react-router-dom';
import { motion as Motion, MotionConfig, useReducedMotion } from 'motion/react';
import { FlaskConical, Loader2, RefreshCw } from 'lucide-react';
import { usePageTitle } from '../hooks/usePageTitle';
import { useSubmission } from '../hooks/useSubmission';
import { ROUTES } from '../lib/routes';
import RateLimitedPage from './RateLimitedPage';
import ResultSummary from '../components/ResultSummary';
import { FilesPanel, PlanesPanel, ToolsPanel } from '../components/ResultPanels';
import HexPanel from '../components/HexPanel';
import { normalizeSubmission, uploadFilename } from '../components/resultHelpers';
import '../styles/results.css';

const tabs = [
  { id: 'tools', label: 'Tools', Panel: ToolsPanel },
  { id: 'bit-planes', label: 'Bit planes', Panel: PlanesPanel },
  { id: 'hex', label: 'Hex', Panel: HexPanel },
  { id: 'files', label: 'Files', Panel: FilesPanel },
];
const ease = [0.16, 1, 0.3, 1];

function ResultViews({ id, submission, connectionMode, demo, setDemo, onRateLimit, suspended }) {
  const { state } = useLocation();
  const [params, setParams] = useSearchParams();
  const refs = useRef([]);
  const reduced = useReducedMotion();
  const result = useMemo(() => normalizeSubmission(submission, id), [submission, id]);
  const selected = tabs.find((tab) => tab.id === params.get('tab')) ?? tabs[demo ? 1 : 0];
  const counts = [result.tools.length, demo ? 32 : result.planeCount, null, result.files.length];

  const wasSuspended = useRef(false);
  useLayoutEffect(() => {
    if (wasSuspended.current && !suspended && document.activeElement === document.body) {
      const panel = document.getElementById('panel-' + selected.id);
      const target = panel?.querySelector('select') ?? refs.current[tabs.indexOf(selected)];
      target?.focus();
    }
    wasSuspended.current = suspended;
  }, [suspended, selected]);

  function select(index) {
    const next = new URLSearchParams(params);
    next.set('tab', tabs[index].id);
    setParams(next, { replace: true, state });
    refs.current[index].focus();
  }

  function onKeyDown(event, index) {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const keys = {
      ArrowRight: (index + 1) % tabs.length,
      ArrowLeft: (index + tabs.length - 1) % tabs.length,
      Home: 0,
      End: tabs.length - 1,
    };
    const next = /^[1-4]$/.test(event.key) ? Number(event.key) - 1 : keys[event.key];
    if (!Number.isInteger(next)) return;
    event.preventDefault();
    select(next);
  }

  const openPlanes = () => select(1);
  return (
    <>
      {demo ? (
        <header className="flex flex-wrap items-center justify-between gap-3">
          <h1>Bit-plane demo</h1>
          <button type="button" className="btn btn-outline btn-sm" onClick={() => setDemo(false)}>
            View submission
          </button>
        </header>
      ) : (
        <ResultSummary
          result={result}
          filename={uploadFilename(state, id, submission)}
          tab={params.get('tab') === selected.id ? selected.id : null}
          id={id}
          openPlanes={openPlanes}
          connectionMode={connectionMode}
          onRateLimit={onRateLimit}
        />
      )}

      <div className="result-views">
        <div role="tablist" aria-label="Result views">
          {tabs.map((tab, i) => (
            <button
              type="button"
              key={tab.id}
              id={'tab-' + tab.id}
              role="tab"
              ref={(node) => {
                refs.current[i] = node;
              }}
              aria-controls={'panel-' + tab.id}
              aria-selected={selected === tab}
              tabIndex={selected === tab ? 0 : -1}
              onClick={() => select(i)}
              onKeyDown={(e) => onKeyDown(e, i)}
            >
              {selected === tab && (
                <Motion.span
                  className="tab-indicator"
                  aria-hidden="true"
                  layoutId={reduced ? undefined : 'result-indicator'}
                  transition={{ duration: reduced ? 0 : 0.42, ease }}
                />
              )}
              {tab.label}
              {counts[i] > 0 && <span className="tab-count">{counts[i]}</span>}
            </button>
          ))}
        </div>
        <span className="tab-hint" aria-hidden="true">
          Switch views{' '}
          {tabs.map((tab, i) => (
            <kbd key={tab.id}>{i + 1}</kbd>
          ))}
        </span>
      </div>

      {tabs.map((tab) => (
        <div
          key={tab.id}
          role="tabpanel"
          id={'panel-' + tab.id}
          aria-labelledby={'tab-' + tab.id}
          tabIndex={0}
          hidden={selected.id !== tab.id}
        >
          {selected.id === tab.id && (
            <Motion.div
              initial={reduced ? false : { opacity: 0, x: 18 }}
              animate={{ opacity: 1, x: 0 }}
              transition={{ duration: reduced ? 0 : 0.46, ease }}
            >
              <tab.Panel
                result={result}
                id={id}
                demo={demo}
                openPlanes={openPlanes}
                onExitDemo={() => setDemo(false)}
                onRateLimit={onRateLimit}
                suspended={suspended}
              />
            </Motion.div>
          )}
        </div>
      ))}
      {!demo && (
        <button className="btn btn-ghost btn-sm mt-6" type="button" onClick={() => setDemo(true)}>
          <FlaskConical size={15} aria-hidden="true" />
          Bit-plane demo
        </button>
      )}
    </>
  );
}

function Submission({ id, demo }) {
  const { state } = useLocation();
  const [, setParams] = useSearchParams();
  const {
    submission, fetchState, connectionMode, errorDetail, transientNotice, rateLimit, reportReadLimit, retry,
  } = useSubmission(id, { enabled: !demo });

  function setDemo(enabled) {
    setParams(
      (params) => {
        const next = new URLSearchParams(params);
        if (enabled) {
          next.set('demo', '1');
          next.set('tab', 'bit-planes');
        } else next.delete('demo');
        return next;
      },
      { replace: true, state },
    );
  }

  if (rateLimit && !rateLimit.retryArtifact) {
    return <RateLimitedPage limit={rateLimit} onRetry={retry} />;
  }

  const expired = submission?.status === 'expired';
  const title = expired
    ? 'Submission expired'
    : fetchState === 'not_found'
      ? 'Submission not found'
      : 'Could not load submission';

  // Keep the selected artifact and viewer state mounted during the cooldown.
  const content = (
    <section className="result-page" hidden={Boolean(rateLimit)}>
      {transientNotice && (
        <div
          role="status"
          className="mb-6 flex flex-wrap items-center justify-between gap-3 rounded-xl bg-paper-high p-4 text-sm"
        >
          {transientNotice}
          <button type="button" className="btn btn-outline btn-sm" onClick={retry}>
            Retry now
          </button>
        </div>
      )}
      {demo || (fetchState === 'loaded' && !expired) ? (
        <ResultViews
          id={id}
          submission={submission}
          connectionMode={connectionMode}
          demo={demo}
          setDemo={setDemo}
          onRateLimit={reportReadLimit}
          suspended={Boolean(rateLimit)}
        />
      ) : fetchState === 'loading' ? (
        <p role="status" className="flex items-center gap-3">
          <Loader2 className="text-crimson motion-safe:animate-spin" aria-hidden="true" />
          Loading submission results…
        </p>
      ) : (
        <div role="alert" className="space-y-4 rounded-2xl bg-paper-raised p-6">
          <h1 className="font-display text-3xl">{title}</h1>
          <p className="text-ink-muted">
            {expired ? 'Upload the image again to run a new analysis.' : errorDetail}
          </p>
          <div className="flex flex-wrap gap-2">
            {!expired && (
              <button type="button" className="btn btn-primary btn-sm" onClick={retry}>
                <RefreshCw size={15} aria-hidden="true" />
                Retry
              </button>
            )}
            <Link to={ROUTES.UPLOAD} className="btn btn-outline btn-sm">
              New upload
            </Link>
            <button type="button" className="btn btn-ghost btn-sm" onClick={() => setDemo(true)}>
              Open demo mode
            </button>
          </div>
        </div>
      )}
    </section>
  );
  return (
    <>
      {rateLimit && <RateLimitedPage limit={rateLimit} onRetry={retry} />}
      {content}
    </>
  );
}

export default function ResultPage() {
  const { id } = useParams();
  const [params] = useSearchParams();
  const demo = params.get('demo') === '1';
  usePageTitle('Result ' + id);
  return (
    <MotionConfig reducedMotion="user">
      <Submission key={id + ':' + demo} id={id} demo={demo} />
    </MotionConfig>
  );
}
