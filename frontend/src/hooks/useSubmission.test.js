import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  isTerminalStatus,
  mergeProgressUpdate,
  mergeSubmissionSnapshot,
  mergeToolResult,
} from './useSubmission.js';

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

    // Snapshot after reconnect includes exif (already seen) + strings (missed while offline)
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
  });
});
