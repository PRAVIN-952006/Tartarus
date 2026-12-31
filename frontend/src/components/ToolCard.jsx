import { useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Check, ChevronDown, ChevronUp, Clock, Download, Layers, X } from 'lucide-react';
import { AnimatePresence, motion as Motion, useReducedMotion } from 'motion/react';
import CopyButton from './CopyButton';
import { highlightParts, outputPages } from './resultHelpers';

const titles = {
  binwalk: 'Embedded files',
  bitplanes: 'Bit planes',
  exiftool: 'Metadata',
  file: 'File type',
  file_size: 'File size',
  outguess: 'Embedded data',
  png_chunks: 'PNG chunks',
  pngcheck: 'Chunks and CRCs',
  steghide: 'Passphrase extract',
  strings: 'Readable text',
  zsteg: 'LSB patterns',
};

const icons = { found: Check, nothing: Check, error: X, timeout: Clock };

function Highlighted({ value, highlights, spans }) {
  return highlightParts(value, highlights, spans).map((part, i) =>
    i % 2 ? <mark key={i}>{part}</mark> : part,
  );
}

function Output({ tool }) {
  const { output, name, highlights, flags, weak } = tool;
  const pages = useMemo(() => outputPages(output, highlights), [output, highlights]);
  const [index, setIndex] = useState(0);
  const current = Math.min(index, pages.length - 1);
  const hits = useMemo(() => {
    if (pages.length < 2 || (!flags.length && !weak.length)) return [];
    const values = new Set([...flags, ...weak]);
    return pages.flatMap(({ lines, spans }, page) => {
      const parts = highlightParts(lines.join('\n'), highlights, spans);
      const flag = parts.find((part, i) => i % 2 && values.has(part));
      return flag ? [{ page, flag }] : [];
    });
  }, [pages, highlights, flags, weak]);
  const hit = hits.find((item) => item.page > current) ?? hits[0];
  const region = useRef(null);
  const jumping = useRef(null);

  useLayoutEffect(() => {
    const flag = jumping.current;
    if (!flag) return;
    jumping.current = null;
    region.current.focus({ preventScroll: true });
    const match = Array.from(region.current.querySelectorAll('mark')).find(
      (mark) => mark.textContent === flag,
    );
    match?.scrollIntoView({ block: 'center', inline: 'center' });
  }, [current]);

  const { first, lines, spans } = pages[current];
  const numbers = lines.map((_, i) => first + i).join('\n');

  return (
    <>
      <pre
        key={current}
        ref={region}
        className="tool-output"
        tabIndex={0}
        role="region"
        aria-label={name + ' output'}
      >
        <span className="select-none" aria-hidden="true">
          {numbers}
        </span>
        <code>
          <Highlighted value={lines.join('\n')} highlights={highlights} spans={spans} />
        </code>
      </pre>
      {pages.length > 1 && (
        <div className="mt-2 flex flex-wrap items-center justify-between gap-1 text-xs">
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            disabled={!current}
            onClick={() => setIndex(current - 1)}
          >
            Previous
          </button>
          {hit && hit.page !== current && (
            <button
              type="button"
              className="text-crimson underline"
              onClick={() => {
                jumping.current = hit.flag;
                setIndex(hit.page);
              }}
            >
              Go to flag
            </button>
          )}
          <span role="status">
            Page {current + 1} of {pages.length}
          </span>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            disabled={current === pages.length - 1}
            onClick={() => setIndex(current + 1)}
          >
            Next
          </button>
        </div>
      )}
    </>
  );
}

export default function ToolCard({ tool, expanded, onToggle, openPlanes, download }) {
  const { name, summary, status, output, highlights, duration } = tool;
  const id = useId();
  const reduced = useReducedMotion();
  const Icon = icons[status];
  const Chevron = expanded ? ChevronUp : ChevronDown;
  const meta = tool.raw.output?.meta;
  const preview =
    Number.isInteger(meta?.total_lines) &&
    Number.isInteger(meta?.shown_lines) &&
    meta.total_lines > meta.shown_lines;
  const lead = summary.match(/^.*?[.!?](?=\s)/)?.[0] || '';
  const title = Object.hasOwn(titles, name) ? titles[name] : name;

  return (
    <article className="tool-card" aria-labelledby={id + '-title'} data-status={status}>
      <header className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <h3 id={id + '-title'}>{title}</h3>
          {title !== name && <code className="text-[12.5px] text-ink-muted">{name}</code>}
        </div>
        <span className="result-stamp" data-status={status}>
          {Icon && <Icon size={13} strokeWidth={2.6} aria-hidden="true" />}
          {status}
        </span>
      </header>
      {summary && (
        <p>
          {lead && (
            <strong className="font-[560] text-ink">
              <Highlighted value={lead} highlights={highlights} />
            </strong>
          )}
          <Highlighted value={summary.slice(lead.length)} highlights={highlights} />
        </p>
      )}
      {output && (
        <div id={id} inert={!expanded}>
          <AnimatePresence initial={false}>
            {expanded && (
              <Motion.div
                initial={{ height: 0, opacity: 0 }}
                animate={{ height: 'auto', opacity: 1 }}
                exit={{ height: 0, opacity: 0 }}
                transition={{ duration: reduced ? 0 : 0.26, ease: [0.16, 1, 0.3, 1] }}
                className="overflow-hidden"
              >
                <div className="pt-3">
                  <Output tool={tool} />
                  {preview && (
                    <p className="mt-2 text-xs text-ink-muted">
                      Preview of {meta.shown_lines} of {meta.total_lines} lines.
                    </p>
                  )}
                </div>
              </Motion.div>
            )}
          </AnimatePresence>
        </div>
      )}
      <footer className="mt-3 flex flex-wrap items-center gap-x-2 gap-y-1">
        {output && (
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            aria-expanded={expanded}
            aria-controls={id}
            aria-label={(expanded ? 'Hide' : 'Show') + ' output for ' + name}
            onClick={onToggle}
          >
            <Chevron size={15} aria-hidden="true" />
            {expanded ? 'Hide' : 'Show'} output
          </button>
        )}
        {output && expanded && (
          <CopyButton
            className="btn btn-ghost btn-sm"
            label={(preview ? 'Copy preview for ' : 'Copy output for ') + name}
            text={output}
          >
            {preview ? 'Copy preview' : 'Copy output'}
          </CopyButton>
        )}
        {openPlanes && (
          <button type="button" className="btn btn-ghost btn-sm" onClick={openPlanes}>
            <Layers size={15} aria-hidden="true" />
            Open bit planes
          </button>
        )}
        {download && (
          <a className="btn btn-ghost btn-sm" href={download.href} download>
            <Download size={15} aria-hidden="true" />
            {preview ? 'Full output' : 'Download file'}
          </a>
        )}
        {duration != null && (
          <span className="ml-auto font-mono text-[12.5px] text-ink-muted">
            {duration < 1000 ? duration + ' ms' : (duration / 1000).toFixed(1) + ' s'}
          </span>
        )}
      </footer>
    </article>
  );
}
