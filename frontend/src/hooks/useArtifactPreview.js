import { useEffect, useState } from 'react';

// A retry belongs to one mounted preview. Switching files or submissions cancels it.
export function useArtifactPreview(href, load, onRateLimit) {
  const [preview, setPreview] = useState(null);
  useEffect(() => {
    if (!href) return;
    const controller = new AbortController();
    const { signal } = controller;
    let url;
    let pending = false;

    async function read() {
      if (signal.aborted || pending) return;
      pending = true;
      try {
        const value = await load(href, signal);
        if (signal.aborted) return;
        if (value instanceof Blob) url = URL.createObjectURL(value);
        setPreview({ href, data: url ?? value });
      } catch (error) {
        if (signal.aborted) return;
        if (error.rateLimit && onRateLimit?.(error.rateLimit, read)) return;
        // A simultaneous 429 may already own the shared retry button.
        setPreview({ href, retry: read, limited: Boolean(error.rateLimit) });
      } finally {
        pending = false;
      }
    }

    read();
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [href, load, onRateLimit]);
  return preview?.href === href ? preview : null;
}
