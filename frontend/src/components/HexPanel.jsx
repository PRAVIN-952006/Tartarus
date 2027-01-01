import { useState } from 'react';
import { useArtifactPreview } from '../hooks/useArtifactPreview';
import { readHexPreview } from './hexPreview';

function Preview({ href, onRateLimit }) {
  const preview = useArtifactPreview(href, readHexPreview, onRateLimit);
  if (preview?.retry) {
    return (
      <div className="mt-4 flex flex-wrap items-center gap-2" role="alert">
        Could not read this file.
        <button type="button" className="btn btn-outline btn-sm" onClick={preview.retry}>
          Retry preview
        </button>
      </div>
    );
  }
  return (
    <pre className="tool-output mt-4" tabIndex={0} role="region" aria-label="Hex preview">
      {preview?.data ?? 'Loading bytes…'}
    </pre>
  );
}

export default function HexPanel({ result, onRateLimit, suspended }) {
  const [href, setHref] = useState('');
  return (
    <div className="rounded-xl bg-paper-raised p-5">
      <h2 className="text-xl">Hex preview</h2>
      {!result.files.length ? (
        <p className="mt-2 text-sm text-ink-muted">No artifacts are available to inspect.</p>
      ) : (
        <>
          <label className="mt-3 block text-sm">
            View the first 4 KB of an analyzer file
            <select
              className="mt-2 block w-full rounded-lg border border-line bg-paper-high p-2"
              disabled={suspended}
              value={href}
              onChange={(e) => setHref(e.target.value)}
            >
              <option value="">Choose a file</option>
              {result.files.map((file) => (
                <option key={file.href} value={file.href}>
                  {file.path}
                </option>
              ))}
            </select>
          </label>
          {result.files.some((file) => file.href === href) && (
            <Preview key={href} href={href} onRateLimit={onRateLimit} />
          )}
        </>
      )}
    </div>
  );
}
