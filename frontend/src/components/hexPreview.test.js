import assert from 'node:assert/strict';
import test from 'node:test';
import { readHexPreview } from './hexPreview.js';

test('a throttled Hex read preserves the selected URL and byte range for retry', async (t) => {
  t.mock.method(Date, 'now', () => 1000);
  const url = '/api/submissions/sub/files/second%20choice.txt';
  const replies = [
    Response.json({ retry_after: 9 }, { status: 429, headers: { 'Retry-After': '2' } }),
    new Response('not JSON', { status: 429, headers: { 'Retry-After': '3' } }),
    Response.json({ retry_after: 4 }, { status: 429 }),
    new Response('OK', { status: 206 }),
  ];
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (href, options) => {
    calls.push([href, options.headers.Range]);
    return replies.shift();
  });
  const read = () => readHexPreview(url, new AbortController().signal);
  for (const until of [3000, 4000, 5000]) {
    await assert.rejects(read(), { rateLimit: { scope: 'reads', rule: undefined, until } });
  }
  assert.match(await read(), /^00000000 +4f 4b +OK$/);
  assert.deepEqual(calls, Array(4).fill([url, 'bytes=0-4095']));
});

test('changing files while a 429 body is pending discards the old cooldown', async (t) => {
  const controller = new AbortController();
  t.mock.method(globalThis, 'fetch', async () => ({
    status: 429,
    async json() {
      controller.abort();
      return { retry_after: 60 };
    },
  }));
  await assert.rejects(readHexPreview('/old', controller.signal), { name: 'AbortError' });
});

test('Hex cancels an oversized stream and handles empty and unavailable files', async (t) => {
  const cancel = t.mock.fn();
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(new Uint8Array(8200).fill(65));
    },
    cancel,
  });
  const replies = [new Response(stream), new Response(null), new Response(null, { status: 404 })];
  t.mock.method(globalThis, 'fetch', async () => replies.shift());
  const read = () => readHexPreview('/sample', new AbortController().signal);
  const rows = (await read()).split('\n');
  assert.equal(rows.length, 256);
  assert.match(rows.at(-1), /^00000ff0 /);
  assert.equal(cancel.mock.callCount(), 1);
  assert.equal(await read(), 'Empty file');
  await assert.rejects(read(), /unavailable/);
});
