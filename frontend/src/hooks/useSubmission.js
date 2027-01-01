import { useCallback, useEffect, useRef, useState } from 'react';
import { parseRateLimit } from '../lib/rateLimit.js';

export const TERMINAL_STATUSES = new Set(['done', 'completed', 'failed', 'expired']);
export const POLL_INTERVAL_MS = 2000;
export const MAX_SSE_RECONNECT_ATTEMPTS = 2;
export const SSE_STABILITY_RESET_MS = 10000;

const TRANSIENT_HTTP_STATUSES = new Set([408]);
const MAX_BACKOFF_MS = 16000;
const MAX_TRANSIENT_RETRIES = 5;

export function isTerminalStatus(status) {
  return TERMINAL_STATUSES.has(status);
}

function isTransientHttpStatus(status) {
  return status >= 500 || TRANSIENT_HTTP_STATUSES.has(status);
}

function isSameSubmission(current, incoming) {
  if (!current || typeof current !== 'object') return false;
  if (!current.submission_id || !incoming?.submission_id) return true;
  return current.submission_id === incoming.submission_id;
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
 * with any already-received tool results for the same submission, preventing duplicates
 * and missed tools on reconnect while isolating distinct submissions.
 */
export function mergeSubmissionSnapshot(current, snapshot) {
  if (!snapshot || typeof snapshot !== 'object') return current;

  const base = isSameSubmission(current, snapshot) ? current : null;

  if (snapshot.status === 'expired') {
    return {
      // Do not carry original upload details into an expired snapshot.
      submission_id: snapshot.submission_id ?? base?.submission_id,
      status: 'expired',
      progress: 0,
      completed_tools: 0,
      total_tools: 0,
      results: [],
    };
  }

  const mergedByTool = new Map();
  if (Array.isArray(base?.results)) {
    for (const item of base.results) {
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
    typeof snapshot.total_tools === 'number' ? snapshot.total_tools : base?.total_tools ?? 0,
    completedTools,
  );

  return {
    ...(base || {}),
    ...snapshot,
    completed_tools: completedTools,
    total_tools: totalTools,
    results,
  };
}

/**
 * Merge a single `tool_finished` SSE event into the current submission state,
 * deduplicating by `result.tool` and isolating distinct submissions.
 */
export function mergeToolResult(current, payload) {
  if (!payload || typeof payload !== 'object') return current;

  const base = isSameSubmission(current, payload)
    ? current
    : {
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
 * Merge a `progress`, `done`, `failed`, or `expired` SSE event without losing collected results
 * for the same submission.
 */
export function mergeProgressUpdate(current, payload) {
  if (!payload || typeof payload !== 'object') return current;

  const base = isSameSubmission(current, payload)
    ? current
    : {
        submission_id: payload.submission_id,
        status: payload.status || 'queued',
        progress: 0,
        completed_tools: 0,
        total_tools: 0,
        results: [],
      };

  const isExpired = payload.status === 'expired';
  const results = isExpired ? [] : normalizeResults(base.results);
  const completedTools = isExpired
    ? 0
    : Math.max(
        typeof payload.completed_tools === 'number'
          ? payload.completed_tools
          : base.completed_tools ?? 0,
        results.length,
      );
  const totalTools = isExpired
    ? 0
    : Math.max(
        typeof payload.total_tools === 'number' ? payload.total_tools : base.total_tools ?? 0,
        completedTools,
      );

  return {
    ...(isExpired ? {} : base),
    submission_id: payload.submission_id ?? base.submission_id,
    status: payload.status ?? base.status,
    progress: isExpired
      ? 0
      : typeof payload.progress === 'number'
        ? payload.progress
        : base.progress ?? 0,
    completed_tools: completedTools,
    total_tools: totalTools,
    results,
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
 * - Automatically falls back to polling every 2s if SSE fails repeatedly or is unsupported.
 * - Closes EventSource, timers, and in-flight requests on completion, unmount, or pagehide,
 *   and restores synchronization on persisted pageshow for unfinished submissions.
 */
export function useSubmission(submissionId, { enabled = true } = {}) {
  const [submission, setSubmission] = useState(null);
  const [fetchState, setFetchState] = useState('loading');
  const [connectionMode, setConnectionMode] = useState('idle');
  const [errorDetail, setErrorDetail] = useState('');
  const [transientNotice, setTransientNotice] = useState('');
  const [rateLimit, setRateLimit] = useState(null);
  const [reloadNonce, setReloadNonce] = useState(0);

  const limitHandler = useRef(null);
  const reportReadLimit = useCallback((limit, retryArtifact) => {
    return limitHandler.current?.(submissionId, limit, retryArtifact);
  }, [submissionId]);

  const retry = useCallback(() => {
    if (rateLimit?.id === submissionId) {
      if (rateLimit.until > Date.now()) return;
      if (rateLimit.retryArtifact) {
        rateLimit.retryArtifact();
        return;
      }
    }
    setReloadNonce((n) => n + 1);
  }, [rateLimit, submissionId]);

  useEffect(() => {
    if (!submissionId || !enabled) {
      return undefined;
    }

    let disposed = false;
    let rateLimited = false;
    let paused = false;
    let isTerminal = false;
    let eventSource = null;
    let pollTimer = null;
    let sseStabilityTimer = null;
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

    const clearSseStabilityTimer = () => {
      if (sseStabilityTimer !== null) {
        window.clearTimeout(sseStabilityTimer);
        sseStabilityTimer = null;
      }
    };

    const scheduleSseStabilityReset = () => {
      clearSseStabilityTimer();
      if (disposed || paused || isTerminal || usingPollingFallback) return;
      sseStabilityTimer = window.setTimeout(() => {
        sseStabilityTimer = null;
        if (!disposed && !paused && !isTerminal && !usingPollingFallback && eventSource !== null) {
          sseErrorCount = 0;
        }
      }, SSE_STABILITY_RESET_MS);
    };

    const closeEventSource = () => {
      clearSseStabilityTimer();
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

    // Artifact responses can exhaust the quota even after the terminal snapshot.
    limitHandler.current = (id, limit, retryArtifact) => {
      if (disposed || id !== submissionId) return false;
      if (rateLimited) {
        setRateLimit((previous) => previous && previous.until < limit.until
          ? { ...previous, until: limit.until }
          : previous);
        return false;
      }
      rateLimited = true;
      teardownAll();
      setRateLimit({
        ...limit,
        id,
        retryArtifact: retryArtifact && (() => {
          if (disposed || !rateLimited) return;
          rateLimited = false;
          setRateLimit(null);
          setFetchState('loaded');
          retryArtifact();
          if (!isTerminal) schedulePoll();
        }),
      });
      setConnectionMode('closed');
      if (!retryArtifact) setFetchState('rate_limited');
      return true;
    };

    const schedulePoll = (delayMs = POLL_INTERVAL_MS) => {
      if (disposed || paused) return;
      clearPollTimer();
      pollTimer = window.setTimeout(() => {
        pollTimer = null;
        if (!disposed && !paused) {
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
      if (disposed || paused || usingPollingFallback) return;
      usingPollingFallback = true;
      closeEventSource();
      setConnectionMode('polling');
      if (notice) {
        setTransientNotice(notice);
      }
      fetchSnapshot({ isPoll: true });
    };

    const openEventStream = () => {
      if (disposed || paused || usingPollingFallback) return;
      if (typeof window === 'undefined' || typeof window.EventSource === 'undefined') {
        startPollingFallback('');
        return;
      }

      closeEventSource();
      const url = `/api/submissions/${encodeURIComponent(submissionId)}/events`;
      const source = new window.EventSource(url);
      eventSource = source;
      setConnectionMode('sse');

      source.addEventListener('open', () => {
        if (disposed || paused || source !== eventSource) return;
        if (sseStabilityTimer === null) {
          scheduleSseStabilityReset();
        }
      });

      source.addEventListener('snapshot', (event) => {
        if (disposed || paused || source !== eventSource) return;
        const payload = parseEventData(event);
        if (!payload) return;
        transientFailures = 0;
        setSubmission((prev) => mergeSubmissionSnapshot(prev, payload));
        setErrorDetail('');
        setTransientNotice('');
        setFetchState('loaded');
        setConnectionMode(isTerminalStatus(payload.status) ? 'closed' : 'sse');
        if (isTerminalStatus(payload.status)) {
          isTerminal = true;
          teardownAll();
          return;
        }
        scheduleSseStabilityReset();
      });

      source.addEventListener('progress', (event) => {
        if (disposed || paused || source !== eventSource) return;
        const payload = parseEventData(event);
        if (!payload) return;
        sseErrorCount = 0;
        clearSseStabilityTimer();
        setSubmission((prev) => mergeProgressUpdate(prev, payload));
        setFetchState('loaded');
        setTransientNotice('');
        setConnectionMode('sse');
      });

      source.addEventListener('tool_finished', (event) => {
        if (disposed || paused || source !== eventSource) return;
        const payload = parseEventData(event);
        if (!payload) return;
        sseErrorCount = 0;
        clearSseStabilityTimer();
        setSubmission((prev) => mergeToolResult(prev, payload));
        setFetchState('loaded');
        setTransientNotice('');
        setConnectionMode('sse');
      });

      const handleTerminalEvent = (event) => {
        if (disposed || paused || source !== eventSource) return;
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
        if (disposed || paused || usingPollingFallback || source !== eventSource) return;
        clearSseStabilityTimer();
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
      if (disposed || paused || rateLimited) return;

      if (!isPoll) {
        setRateLimit(null);
        setSubmission(null);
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
        if (disposed || paused || activeController !== controller) return;

        if (!res.ok && res.status !== 410) {
          let detail = `Server returned HTTP ${res.status}.`;
          let payload;
          try {
            payload = await res.json();
            if (payload?.detail && typeof payload.detail === 'string') {
              detail = payload.detail;
            }
          } catch {
            // Keep default HTTP error text when response is not JSON.
          }
          if (disposed || paused || activeController !== controller) return;

          if (res.status === 429) {
            reportReadLimit(parseRateLimit(res.headers.get('Retry-After'), payload, 'reads'));
            return;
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

        const data = res.status === 410
          ? { submission_id: submissionId, status: 'expired' }
          : await res.json();
        if (disposed || paused || activeController !== controller) return;

        if (
          (!isTerminalStatus(data?.status) && !['queued', 'running'].includes(data?.status)) ||
          (data.submission_id != null && data.submission_id !== submissionId) ||
          (data.results != null && !Array.isArray(data.results))
        ) {
          teardownAll();
          setSubmission(null);
          setTransientNotice('');
          setErrorDetail('Invalid response for this submission.');
          setFetchState('error');
          setConnectionMode('closed');
          return;
        }

        setRateLimit(null);
        transientFailures = 0;
        setSubmission((prev) => mergeSubmissionSnapshot(prev, data));
        setErrorDetail('');
        setTransientNotice('');
        setFetchState('loaded');

        if (isTerminalStatus(data?.status)) {
          isTerminal = true;
          setConnectionMode('closed');
          teardownAll();
          return;
        }

        if (usingPollingFallback) {
          setConnectionMode('polling');
          schedulePoll(POLL_INTERVAL_MS);
        } else if (eventSource === null) {
          openEventStream();
        }
      } catch (err) {
        if (disposed || paused || activeController !== controller || err?.name === 'AbortError') return;
        handleTransientFailure(err?.message || 'Temporary network error.');
      }
    }

    const handleOffline = () => {
      if (disposed || paused || isTerminal) return;
      teardownAll();
      setConnectionMode('reconnecting');
      setTransientNotice('Network offline — waiting to reconnect…');
    };

    const handleOnline = () => {
      if (disposed || paused || isTerminal) return;
      sseErrorCount = 0;
      transientFailures = 0;
      setTransientNotice('Back online — syncing missed results…');
      fetchSnapshot({ isPoll: true });
    };

    const handlePageHide = () => {
      if (disposed) return;
      paused = true;
      teardownAll();
    };

    const handlePageShow = (event) => {
      if (disposed || isTerminal) return;
      if (!event?.persisted && !paused) return;
      paused = false;
      sseErrorCount = 0;
      transientFailures = 0;
      usingPollingFallback = false;
      fetchSnapshot({ isPoll: true });
    };

    window.addEventListener('offline', handleOffline);
    window.addEventListener('online', handleOnline);
    window.addEventListener('pagehide', handlePageHide);
    window.addEventListener('pageshow', handlePageShow);
    window.addEventListener('beforeunload', handlePageHide);

    fetchSnapshot({ isPoll: false });

    return () => {
      disposed = true;
      limitHandler.current = null;
      window.removeEventListener('offline', handleOffline);
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('pagehide', handlePageHide);
      window.removeEventListener('pageshow', handlePageShow);
      window.removeEventListener('beforeunload', handlePageHide);
      teardownAll();
    };
  }, [submissionId, enabled, reloadNonce, reportReadLimit]);

  const scopedSubmission =
    submission && (!submission.submission_id || submission.submission_id === submissionId)
      ? submission
      : null;

  return {
    submission: submissionId && enabled ? scopedSubmission : null,
    fetchState: submissionId && enabled ? fetchState : 'idle',
    connectionMode: submissionId && enabled ? connectionMode : 'idle',
    errorDetail: submissionId && enabled ? errorDetail : '',
    transientNotice: submissionId && enabled ? transientNotice : '',
    rateLimit: enabled && rateLimit?.id === submissionId ? rateLimit : null,
    reportReadLimit,
    retry,
  };
}
