const POLL_MS = 2000;
const MAX_RETRIES = 5;
const STATUSES = new Set(['queued', 'running', 'done', 'completed', 'failed', 'expired']);

// Schedule only after the previous response has settled, including its body.
export function watchSubmission(id, onUpdate, env = globalThis) {
  let disposed = false;
  let activeController;
  let timer;
  let failures = 0;

  function schedule(delay) {
    if (!disposed) timer = env.setTimeout(poll, delay);
  }

  function retry(detail) {
    if (failures === MAX_RETRIES) {
      return onUpdate({ state: 'error', detail: `${detail} Automatic retries exhausted.` });
    }
    const delay = Math.min(POLL_MS * 2 ** failures, 16000);
    failures += 1;
    onUpdate({ notice: `${detail} Retrying in ${delay / 1000}s (${failures}/${MAX_RETRIES})…` });
    schedule(delay);
  }

  async function poll() {
    if (disposed) return;
    const controller = new AbortController();
    activeController = controller;
    let response;
    let data;
    try {
      response = await env.fetch(`/api/submissions/${encodeURIComponent(id)}`, {
        signal: controller.signal,
      });
      if (disposed || activeController !== controller) return;
      data = await response.json();
      if (disposed || activeController !== controller) return;
    } catch (error) {
      if (disposed || activeController !== controller) return;
      if (!response || (response.ok && error instanceof TypeError)) {
        return retry(error?.message || 'Temporary network error.');
      }
      // Non-JSON error pages still carry an actionable HTTP status.
    }

    if (!response.ok) {
      const { status } = response;
      const detail =
        typeof data?.detail === 'string' && data.detail.trim()
          ? data.detail
          : `Server returned HTTP ${status}.`;
      if (status === 408 || status === 429 || status >= 500) return retry(detail);
      const state = status === 404 ? 'not_found' : status === 410 ? 'expired' : 'error';
      return onUpdate({ state, detail });
    }

    if (
      !STATUSES.has(data?.status) ||
      (data.submission_id != null && data.submission_id !== id) ||
      (data.results != null && !Array.isArray(data.results))
    ) {
      return onUpdate({ state: 'error', detail: 'Invalid response for this submission.' });
    }
    if (data.status === 'expired') {
      return onUpdate({ state: 'expired', detail: 'This submission has expired.' });
    }
    failures = 0;
    onUpdate({ state: 'loaded', submission: data });
    if (data.status === 'queued' || data.status === 'running') schedule(POLL_MS);
  }

  poll();
  return () => {
    disposed = true;
    env.clearTimeout(timer);
    activeController?.abort();
  };
}
