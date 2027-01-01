import { useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowRight, FileImage, Radio, Upload } from 'lucide-react';
import BrushProgressLoader from './BrushProgressLoader';
import { useArtifactPreview } from '../hooks/useArtifactPreview';
import { fetchPlaneBlob } from './bitPlaneHelpers';
import { POLL_INTERVAL_MS } from '../hooks/useSubmission';
import CopyButton from './CopyButton';
import { planePreview } from './resultHelpers';
import { ROUTES } from '../lib/routes';

const connectionLabels = {
  sse: 'Live SSE',
  reconnecting: 'Reconnecting…',
  polling: `Polling (${POLL_INTERVAL_MS / 1000}s)`,
};

function readThumbnail(src, signal) {
  return fetchPlaneBlob(src, 'result preview', signal);
}

function Thumbnail({ src, alt, children, onRateLimit }) {
  const preview = useArtifactPreview(src, readThumbnail, onRateLimit);
  const [failed, setFailed] = useState(null);
  if (preview?.limited) {
    return (
      <button
        type="button"
        className="btn btn-ghost btn-sm"
        aria-label={`Retry preview for ${alt}`}
        onClick={preview.retry}
      >
        Retry preview
      </button>
    );
  }
  if (!preview?.data || failed === src) return children;
  return <img src={preview.data} alt={alt} title={alt} onError={() => setFailed(src)} />;
}

function Capture({ result, id, openPlanes, connectionMode, onRateLimit }) {
  const { tools, flags, planes, verdict, pending, completed, total, progress } = result;
  const found = tools.filter((tool) => tool.status === 'found');
  const problems = tools.filter((tool) => ['error', 'timeout'].includes(tool.status));
  const [index, setIndex] = useState(0);
  const current = Math.min(index, flags.length - 1);
  const flag = flags[current];
  const captured = verdict === 'Flag found' || verdict === 'Flags found';
  const sources = flag
    ? tools.filter((tool) => tool.flags.includes(flag) || tool.weak.includes(flag))
    : found;
  const preview = planePreview(id, planes, 'r_bit_0');
  const skipped = tools.filter((tool) => tool.status === 'skipped').length;
  let detail = '';
  if (pending) {
    detail = total
      ? `${completed} of ${total} tools finished · ${progress}%`
      : 'Waiting for the analysis worker…';
  } else if (problems.length) {
    detail = `${problems.length} ${problems.length === 1 ? 'tool' : 'tools'} did not finish successfully.`;
  } else if (skipped && skipped < total && tools.length === total && !sources.length) {
    detail = `${skipped} of ${total} tools skipped.`;
  } else if (total && (!sources.length || tools.length < total)) {
    detail = `${tools.length} of ${total} tool reports available.`;
  }

  let seal = verdict;
  if (captured) seal = 'Captured';
  else if (verdict === 'Findings detected') seal = 'Found';
  let tone = 'skipped';
  if (pending || verdict === 'Partial results') tone = 'timeout';
  else if (verdict === 'Analysis failed') tone = 'error';
  else if (flag || found.length) tone = 'found';
  else if (verdict === 'Nothing found') tone = 'nothing';

  return (
    <section className="capture" aria-label="Overall verdict" data-status={tone}>
      {pending ? (
        <BrushProgressLoader completedTools={completed} totalTools={total} progress={progress} size={156} />
      ) : (
        <div className="result-seal" aria-hidden="true">
          <span>{seal}</span>
          <small>
            {sources.length || completed} of {total} tools
          </small>
        </div>
      )}
      <div className="min-w-0">
        <h2 aria-live="polite">
          {verdict}
          {pending && connectionLabels[connectionMode] && (
            <span className="inline-flex items-center gap-1 rounded-full bg-paper-high px-3 py-1 font-mono text-xs text-ink">
              <Radio
                size={14}
                className={connectionMode === 'sse' ? 'text-green' : 'text-gold'}
                aria-hidden="true"
              />
              {connectionLabels[connectionMode]}
            </span>
          )}
          {captured && (
            <span className="result-stamp" data-status="found" aria-hidden="true">
              Captured
            </span>
          )}
        </h2>
        {flag && (
          <div className="result-flag">
            <code aria-live="polite">{flag}</code>
            <CopyButton key={flag} className="btn btn-primary btn-sm" label="Copy flag" text={flag}>
              Copy
            </CopyButton>
          </div>
        )}
        {flags.length > 1 && (
          <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              aria-label="Previous flag"
              onClick={() => setIndex((current + flags.length - 1) % flags.length)}
            >
              Previous
            </button>
            <span role="status">
              {current + 1} of {flags.length}
            </span>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              aria-label="Next flag"
              onClick={() => setIndex((current + 1) % flags.length)}
            >
              Next
            </button>
            <CopyButton className="btn btn-ghost btn-sm" label="Copy all flags" text={() => flags.join('\n')}>
              Copy all flags
            </CopyButton>
          </div>
        )}
        <p className="mt-2.5 text-[13.5px] text-ink-muted" aria-live="polite">
          {sources.length > 0 && (
            <>
              Reported by <code className="text-ink">{sources.map((tool) => tool.name).join(', ')}</code>
              .{' '}
            </>
          )}
          {detail}
        </p>
      </div>
      {preview && (
        <div className="plane-lead">
          <Thumbnail src={preview} alt="Red channel, bit 0" onRateLimit={onRateLimit} />
          <strong>Inspect plane R0</strong>
          <p>Check the lowest bit of the red channel for text or patterns the tools may have missed.</p>
          <button type="button" onClick={openPlanes}>
            Open bit planes <ArrowRight size={15} aria-hidden="true" />
          </button>
        </div>
      )}
    </section>
  );
}

export default function ResultSummary({ result, id, filename, tab, openPlanes, connectionMode, onRateLimit }) {
  const { file, planes } = result;
  const { mime, size, sha256 } = file;
  const { width, height } = planes?.raw.output?.meta || {};
  return (
    <>
      <header className="result-head">
        <div className="result-image">
          <Thumbnail
            src={planePreview(id, planes, 'r_bit_7')}
            alt="Red channel, bit 7"
            onRateLimit={onRateLimit}
          >
            <FileImage size={32} aria-hidden="true" />
          </Thumbnail>
        </div>
        <div className="min-w-0">
          <h1 className="truncate" title={filename}>
            {filename}
          </h1>
          <div className="result-meta">
            <span>{mime}</span>
            {Number.isInteger(width) && Number.isInteger(height) && (
              <span>
                {width} × {height}
              </span>
            )}
            <span className="font-mono">{size}</span>
            <span>
              <span className="text-ink-muted">SHA-256</span>
              {sha256 ? (
                <>
                  <code title={sha256}>
                    <span aria-hidden="true">
                      {sha256.slice(0, 8)}…{sha256.slice(-6)}
                    </span>
                    <span className="sr-only">{sha256}</span>
                  </code>
                  <CopyButton className="hash-copy" label="Copy SHA-256" text={sha256} />
                </>
              ) : (
                'Unavailable'
              )}
            </span>
          </div>
        </div>
        <div className="result-actions">
          <Link to={ROUTES.UPLOAD} className="btn btn-outline btn-sm">
            <Upload size={15} aria-hidden="true" />
            New image
          </Link>
          <CopyButton
            className="btn btn-secondary btn-sm"
            label="Copy share link"
            text={() => window.location.origin + window.location.pathname + (tab ? '?tab=' + tab : '')}
          >
            Copy share link
          </CopyButton>
        </div>
      </header>
      <Capture
        result={result}
        id={id}
        openPlanes={openPlanes}
        connectionMode={connectionMode}
        onRateLimit={onRateLimit}
      />
    </>
  );
}
