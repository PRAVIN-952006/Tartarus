import { createElement, useEffect, useRef, useState } from 'react';
import { BookOpen, Flag, Terminal } from 'lucide-react';
import { Link } from 'react-router-dom';
import { ROUTES } from '../lib/routes';

const links = [
  [Flag, 'Revisit a previous result', 'History', ROUTES.HISTORY],
  [Terminal, 'Run the commands yourself', 'Cheatsheet', ROUTES.CHEATSHEET],
  [BookOpen, 'Learn a technique', 'Wiki', ROUTES.WIKI],
];

function describe(rule, reads) {
  const match = rule?.match(/^(\d+)\s*(?:\/|per)\s*(\d+)?\s*([a-z]+?)s?$/i);
  if (!match) return rule;
  const [, count, interval = '1', unit] = match;
  const noun = reads ? 'read' : 'upload';
  return `${count} ${noun}${count === '1' ? '' : 's'} every ${interval === '1' ? unit : interval + ' ' + unit + 's'}`;
}

export default function RateLimitedPage({ limit, onRetry }) {
  const headingRef = useRef(null);
  const [now, setNow] = useState(Date.now);
  const seconds = Math.max(0, Math.ceil((limit.until - now) / 1000));
  const waiting = seconds > 0;

  useEffect(() => {
    headingRef.current?.focus();
  }, []);

  useEffect(() => {
    if (!waiting) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [waiting]);

  const reads = limit.scope === 'reads';
  const time = new Date(limit.until).toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
  const countdown = [Math.floor(seconds / 60), seconds % 60]
    .map((n) => String(n).padStart(2, '0'))
    .join(':');

  return (
    <section className="grid items-center gap-7 md:grid-cols-[1fr_0.9fr] md:gap-12 md:pt-16">
      <div>
        <h1
          ref={headingRef}
          tabIndex={-1}
          className="text-[clamp(36px,5vw,52px)] leading-[1.07] font-bold tracking-[-0.04em]"
        >
          {waiting ? 'Slow down for a few minutes.' : 'You can try again now.'}
        </h1>
        {waiting ? (
          <p className="mt-4 text-[17px] text-ink-muted">
            {limit.rule && (
              <>
                Each visitor gets <strong className="text-ink">{describe(limit.rule, reads)}</strong> so
                the service stays available for everyone.{' '}
              </>
            )}
            Your next {reads ? 'result check' : 'upload'} opens at{' '}
            <strong className="text-ink tabular-nums">{time}</strong>.
          </p>
        ) : (
          <button type="button" className="btn btn-primary mt-6" onClick={onRetry}>
            Try again
          </button>
        )}
        <div className="mt-9 grid max-w-[460px] gap-2">
          <h2 className="mb-1 text-sm font-semibold text-ink-muted">
            {waiting ? 'While you wait' : 'Explore Tartarus'}
          </h2>
          {links.map(([Icon, title, label, to]) => (
            <Link
              key={to}
              to={to}
              className="flex items-center gap-3 rounded-xl border border-line bg-paper-raised px-3.5 py-3 text-sm sm:text-[15px] hover:bg-paper-high"
            >
              {createElement(Icon, {
                'aria-hidden': true,
                size: 18,
                className: 'shrink-0 text-crimson',
              })}
              {title}
              <span className="ml-auto text-xs sm:text-sm text-ink-muted">{label}</span>
            </Link>
          ))}
        </div>
      </div>
      <div className="relative order-first md:order-last grid place-items-center justify-self-center aspect-square w-full max-w-[220px] md:max-w-[340px]">
        <svg
          viewBox="0 0 200 200"
          aria-hidden="true"
          className="absolute inset-0 -rotate-90 text-crimson"
          stroke="currentColor"
          strokeLinecap="round"
          fill="none"
        >
          <path
            strokeWidth="9"
            strokeDasharray="700"
            strokeDashoffset="260"
            d="M 150 38 C 192 72, 190 146, 132 170 C 80 192, 22 162, 14 104 C 8 56, 52 14, 104 12 C 124 12, 138 18, 146 26"
          />
          <path
            strokeWidth="2"
            opacity=".45"
            d="M 150 45 C 186 78, 182 140, 130 162 C 82 182, 30 156, 22 104"
          />
        </svg>
        <div className="text-center" role="status" aria-live="polite">
          <div className="font-mono text-[40px] md:text-[60px] font-semibold tracking-tight tabular-nums">
            {countdown}
          </div>
          <div className="text-xs md:text-sm text-ink-muted">
            {waiting ? (reads ? 'until your next read' : 'until your next upload') : 'ready to retry'}
          </div>
        </div>
      </div>
    </section>
  );
}
