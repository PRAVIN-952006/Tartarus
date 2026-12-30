import { useCallback, useEffect, useState } from 'react';

export const TERMINAL_STATUSES = new Set(['done', 'completed', 'failed', 'expired']);
export const POLL_INTERVAL_MS = 2000;

const TRANSIENT_HTTP_STATUSES = new Set([408, 429]);
const MAX_BACKOFF_MS = 16000;
const MAX_TRANSIENT_RETRIES = 5;
const MAX_SSE_RECONNECT_ATTEMPTS = 2;

export function isTerminalStatus(status) {
  return TERMINAL_STATUSES.has(status);
}

function isTransientHttpStatus(status) {
  return status >= 500 || TRANSIENT_HTTP_STATUSES.has(status);
}

function normalizeResults(results) {
  if (!Array.isArray(results)) return [];
  const byTool = new Map();
  for (const item of results) {
    if (item && typeof item.tool === 'string' && item.tool.length > 0) {
      byTool.set(item.tool, item);
    }
  }
  return Array.from(byTool.values());
}

/**
 * Merge a full submission snapshot (from SSE `snapshot` or REST `GET /api/submissions/{id}`)
 * with any already-received tool results, preventing duplicates and missed tools on reconnect.
 */
export function mergeSubmissionSnapshot(current, snapshot) {
  if (!snapshot || typeof snapshot !== 'object') return current;

  const mergedByTool = new Map();
  if (Array.isArray(current?.results)) {
    for (const item of current.results) {
      if (item?.tool) mergedByTool.set(item.tool, item);
    }
  }
  if (Array.isArray(snapshot.results)) {
    for (const item of snapshot.results) {
      if (item?.tool) mergedByTool.set(item.tool, item);
    }
  }

  const results = Array.from(mergedByTool.values());
  const completedTools = Math.max(
    typeof snapshot.completed_tools === 'number' ? snapshot.completed_tools : 0,
    results.length,
  );
  const totalTools = Math.max(
    typeof snapshot.total_tools === 'number' ? snapshot.total_tools : 0,
    completedTools,
  );

  return {
    ...(current || {}),
    ...snapshot,
    completed_tools: completedTools,
    total_tools: totalTools,
    results,
  };
}

/**
 * Merge a single `tool_finished` SSE event into the current submission state,
 * deduplicating by `result.tool`.
 */
export function mergeToolResult(current, payload) {
  if (!payload || typeof payload !== 'object') return current;

  const base = current || {
    submission_id: payload.submission_id,
    status: payload.status || 'running',
    progress: payload.progress ?? 0,
    completed_tools: 0,
    total_tools: payload.total_tools ?? 0,
    results: [],
  };

  const existing = normalizeResults(base.results);
  const nextResult = payload.result;
  let results = existing;

  if (nextResult && typeof nextResult.tool === 'string' && nextResult.tool.length > 0) {
    const idx = existing.findIndex((item) => item.tool === nextResult.tool);
    if (idx >= 0) {
      results = [...existing];
      results[idx] = nextResult;
    } else {
      results = [...existing, nextResult];
    }
  }

  const completedTools = Math.max(
    typeof payload.completed_tools === 'number' ? payload.completed_tools : 0,
    results.length,
  );
  const totalTools = Math.max(
    typeof payload.total_tools === 'number' ? payload.total_tools : base.total_tools ?? 0,
    completedTools,
  );

  return {
    ...base,
    submission_id: payload.submission_id ?? base.submission_id,
    status: payload.status ?? base.status,
    progress: typeof payload.progress === 'number' ? payload.progress : base.progress ?? 0,
    completed_tools: completedTools,
    total_tools: totalTools,
    results,
  };
}

/**
 * Merge a `progress`, `done`, `failed`, or `expired` SSE event without losing collected results.
 */
export function mergeProgressUpdate(current, payload) {
  if (!payload || typeof payload !== 'object') return current;

  const base = current || {
    submission_id: payload.submission_id,
    status: payload.status || 'queued',
    progress: 0,
    completed_tools: 0,
    total_tools: 0,
    results: [],
  };

  const results = normalizeResults(base.results);
  const completedTools =
    payload.status === 'expired'
      ? 0
      : Math.max(
          typeof payload.completed_tools === 'number'
            ? payload.completed_tools
            : base.completed_tools ?? 0,
          results.length,
        );
  const totalTools =
    payload.status === 'expired'
      ? 0
      : Math.max(
          typeof payload.total_tools === 'number' ? payload.total_tools : base.total_tools ?? 0,
          completedTools,
        );

  return {
    ...base,
    submission_id: payload.submission_id ?? base.submission_id,
    status: payload.status ?? base.status,
    progress: typeof payload.progress === 'number' ? payload.progress : base.progress ?? 0,
    completed_tools: completedTools,
    total_tools: totalTools,
    results: payload.status === 'expired' ? [] : results,
  };
}

function parseEventData(event) {
  try {
    return JSON.parse(event.data);
  } catch {
    return null;
  }
}

/**
 * Live submission hook:
 * - Connects to `GET /api/submissions/{id}/events` via EventSource (SSE) for real-time updates.
 * - Handles reconnects and recovers missed results via DB snapshots without duplicates.
 * - Automatically falls back to polling every 2s if SSE fails or is unsupported.
 * - Closes EventSource, timers, and in-flight requests on completion, unmount, or pagehide.
 */
export function useSubmission(submissionId, { enabled = true } = {}) {
  const [submission, setSubmission] = useState(null);
  const [fetchState, setFetchState] = useState('loading');
  const [connectionMode, setConnectionMode] = useState('idle');
  const [errorDetail, setErrorDetail] = useState('');
  const [transientNotice, setTransientNotice] = useState('');
  const [reloadNonce, setReloadNonce] = useState(0);

  const retry = useCallback(() => {
    setReloadNonce((n) => n + 1);
  }, []);

  useEffect(() => {
    if (!submissionId || !enabled) {
      return undefined;
    }

    let disposed = false;
    let isTerminal = false;
    let eventSource = null;
    let pollTimer = null;
    let activeController = null;
    let transientFailures = 0;
    let sseErrorCount = 0;
    let usingPollingFallback = false;

    const clearPollTimer = () => {
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
    };

    const closeEventSource = () => {
      if (eventSource !== null) {
        eventSource.close();
        eventSource = null;
      }
    };

    const teardownAll = () => {
      clearPollTimer();
      closeEventSource();
      activeController?.abort();
      activeController = null;
    };

    const schedulePoll = (delayMs = POLL_INTERVAL_MS) => {
      if (disposed) return;
      clearPollTimer();
      pollTimer = window.setTimeout(() => {
        if (!disposed) {
          fetchSnapshot({ isPoll: true });
        }
      }, delayMs);
    };

    const handleTransientFailure = (reason) => {
      transientFailures += 1;
      if (transientFailures <= MAX_TRANSIENT_RETRIES) {
        const backoffMs = Math.min(
          POLL_INTERVAL_MS * 2 ** (transientFailures - 1),
          MAX_BACKOFF_MS,
        );
        const seconds = Math.round(backoffMs / 1000);
        setTransientNotice(
          `${reason} Retrying automatically in ${seconds}s (attempt ${transientFailures}/${MAX_TRANSIENT_RETRIES})…`,
        );
        schedulePoll(backoffMs);
        return;
      }
      setTransientNotice('');
      setErrorDetail(`${reason} Automatic retries exhausted.`);
      setFetchState('error');
      setConnectionMode('closed');
    };

    const startPollingFallback = (notice) => {
      if (disposed || usingPollingFallback) return;
      usingPollingFallback = true;
      closeEventSource();
      setConnectionMode('polling');
      if (notice) {
        setTransientNotice(notice);
      }
      fetchSnapshot({ isPoll: true });
    };

    const openEventStream = () => {
      if (disposed || usingPollingFallback) return;
      if (typeof window === 'undefined' || typeof window.EventSource === 'undefined') {
        startPollingFallback('');
        return;
      }

      closeEventSource();
      const url = `/api/submissions/${encodeURIComponent(submissionId)}/events`;
      const source = new window.EventSource(url);
      eventSource = source;
      setConnectionMode('sse');

      source.addEventListener('snapshot', (event) => {
        if (disposed) return;
        const payload = parseEventData(event);
        if (!payload) return;
        sseErrorCount = 0;
        transientFailures = 0;
        setSubmission((prev) => mergeSubmissionSnapshot(prev, payload));
        setErrorDetail('');
        setTransientNotice('');
        setFetchState('loaded');
        setConnectionMode(isTerminalStatus(payload.status) ? 'closed' : 'sse');
        if (isTerminalStatus(payload.status)) {
          isTerminal = true;
          teardownAll();
        }
      });

      source.addEventListener('progress', (event) => {
        if (disposed) return;
        const payload = parseEventData(event);
        if (!payload) return;
        sseErrorCount = 0;
        setSubmission((prev) => mergeProgressUpdate(prev, payload));
        setFetchState('loaded');
        setTransientNotice('');
        setConnectionMode('sse');
      });

      source.addEventListener('tool_finished', (event) => {
        if (disposed) return;
        const payload = parseEventData(event);
        if (!payload) return;
        sseErrorCount = 0;
        setSubmission((prev) => mergeToolResult(prev, payload));
        setFetchState('loaded');
        setTransientNotice('');
        setConnectionMode('sse');
      });

      const handleTerminalEvent = (event) => {
        if (disposed) return;
        isTerminal = true;
        const payload = parseEventData(event);
        if (payload) {
          setSubmission((prev) => mergeProgressUpdate(prev, payload));
          setFetchState('loaded');
        }
        setTransientNotice('');
        setConnectionMode('closed');
        teardownAll();
      };

      source.addEventListener('done', handleTerminalEvent);
      source.addEventListener('failed', handleTerminalEvent);
      source.addEventListener('expired', handleTerminalEvent);

      source.onerror = () => {
        if (disposed || usingPollingFallback) return;
        sseErrorCount += 1;
        if (sseErrorCount <= MAX_SSE_RECONNECT_ATTEMPTS && source.readyState !== 2) {
          setConnectionMode('reconnecting');
          setTransientNotice('Live stream interrupted — reconnecting…');
          return;
        }
        startPollingFallback(
          'Live stream unavailable — switched to automatic 2s polling.',
        );
      };
    };

    async function fetchSnapshot({ isPoll = false } = {}) {
      if (!isPoll) {
        setFetchState('loading');
        setErrorDetail('');
        setTransientNotice('');
      }

      activeController?.abort();
      const controller = new AbortController();
      activeController = controller;

      try {
        const res = await fetch(`/api/submissions/${encodeURIComponent(submissionId)}`, {
          signal: controller.signal,
        });
        if (disposed) return;

        if (!res.ok) {
          let detail = `Server returned HTTP ${res.status}.`;
          try {
            const payload = await res.json();
            if (payload?.detail && typeof payload.detail === 'string') {
              detail = payload.detail;
            }
          } catch {
            // Keep default HTTP error text when response is not JSON.
          }

          if (isTransientHttpStatus(res.status)) {
            handleTransientFailure(detail);
            return;
          }

          teardownAll();
          setSubmission(null);
          setTransientNotice('');
          setErrorDetail(detail);
          setFetchState(res.status === 404 ? 'not_found' : 'error');
          setConnectionMode('closed');
          return;
        }

        const data = await res.json();
        if (disposed) return;

        transientFailures = 0;
        setSubmission((prev) => mergeSubmissionSnapshot(prev, data));
        setErrorDetail('');
        if (!usingPollingFallback) {
          setTransientNotice('');
        }
        setFetchState('loaded');

        if (isTerminalStatus(data?.status)) {
          isTerminal = true;
          setTransientNotice('');
          setConnectionMode('closed');
          teardownAll();
          return;
        }

        if (usingPollingFallback) {
          schedulePoll(POLL_INTERVAL_MS);
        } else if (eventSource === null) {
          openEventStream();
        }
      } catch (err) {
        if (disposed || err?.name === 'AbortError') return;
        handleTransientFailure(err?.message || 'Temporary network error.');
      }
    }

    const handleOffline = () => {
      if (disposed || isTerminal) return;
      teardownAll();
      setConnectionMode('reconnecting');
      setTransientNotice('Network offline — waiting to reconnect…');
    };

    const handleOnline = () => {
      if (disposed || isTerminal) return;
      sseErrorCount = 0;
      transientFailures = 0;
      setTransientNotice('Back online — syncing missed results…');
      fetchSnapshot({ isPoll: true });
    };

    const handlePageHide = () => {
      disposed = true;
      teardownAll();
    };

    window.addEventListener('offline', handleOffline);
    window.addEventListener('online', handleOnline);
    window.addEventListener('pagehide', handlePageHide);
    window.addEventListener('beforeunload', handlePageHide);

    fetchSnapshot({ isPoll: false });

    return () => {
      disposed = true;
      window.removeEventListener('offline', handleOffline);
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('pagehide', handlePageHide);
      window.removeEventListener('beforeunload', handlePageHide);
      teardownAll();
    };
  }, [submissionId, enabled, reloadNonce]);

  return {
    submission,
    fetchState,
    connectionMode: submissionId && enabled ? connectionMode : 'idle',
    errorDetail,
    transientNotice,
    retry,
  };
}
