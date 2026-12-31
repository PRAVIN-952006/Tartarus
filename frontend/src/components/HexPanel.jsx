import { useEffect, useState } from 'react';

const LIMIT = 4096;

function Preview({ href }) {
  const [message, setMessage] = useState('Loading bytes…');
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;

    async function read() {
      const response = await fetch(href, { signal, headers: { Range: 'bytes=0-' + (LIMIT - 1) } });
      if (signal.aborted) return;
      if (!response.ok) throw new Error('Artifact unavailable');
      // A server may ignore Range. Never buffer the entire artifact.
      const reader = response.body.getReader();
      const bytes = [];
      while (bytes.length < LIMIT) {
        const { done, value } = await reader.read();
        if (signal.aborted) return;
        if (done) break;
        bytes.push(...value.subarray(0, LIMIT - bytes.length));
      }
      const rows = [];
      for (let i = 0; i < bytes.length; i += 16) {
        const row = bytes.slice(i, i + 16);
        const hex = row.map((b) => b.toString(16).padStart(2, '0')).join(' ');
        const ascii = row.map((b) => (b >= 32 && b < 127 ? String.fromCharCode(b) : '.')).join('');
        rows.push(i.toString(16).padStart(8, '0') + '   ' + hex.padEnd(47) + '   ' + ascii);
      }
      setMessage(rows.join('\n') || 'Empty file');
      controller.abort();
    }

    read().catch(() => {
      if (!signal.aborted)
        setMessage('Could not read this file. Choose another file or retry from the Files tab.');
    });
    return () => controller.abort();
  }, [href]);
  return (
    <pre className="tool-output mt-4" tabIndex={0} role="region" aria-label="Hex preview">
      {message}
    </pre>
  );
}

export default function HexPanel({ result }) {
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
          {result.files.some((file) => file.href === href) && <Preview key={href} href={href} />}
        </>
      )}
    </div>
  );
}
