import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate as settle } from 'node:timers/promises';

import { watchSubmission } from './submissionPoll.js';

const response = (status, body) => ({ status, ok: status === 200, json: async () => body });

function harness(...responses) {
  const requests = [];
  const updates = [];
  const timers = new Map();
  const env = {
    fetch(url, { signal }) {
      requests.push({ url, signal });
      return responses.shift();
    },
    setTimeout(callback, delay) {
      timers.set(callback, delay);
      return callback;
    },
    clearTimeout(callback) {
      timers.delete(callback);
    },
  };
  return {
    requests,
    updates,
    timers,
    start: (id = 'A') => watchSubmission(id, (update) => updates.push(update), env),
    async tick(delay) {
      assert.deepEqual([...timers.values()], [delay]);
      const [callback] = timers.keys();
      timers.delete(callback);
      await callback();
    },
  };
}

for (const status of [404, 200]) {
  test(`a delayed ${status} body from A cannot replace B after switching IDs`, async () => {
    const body = Promise.withResolvers();
    const submission = { submission_id: 'B', status: 'done' };
    const app = harness(response(status, body.promise), response(200, submission));
    const stopA = app.start();
    await settle();
    stopA();
    assert.ok(app.requests[0].signal.aborted);
    const stopB = app.start('B');
    await settle();
    body.resolve({ status: 'running', detail: 'Old result' });
    await settle();
    assert.deepEqual(app.updates, [{ state: 'loaded', submission }]);
    assert.equal(app.timers.size, 0);
    stopB();
  });
}

test('late network and error-body failures cannot interrupt a new request', async () => {
  const network = Promise.withResolvers();
  const body = Promise.withResolvers();
  const current = Promise.withResolvers();
  const app = harness(network.promise, response(503, body.promise), current.promise);
  const stopA = app.start();
  stopA();
  const stopB = app.start('B');
  await settle();
  stopB();
  const stopC = app.start('C');
  network.reject(new Error('Offline'));
  body.reject(new SyntaxError());
  await settle();
  assert.deepEqual(app.updates, []);
  assert.equal(app.timers.size, 0);
  stopC();
  let parsed = false;
  current.resolve({
    json: () => {
      parsed = true;
    },
  });
  await settle();
  assert.equal(parsed, false);
  assert.deepEqual(app.updates, []);
});

test('non-JSON errors, expiration and invalid payloads stop polling', async () => {
  for (const [result, state] of [
    [new Response('missing', { status: 404 }), 'not_found'],
    [response(410, {}), 'expired'],
    [response(200, { status: 'expired' }), 'expired'],
    [new Response('bad JSON'), 'error'],
    [response(200, null), 'error'],
    [response(200, { status: 'unknown' }), 'error'],
    [response(200, { status: 'done', results: {} }), 'error'],
    [response(200, { status: 'done', submission_id: 'B' }), 'error'],
  ]) {
    const app = harness(result);
    const stop = app.start();
    await settle();
    assert.equal(app.updates[0].state, state);
    assert.ok(app.updates[0].detail);
    assert.equal(app.timers.size, 0);
    stop();
  }
});

test('backoff is bounded and manual retry starts a fresh request', async () => {
  const failures = [408, 429, 500, 502, 503].map((status) => response(status, { detail: 'Busy' }));
  const app = harness(Promise.reject(new Error('Offline')), ...failures, response(200, { status: 'done' }));
  const stop = app.start('A/B');
  await settle();
  assert.equal(app.requests[0].url, '/api/submissions/A%2FB');
  for (const delay of [2000, 4000, 8000, 16000, 16000]) {
    assert.ok(app.updates.at(-1).notice);
    await app.tick(delay);
  }
  assert.equal(app.timers.size, 0);
  assert.equal(app.updates.at(-1).state, 'error');
  assert.match(app.updates.at(-1).detail, /Busy/);
  stop();
  const stopRetry = app.start('A/B');
  await settle();
  assert.equal(app.updates.at(-1).state, 'loaded');
  stopRetry();
});

test('success resets backoff, queued and running jobs poll, cleanup cancels the timer', async () => {
  const app = harness(
    response(503),
    response(200, { status: 'queued' }),
    response(200, { status: 'running' }),
    response(503),
  );
  const stop = app.start();
  await settle();
  await app.tick(2000);
  await app.tick(2000);
  await app.tick(2000);
  assert.deepEqual([...app.timers.values()], [2000]);
  stop();
  assert.equal(app.timers.size, 0);
});
