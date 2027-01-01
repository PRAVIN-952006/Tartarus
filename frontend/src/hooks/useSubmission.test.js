import { afterEach, beforeEach, describe, it } from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { useArtifactPreview } from './useArtifactPreview.js';
import {
  MAX_SSE_RECONNECT_ATTEMPTS,
  POLL_INTERVAL_MS,
  SSE_STABILITY_RESET_MS,
  isTerminalStatus,
  mergeProgressUpdate,
  mergeSubmissionSnapshot,
  mergeToolResult,
  useSubmission,
} from './useSubmission.js';

// ---------------------------------------------------------------------------
// Minimal React 19 hook runner + mocked EventSource / fetch / fake timers
// ---------------------------------------------------------------------------

function createHookHarness(hookFn, initialArgs) {
  const internals =
    React.__CLIENT_INTERNALS_DO_NOT_USE_OR_WARN_USERS_THEY_CANNOT_UPGRADE;
  assert.ok(internals, 'React 19 client internals must be available for hook tests');

  const states = [];
  const callbacks = [];
  const refs = [];
  const effects = [];
  const cleanups = new Map();
  let currentArgs = initialArgs;
  let currentResult;
  let mounted = true;

  const depsChanged = (prevDeps, nextDeps) => {
    if (!prevDeps || !nextDeps) return true;
    if (prevDeps.length !== nextDeps.length) return true;
    for (let i = 0; i < nextDeps.length; i += 1) {
      if (!Object.is(prevDeps[i], nextDeps[i])) return true;
    }
    return false;
  };

  const render = () => {
    if (!mounted) return currentResult;
    let stateIdx = 0;
    let callbackIdx = 0;
    let refIdx = 0;
    let effectIdx = 0;
    const pendingEffects = [];

    const prevDispatcher = internals.H;
    internals.H = {
      useState(initialValue) {
        const idx = stateIdx++;
        if (!(idx in states)) {
          states[idx] =
            typeof initialValue === 'function' ? initialValue() : initialValue;
        }
        const setState = (updater) => {
          if (!mounted) return;
          const prev = states[idx];
          const next = typeof updater === 'function' ? updater(prev) : updater;
          if (!Object.is(prev, next)) {
            states[idx] = next;
            render();
          }
        };
        return [states[idx], setState];
      },
      useCallback(fn, deps) {
        const idx = callbackIdx++;
        const prev = callbacks[idx];
        if (!prev || depsChanged(prev.deps, deps)) {
          callbacks[idx] = { fn, deps };
        }
        return callbacks[idx].fn;
      },
      useRef(initialValue) {
        const idx = refIdx++;
        if (!(idx in refs)) {
          refs[idx] = { current: initialValue };
        }
        return refs[idx];
      },
      useEffect(create, deps) {
        const idx = effectIdx++;
        const prev = effects[idx];
        if (!prev || depsChanged(prev.deps, deps)) {
          effects[idx] = { deps };
          pendingEffects.push({ idx, create });
        }
      },
    };

    try {
      currentResult = hookFn(...currentArgs);
    } finally {
      internals.H = prevDispatcher;
    }

    for (const { idx, create } of pendingEffects) {
      const prevCleanup = cleanups.get(idx);
      if (typeof prevCleanup === 'function') {
        cleanups.delete(idx);
        prevCleanup();
      }
      const nextCleanup = create();
      if (typeof nextCleanup === 'function') {
        cleanups.set(idx, nextCleanup);
      }
    }

    return currentResult;
  };

  render();

  return {
    get current() {
      return currentResult;
    },
    rerender(...nextArgs) {
      currentArgs = nextArgs;
      return render();
    },
    unmount() {
      mounted = false;
      for (const cleanup of cleanups.values()) {
        cleanup();
      }
      cleanups.clear();
    },
  };
}

function createFakeEnvironment() {
  let nowMs = 0;
  let nextTimerId = 1;
  const timers = new Map();
  const windowListeners = new Map();
  const eventSources = [];

  class MockEventSource {
    constructor(url) {
      this.url = url;
      this.readyState = 1; // OPEN
      this.closed = false;
      this.listeners = new Map();
      this.onerror = null;
      eventSources.push(this);
    }

    addEventListener(type, fn) {
      if (!this.listeners.has(type)) {
        this.listeners.set(type, new Set());
      }
      this.listeners.get(type).add(fn);
    }

    removeEventListener(type, fn) {
      this.listeners.get(type)?.delete(fn);
    }

    emit(type, payload) {
      if (this.closed) return;
      const event =
        payload === undefined
          ? { type }
          : { type, data: typeof payload === 'string' ? payload : JSON.stringify(payload) };
      for (const fn of this.listeners.get(type) || []) {
        fn(event);
      }
    }

    triggerError({ readyState = 0 } = {}) {
      if (this.closed) return;
      this.readyState = readyState;
      if (typeof this.onerror === 'function') {
        this.onerror({ type: 'error' });
      }
    }

    close() {
      this.closed = true;
      this.readyState = 2; // CLOSED
    }
  }

  const fakeWindow = {
    EventSource: MockEventSource,
    addEventListener(type, fn) {
      if (!windowListeners.has(type)) {
        windowListeners.set(type, new Set());
      }
      windowListeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      windowListeners.get(type)?.delete(fn);
    },
    dispatchEvent(event) {
      for (const fn of windowListeners.get(event.type) || []) {
        fn(event);
      }
    },
    setTimeout(fn, delayMs = 0) {
      const id = nextTimerId++;
      timers.set(id, { id, fn, runAt: nowMs + Math.max(0, delayMs) });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
  };

  const advanceTimersByTime = async (ms) => {
    const target = nowMs + ms;
    while (true) {
      let next = null;
      for (const entry of timers.values()) {
        if (entry.runAt <= target && (!next || entry.runAt < next.runAt)) {
          next = entry;
        }
      }
      if (!next) break;
      timers.delete(next.id);
      nowMs = next.runAt;
      next.fn();
      await flushMicrotasks();
    }
    nowMs = target;
  };

  const flushMicrotasks = async () => {
    for (let i = 0; i < 6; i += 1) {
      await Promise.resolve();
    }
  };

  return {
    fakeWindow,
    eventSources,
    timers,
    advanceTimersByTime,
    flushMicrotasks,
  };
}

function makeJsonResponse(body, status = 200, headers = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(headers),
    async json() {
      return body;
    },
  };
}

// ---------------------------------------------------------------------------
// Pure reducer unit tests
// ---------------------------------------------------------------------------

describe('useSubmission state reducers', () => {
  it('identifies terminal statuses accurately', () => {
    assert.equal(isTerminalStatus('done'), true);
    assert.equal(isTerminalStatus('completed'), true);
    assert.equal(isTerminalStatus('failed'), true);
    assert.equal(isTerminalStatus('expired'), true);
    assert.equal(isTerminalStatus('queued'), false);
    assert.equal(isTerminalStatus('running'), false);
  });

  it('appends new tool results and deduplicates repeated tool_finished events', () => {
    let state = {
      submission_id: 'sub-1',
      status: 'running',
      progress: 0,
      completed_tools: 0,
      total_tools: 3,
      results: [],
    };

    state = mergeToolResult(state, {
      submission_id: 'sub-1',
      status: 'running',
      progress: 33,
      completed_tools: 1,
      total_tools: 3,
      result: { tool: 'exif', status: 'ok', summary: 'EXIF read', duration_ms: 15 },
    });

    assert.equal(state.results.length, 1);
    assert.equal(state.completed_tools, 1);

    // Duplicate delivery of the same tool must update in place without duplicating.
    state = mergeToolResult(state, {
      submission_id: 'sub-1',
      status: 'running',
      progress: 33,
      completed_tools: 1,
      total_tools: 3,
      result: { tool: 'exif', status: 'ok', summary: 'EXIF read v2', duration_ms: 18 },
    });

    assert.equal(state.results.length, 1);
    assert.equal(state.results[0].summary, 'EXIF read v2');

    state = mergeToolResult(state, {
      submission_id: 'sub-1',
      status: 'running',
      progress: 66,
      completed_tools: 2,
      total_tools: 3,
      result: { tool: 'strings', status: 'ok', summary: 'Strings found', duration_ms: 22 },
    });

    assert.deepEqual(
      state.results.map((r) => r.tool),
      ['exif', 'strings'],
    );
    assert.equal(state.completed_tools, 2);
  });

  it('recovers missed tools on reconnect snapshot without duplicating existing cards', () => {
    const beforeDrop = {
      submission_id: 'sub-2',
      status: 'running',
      progress: 33,
      completed_tools: 1,
      total_tools: 3,
      results: [{ tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 }],
    };

    const recovered = mergeSubmissionSnapshot(beforeDrop, {
      submission_id: 'sub-2',
      status: 'running',
      progress: 66,
      completed_tools: 2,
      total_tools: 3,
      results: [
        { tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 },
        { tool: 'strings', status: 'ok', summary: 'Strings', duration_ms: 24 },
      ],
    });

    assert.deepEqual(
      recovered.results.map((r) => r.tool),
      ['exif', 'strings'],
    );
    assert.equal(recovered.completed_tools, 2);
    assert.equal(recovered.progress, 66);
  });

  it('never carries results across different submission IDs when B starts empty', () => {
    const subA = {
      submission_id: 'sub-A',
      status: 'done',
      progress: 100,
      completed_tools: 2,
      total_tools: 2,
      results: [
        { tool: 'exif', status: 'ok', summary: 'A EXIF', duration_ms: 10 },
        { tool: 'strings', status: 'ok', summary: 'A Strings', duration_ms: 12 },
      ],
    };

    const subB = mergeSubmissionSnapshot(subA, {
      submission_id: 'sub-B',
      status: 'queued',
      progress: 0,
      completed_tools: 0,
      total_tools: 3,
      results: [],
    });

    assert.equal(subB.submission_id, 'sub-B');
    assert.deepEqual(subB.results, []);
    assert.equal(subB.completed_tools, 0);
  });

  it('preserves collected results on done/failed and clears on expired', () => {
    const running = {
      submission_id: 'sub-3',
      status: 'running',
      progress: 66,
      completed_tools: 2,
      total_tools: 3,
      results: [
        { tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 },
        { tool: 'strings', status: 'ok', summary: 'Strings', duration_ms: 20 },
      ],
    };

    const done = mergeProgressUpdate(running, {
      submission_id: 'sub-3',
      status: 'done',
      progress: 100,
      completed_tools: 2,
      total_tools: 2,
    });
    assert.equal(done.status, 'done');
    assert.equal(done.progress, 100);
    assert.equal(done.results.length, 2);

    const expired = mergeProgressUpdate(running, {
      submission_id: 'sub-3',
      status: 'expired',
      progress: 0,
      completed_tools: 0,
      total_tools: 0,
    });
    assert.equal(expired.status, 'expired');
    assert.equal(expired.results.length, 0);
    assert.equal(expired.completed_tools, 0);
    assert.equal(expired.total_tools, 0);
    assert.equal(expired.progress, 0);
  });

  it('keeps REST upload details through live updates and discards them on either expiry event', () => {
    const upload = { filename: 'kite.png', mime: 'image/png', size: 12, sha256: 'a'.repeat(64) };
    const queued = { submission_id: 's', status: 'queued', total_tools: 2, ...upload };
    const running = mergeSubmissionSnapshot(queued, { submission_id: 's', status: 'running' });
    const partial = mergeToolResult(running, { result: { tool: 'file', status: 'ok' } });
    assert.equal(partial.total_tools, 2);
    const done = mergeProgressUpdate(partial, { status: 'done' });
    for (const [key, value] of Object.entries(upload)) assert.equal(done[key], value);
    for (const merge of [mergeSubmissionSnapshot, mergeProgressUpdate]) {
      const expired = merge(done, { status: 'expired', ...upload });
      for (const key of Object.keys(upload)) assert.equal(Object.hasOwn(expired, key), false);
      assert.equal(expired.submission_id, 's');
      assert.deepEqual(expired.results, []);
    }
  });

  it('clears cached results and counters immediately on an expired snapshot', () => {
    const cached = {
      submission_id: 'sub-exp',
      status: 'running',
      progress: 66,
      completed_tools: 2,
      total_tools: 3,
      results: [
        { tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 },
        { tool: 'strings', status: 'ok', summary: 'Strings', duration_ms: 20 },
      ],
    };

    const expired = mergeSubmissionSnapshot(cached, {
      submission_id: 'sub-exp',
      status: 'expired',
      progress: 0,
      completed_tools: 0,
      total_tools: 0,
      results: [],
    });

    assert.equal(expired.status, 'expired');
    assert.deepEqual(expired.results, []);
    assert.equal(expired.completed_tools, 0);
    assert.equal(expired.total_tools, 0);
    assert.equal(expired.progress, 0);
  });
});

// ---------------------------------------------------------------------------
// Real hook lifecycle tests (EventSource + timers + submission switching + BFCache)
// ---------------------------------------------------------------------------

describe('useSubmission hook lifecycle', () => {
  let env;
  let originalWindow;
  let originalFetch;

  beforeEach(() => {
    env = createFakeEnvironment();
    originalWindow = globalThis.window;
    originalFetch = globalThis.fetch;
    globalThis.window = env.fakeWindow;
  });

  afterEach(() => {
    globalThis.window = originalWindow;
    globalThis.fetch = originalFetch;
  });

  it('retries only the blocked artifact after cooldown with one read available', async (t) => {
    let now = 1000;
    t.mock.method(Date, 'now', () => now);
    let requests = 0;
    globalThis.fetch = async () => {
      requests++;
      return makeJsonResponse({ submission_id: 'sub-A', status: 'done' });
    };
    const harness = createHookHarness(useSubmission, ['sub-A']);
    await env.flushMicrotasks();
    const snapshot = harness.current.submission;
    assert.equal(snapshot.status, 'done');
    const report = harness.current.reportReadLimit;
    const until = Date.now() + 60000;
    const retryArtifact = t.mock.fn();
    const otherArtifact = t.mock.fn();
    assert.equal(report({ scope: 'reads', until }, retryArtifact), true);
    assert.equal(report({ scope: 'reads', until: until - 10000 }, otherArtifact), false);
    assert.equal(harness.current.rateLimit.until, until);
    harness.current.retry();
    await env.advanceTimersByTime(POLL_INTERVAL_MS * 2);
    assert.equal(requests, 1);
    assert.equal(retryArtifact.mock.callCount(), 0);

    now = until;
    harness.current.retry();
    await env.advanceTimersByTime(POLL_INTERVAL_MS * 2);
    assert.equal(harness.current.rateLimit, null);
    assert.equal(harness.current.submission, snapshot);
    assert.equal(requests, 1);
    assert.equal(retryArtifact.mock.callCount(), 1);
    assert.equal(otherArtifact.mock.callCount(), 0);
    harness.rerender('sub-B');
    assert.equal(report({ scope: 'reads', until }, retryArtifact), false);
    assert.equal(harness.current.rateLimit, null);
    harness.unmount();
  });

  it('pauses live updates, retries the selected preview once, then recovers missed reports', async (t) => {
    let now = 1000;
    t.mock.method(Date, 'now', () => now);
    const snapshots = [
      { status: 'running', results: [] },
      { status: 'done', results: [{ tool: 'strings', status: 'ok' }] },
    ];
    globalThis.fetch = async () => makeJsonResponse(snapshots.shift());
    const job = createHookHarness(useSubmission, ['job']);
    await env.flushMicrotasks();
    const load = t.mock.fn(async (href) => {
      if (now < 3000) throw Object.assign(new Error('429'), { rateLimit: { scope: 'reads', until: 3000 } });
      return 'loaded ' + href;
    });
    const preview = createHookHarness(useArtifactPreview, ['/second', load, job.current.reportReadLimit]);
    await env.flushMicrotasks();
    assert.ok(env.eventSources[0].closed);
    job.current.retry();
    await env.advanceTimersByTime(POLL_INTERVAL_MS * 2);
    assert.equal(load.mock.callCount(), 1);
    assert.equal(snapshots.length, 1);
    now = 3000;
    job.current.retry();
    await env.flushMicrotasks();
    assert.equal(preview.current.data, 'loaded /second');
    assert.equal(job.current.rateLimit, null);
    assert.equal(snapshots.length, 1);
    await env.advanceTimersByTime(POLL_INTERVAL_MS);
    assert.equal(job.current.submission.results[0].tool, 'strings');
    assert.equal(load.mock.callCount(), 2);
    assert.equal(env.timers.size, 0);
    preview.unmount();
    job.unmount();
  });

  it('cannot retry an old preview after selecting another artifact', async (t) => {
    const report = t.mock.fn(() => true);
    const load = t.mock.fn(async (href) => {
      if (href === '/old') throw Object.assign(new Error('429'), { rateLimit: { until: 1000 } });
      return 'fresh';
    });
    const preview = createHookHarness(useArtifactPreview, ['/old', load, report]);
    await env.flushMicrotasks();
    const retryOld = report.mock.calls[0].arguments[1];
    preview.rerender('/new', load, report);
    await retryOld();
    await env.flushMicrotasks();
    assert.equal(load.mock.callCount(), 2);
    assert.equal(preview.current.data, 'fresh');
    preview.unmount();
  });

  it('shows the read cooldown and clears it when leaving and returning to a submission', async () => {
    const requests = [];
    globalThis.fetch = async (url) => {
      const id = url.split('/').at(-1);
      requests.push(id);
      if (requests.length === 1) {
        return makeJsonResponse({ limit: '120/minute' }, 429, { 'Retry-After': '60' });
      }
      return makeJsonResponse({ submission_id: id, status: 'done' });
    };

    const harness = createHookHarness(useSubmission, ['sub-A']);
    await env.flushMicrotasks();
    assert.equal(harness.current.rateLimit?.rule, '120/minute');
    assert.ok(harness.current.rateLimit.until > Date.now());
    assert.equal(env.eventSources.length, 0);

    await env.advanceTimersByTime(POLL_INTERVAL_MS * 2);
    assert.deepEqual(requests, ['sub-A']);

    harness.rerender('sub-B');
    await env.flushMicrotasks();
    assert.equal(harness.current.rateLimit, null);
    harness.rerender('sub-A');
    await env.flushMicrotasks();
    assert.equal(harness.current.rateLimit, null);
    assert.equal(harness.current.submission?.submission_id, 'sub-A');
    harness.unmount();
  });

  it('isolates state when switching from submission A to B where B starts with no results', async () => {
    const responses = {
      '/api/submissions/sub-A': {
        submission_id: 'sub-A',
        status: 'running',
        progress: 50,
        completed_tools: 1,
        total_tools: 2,
        results: [{ tool: 'exif', status: 'ok', summary: 'EXIF A', duration_ms: 11 }],
      },
      '/api/submissions/sub-B': {
        submission_id: 'sub-B',
        status: 'queued',
        progress: 0,
        completed_tools: 0,
        total_tools: 2,
        results: [],
      },
    };

    globalThis.fetch = async (url) => makeJsonResponse(responses[url]);

    const harness = createHookHarness(useSubmission, ['sub-A']);
    await env.flushMicrotasks();

    assert.equal(harness.current.submission?.submission_id, 'sub-A');
    assert.deepEqual(
      harness.current.submission?.results.map((r) => r.tool),
      ['exif'],
    );
    assert.equal(env.eventSources.length, 1);
    const sourceA = env.eventSources[0];

    // Switch to submission B (starts with empty results).
    harness.rerender('sub-B');
    // Immediately after switching, A's cards must never appear under B.
    assert.equal(harness.current.submission, null);
    assert.equal(sourceA.closed, true);

    await env.flushMicrotasks();

    assert.equal(harness.current.submission?.submission_id, 'sub-B');
    assert.deepEqual(harness.current.submission?.results, []);
    assert.equal(harness.current.submission?.completed_tools, 0);
    assert.equal(env.eventSources.length, 2);
    assert.match(env.eventSources[1].url, /\/api\/submissions\/sub-B\/events$/);

    harness.unmount();
  });

  it('falls back to 2s polling when a flaky stream delivers snapshots then repeatedly disconnects', async () => {
    let fetchCount = 0;
    globalThis.fetch = async () => {
      fetchCount += 1;
      return makeJsonResponse({
        submission_id: 'sub-flaky',
        status: 'running',
        progress: fetchCount >= 3 ? 66 : 33,
        completed_tools: fetchCount >= 3 ? 2 : 1,
        total_tools: 3,
        results:
          fetchCount >= 3
            ? [
                { tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 },
                { tool: 'strings', status: 'ok', summary: 'Strings', duration_ms: 20 },
              ]
            : [{ tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 }],
      });
    };

    const harness = createHookHarness(useSubmission, ['sub-flaky']);
    await env.flushMicrotasks();

    assert.equal(fetchCount, 1);
    assert.equal(harness.current.connectionMode, 'sse');
    const source = env.eventSources[0];

    const snapshotPayload = {
      submission_id: 'sub-flaky',
      status: 'running',
      progress: 33,
      completed_tools: 1,
      total_tools: 3,
      results: [{ tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 }],
    };

    // Repeated snapshot + quick disconnect must NOT reset sseErrorCount.
    for (let attempt = 1; attempt <= MAX_SSE_RECONNECT_ATTEMPTS; attempt += 1) {
      source.emit('snapshot', snapshotPayload);
      source.triggerError({ readyState: 0 });
      assert.equal(harness.current.connectionMode, 'reconnecting');
      assert.equal(source.closed, false);
    }

    // Next snapshot + disconnect exceeds MAX_SSE_RECONNECT_ATTEMPTS -> switches to 2s polling.
    source.emit('snapshot', snapshotPayload);
    source.triggerError({ readyState: 0 });
    await env.flushMicrotasks();

    assert.equal(source.closed, true);
    assert.equal(harness.current.connectionMode, 'polling');
    assert.equal(fetchCount, 2);

    // Advancing fake timer by POLL_INTERVAL_MS triggers the next poll.
    await env.advanceTimersByTime(POLL_INTERVAL_MS);
    assert.equal(fetchCount, 3);
    assert.deepEqual(
      harness.current.submission?.results.map((r) => r.tool),
      ['exif', 'strings'],
    );

    harness.unmount();
  });

  it('resets SSE error count after a live update or sustained connection stability', async () => {
    globalThis.fetch = async () =>
      makeJsonResponse({
        submission_id: 'sub-stable',
        status: 'running',
        progress: 0,
        completed_tools: 0,
        total_tools: 3,
        results: [],
      });

    const harness = createHookHarness(useSubmission, ['sub-stable']);
    await env.flushMicrotasks();

    const source = env.eventSources[0];

    // 2 errors reach the reconnect threshold without triggering polling yet.
    source.triggerError({ readyState: 0 });
    source.triggerError({ readyState: 0 });
    assert.equal(harness.current.connectionMode, 'reconnecting');

    // A genuine live update resets sseErrorCount.
    source.emit('tool_finished', {
      submission_id: 'sub-stable',
      status: 'running',
      progress: 33,
      completed_tools: 1,
      total_tools: 3,
      result: { tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 15 },
    });
    assert.equal(harness.current.connectionMode, 'sse');

    // 2 more errors should still reconnect (not immediately fall back to polling).
    source.triggerError({ readyState: 0 });
    source.triggerError({ readyState: 0 });
    assert.equal(harness.current.connectionMode, 'reconnecting');

    // Snapshot + sustained stability window resets sseErrorCount as well.
    source.emit('snapshot', {
      submission_id: 'sub-stable',
      status: 'running',
      progress: 33,
      completed_tools: 1,
      total_tools: 3,
      results: [{ tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 15 }],
    });
    await env.advanceTimersByTime(SSE_STABILITY_RESET_MS);

    source.triggerError({ readyState: 0 });
    assert.equal(harness.current.connectionMode, 'reconnecting');
    assert.equal(source.closed, false);

    harness.unmount();
  });

  it('closes EventSource and clears timers upon terminal event', async () => {
    let fetchCount = 0;
    globalThis.fetch = async () => {
      fetchCount += 1;
      return makeJsonResponse({
        submission_id: 'sub-done',
        status: 'running',
        progress: 50,
        completed_tools: 1,
        total_tools: 2,
        results: [{ tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 }],
      });
    };

    const harness = createHookHarness(useSubmission, ['sub-done']);
    await env.flushMicrotasks();

    const source = env.eventSources[0];
    source.emit('done', {
      submission_id: 'sub-done',
      status: 'done',
      progress: 100,
      completed_tools: 2,
      total_tools: 2,
    });

    assert.equal(source.closed, true);
    assert.equal(harness.current.connectionMode, 'closed');
    assert.equal(harness.current.submission?.status, 'done');
    assert.equal(env.timers.size, 0);

    await env.advanceTimersByTime(POLL_INTERVAL_MS * 3);
    assert.equal(fetchCount, 1);

    harness.unmount();
  });

  it('pauses on pagehide and restores sync on persisted pageshow only for unfinished submissions', async () => {
    let fetchCount = 0;
    let currentStatus = 'running';

    globalThis.fetch = async () => {
      fetchCount += 1;
      return makeJsonResponse({
        submission_id: 'sub-bfcache',
        status: currentStatus,
        progress: currentStatus === 'done' ? 100 : 33,
        completed_tools: currentStatus === 'done' ? 2 : 1,
        total_tools: 2,
        results:
          currentStatus === 'done'
            ? [
                { tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 },
                { tool: 'strings', status: 'ok', summary: 'Strings', duration_ms: 15 },
              ]
            : [{ tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 }],
      });
    };

    const harness = createHookHarness(useSubmission, ['sub-bfcache']);
    await env.flushMicrotasks();

    assert.equal(env.eventSources.length, 1);
    const firstSource = env.eventSources[0];
    assert.equal(firstSource.closed, false);

    // Navigate away into BFCache -> closes active SSE and timers without permanently disposing.
    env.fakeWindow.dispatchEvent({ type: 'pagehide', persisted: true });
    assert.equal(firstSource.closed, true);
    assert.equal(env.timers.size, 0);

    // Restore page from BFCache while submission is still unfinished -> resyncs and opens new SSE.
    env.fakeWindow.dispatchEvent({ type: 'pageshow', persisted: true });
    await env.flushMicrotasks();

    assert.equal(fetchCount, 2);
    assert.equal(env.eventSources.length, 2);
    const secondSource = env.eventSources[1];
    assert.equal(secondSource.closed, false);
    assert.equal(harness.current.connectionMode, 'sse');

    // Finish submission, then hide and restore again -> must NOT reconnect or re-fetch.
    currentStatus = 'done';
    secondSource.emit('done', {
      submission_id: 'sub-bfcache',
      status: 'done',
      progress: 100,
      completed_tools: 2,
      total_tools: 2,
    });
    assert.equal(secondSource.closed, true);

    env.fakeWindow.dispatchEvent({ type: 'pagehide', persisted: true });
    env.fakeWindow.dispatchEvent({ type: 'pageshow', persisted: true });
    await env.flushMicrotasks();

    assert.equal(fetchCount, 2);
    assert.equal(env.eventSources.length, 2);

    harness.unmount();
  });

  it('clears cached tool cards and counters immediately when an expired snapshot arrives', async () => {
    globalThis.fetch = async () =>
      makeJsonResponse({
        submission_id: 'sub-exp-live',
        status: 'running',
        progress: 50,
        completed_tools: 1,
        total_tools: 2,
        results: [{ tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 12 }],
      });

    const harness = createHookHarness(useSubmission, ['sub-exp-live']);
    await env.flushMicrotasks();

    assert.deepEqual(
      harness.current.submission?.results.map((r) => r.tool),
      ['exif'],
    );
    assert.equal(harness.current.submission?.completed_tools, 1);

    const source = env.eventSources[0];
    source.emit('snapshot', {
      submission_id: 'sub-exp-live',
      status: 'expired',
      progress: 0,
      completed_tools: 0,
      total_tools: 0,
      results: [],
    });

    assert.equal(harness.current.submission?.status, 'expired');
    assert.deepEqual(harness.current.submission?.results, []);
    assert.equal(harness.current.submission?.completed_tools, 0);
    assert.equal(harness.current.submission?.total_tools, 0);
    assert.equal(harness.current.submission?.progress, 0);
    assert.equal(source.closed, true);
    assert.equal(harness.current.connectionMode, 'closed');

    harness.unmount();
  });

  it('restores polling mode and clears transient notice after offline -> online recovery during polling fallback', async () => {
    let fetchCount = 0;
    globalThis.fetch = async () => {
      fetchCount += 1;
      const results =
        fetchCount >= 4
          ? [
              { tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 },
              { tool: 'strings', status: 'ok', summary: 'Strings', duration_ms: 20 },
              { tool: 'entropy', status: 'ok', summary: 'Entropy', duration_ms: 15 },
            ]
          : fetchCount >= 3
            ? [
                { tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 },
                { tool: 'strings', status: 'ok', summary: 'Strings', duration_ms: 20 },
              ]
            : [{ tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 }];

      return makeJsonResponse({
        submission_id: 'sub-poll-offline',
        status: 'running',
        progress: Math.round((results.length / 4) * 100),
        completed_tools: results.length,
        total_tools: 4,
        results,
      });
    };

    const harness = createHookHarness(useSubmission, ['sub-poll-offline']);
    await env.flushMicrotasks();

    // Exhaust SSE reconnect attempts to activate polling fallback.
    const source = env.eventSources[0];
    for (let i = 0; i <= MAX_SSE_RECONNECT_ATTEMPTS; i += 1) {
      source.triggerError({ readyState: 0 });
    }
    await env.flushMicrotasks();

    assert.equal(source.closed, true);
    assert.equal(harness.current.connectionMode, 'polling');
    assert.equal(harness.current.transientNotice, '');
    assert.equal(fetchCount, 2);

    // Go offline while polling fallback is active -> enters reconnecting and pauses polls.
    env.fakeWindow.dispatchEvent({ type: 'offline' });
    assert.equal(harness.current.connectionMode, 'reconnecting');
    assert.match(harness.current.transientNotice, /offline/i);
    assert.equal(env.timers.size, 0);

    // Come back online -> triggers immediate sync poll and clears transient notice on first nonterminal response.
    env.fakeWindow.dispatchEvent({ type: 'online' });
    assert.match(harness.current.transientNotice, /syncing/i);
    await env.flushMicrotasks();

    assert.equal(fetchCount, 3);
    assert.equal(harness.current.connectionMode, 'polling');
    assert.equal(harness.current.transientNotice, '');
    assert.deepEqual(
      harness.current.submission?.results.map((r) => r.tool),
      ['exif', 'strings'],
    );

    // Subsequent scheduled poll continues normally in polling mode.
    await env.advanceTimersByTime(POLL_INTERVAL_MS);
    assert.equal(fetchCount, 4);
    assert.equal(harness.current.connectionMode, 'polling');
    assert.equal(harness.current.transientNotice, '');
    assert.deepEqual(
      harness.current.submission?.results.map((r) => r.tool),
      ['exif', 'strings', 'entropy'],
    );

    harness.unmount();
  });

  it('treats HTTP 410 as terminal even without JSON or a working event stream', async () => {
    globalThis.fetch = async () => ({ ok: false, status: 410 });
    const harness = createHookHarness(useSubmission, ['gone']);
    await env.flushMicrotasks();
    assert.equal(harness.current.submission.status, 'expired');
    assert.equal(harness.current.connectionMode, 'closed');
    assert.equal(env.eventSources.length, 0);
    assert.equal(env.timers.size, 0);
    harness.unmount();
  });

  it('rejects malformed or mismatched reports and allows a fresh manual retry', async () => {
    const responses = [
      null,
      { status: 'done', submission_id: 'wrong' },
      { status: 'running', results: {} },
      { status: 'done', submission_id: 'right' },
    ];
    globalThis.fetch = async () => makeJsonResponse(responses.shift());
    const harness = createHookHarness(useSubmission, ['right']);
    for (let i = 0; i < 3; i++) {
      await env.flushMicrotasks();
      assert.equal(harness.current.fetchState, 'error');
      assert.equal(harness.current.submission, null);
      assert.equal(env.eventSources.length, 0);
      harness.current.retry();
    }
    await env.flushMicrotasks();
    assert.equal(harness.current.fetchState, 'loaded');
    assert.equal(harness.current.submission.submission_id, 'right');
    assert.equal(harness.current.errorDetail, '');
    harness.unmount();
  });

  it('ignores stale delayed 404 error body after switching submission IDs', async () => {
    let resolve404Body;
    let resolveSubB;

    globalThis.fetch = async (url) => {
      if (url === '/api/submissions/sub-old-404') {
        return {
          ok: false,
          status: 404,
          json() {
            return new Promise((resolve) => {
              resolve404Body = resolve;
            });
          },
        };
      }
      if (url === '/api/submissions/sub-new') {
        return new Promise((resolve) => {
          resolveSubB = resolve;
        });
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    const harness = createHookHarness(useSubmission, ['sub-old-404']);
    await env.flushMicrotasks();
    assert.equal(harness.current.fetchState, 'loading');

    // Switch to a new submission while the old 404 error body is still pending.
    harness.rerender('sub-new');
    await env.flushMicrotasks();
    assert.equal(harness.current.fetchState, 'loading');

    // Now the stale 404 body settles -> must NOT overwrite the new submission's loading state.
    resolve404Body({ detail: 'Submission not found.' });
    await env.flushMicrotasks();
    assert.equal(harness.current.fetchState, 'loading');
    assert.equal(harness.current.errorDetail, '');

    // Once the new submission's own response arrives, it loads normally.
    resolveSubB(
      makeJsonResponse({
        submission_id: 'sub-new',
        status: 'running',
        progress: 25,
        completed_tools: 1,
        total_tools: 4,
        results: [{ tool: 'exif', status: 'ok', summary: 'EXIF', duration_ms: 10 }],
      }),
    );
    await env.flushMicrotasks();

    assert.equal(harness.current.fetchState, 'loaded');
    assert.equal(harness.current.submission?.submission_id, 'sub-new');
    assert.equal(harness.current.connectionMode, 'sse');

    harness.unmount();
  });
});
