import assert from 'node:assert/strict';
import test from 'node:test';

import {
  buildDownloadFilename,
  buildPlaneCatalog,
  downloadPlaneImage,
  fetchPlaneBlob,
  resolveCanonicalMap,
} from './bitPlaneHelpers.js';

test('preview and download 429s expose the shared read cooldown', async (t) => {
  t.mock.method(Date, 'now', () => 1000);
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ limit: '120/minute' }, { status: 429, headers: { 'Retry-After': '12' } }),
  );
  const plane = { title: 'Red', filename: 'red.png', fullSrc: '/red.png' };
  const expected = { rateLimit: { scope: 'reads', rule: '120/minute', until: 13000 } };
  await assert.rejects(fetchPlaneBlob('/preview.png', 'Red'), expected);
  await assert.rejects(downloadPlaneImage(plane, 'sub-A'), expected);
});

test('preview preserves image data and ordinary HTTP failures', async (t) => {
  const request = t.mock.method(globalThis, 'fetch', async () =>
    new Response('image bytes', { headers: { 'Content-Type': 'image/png' } }),
  );
  assert.equal(await (await fetchPlaneBlob('/preview.png', 'Red')).text(), 'image bytes');
  request.mock.mockImplementation(async () => new Response(null, { status: 404 }));
  await assert.rejects(fetchPlaneBlob('/preview.png', 'Red'), /HTTP 404/);
});

test('preview-only file without structured metadata is not labelled full resolution', () => {
  const catalog = buildPlaneCatalog({
    toolResult: {
      files: ['bitplanes/previews/r_bit_0.png'],
      output: {},
    },
    submissionId: 'sub-preview-only',
  });

  const r0 = catalog.items.find((item) => item.key === 'r_bit_0');
  assert.ok(r0);
  assert.equal(r0.available, true);
  assert.equal(r0.fullSrc, null);
  assert.equal(r0.hasFullRes, false);
  assert.equal(r0.isPreviewOnly, true);
  assert.ok(r0.previewSrc.endsWith('/bitplanes/previews/r_bit_0.png'));
});

test('renamed preview directory alongside full-res keeps full and preview distinct', () => {
  const catalog = buildPlaneCatalog({
    toolResult: {
      files: [
        'bitplanes/r_bit_0.png',
        'bitplanes/preredacted/r_bit_0.png',
      ],
      output: {},
    },
    submissionId: 'sub-renamed-preview',
  });

  const r0 = catalog.items.find((item) => item.key === 'r_bit_0');
  assert.ok(r0);
  assert.equal(r0.hasFullRes, true);
  assert.equal(r0.isPreviewOnly, false);
  assert.ok(r0.fullSrc.endsWith('/bitplanes/r_bit_0.png'));
  assert.ok(r0.previewSrc.endsWith('/bitplanes/preredacted/r_bit_0.png'));
});

test('single ambiguous r_bit_[redacted] entry leaves all eight red planes unavailable', () => {
  const resolved = resolveCanonicalMap({
    'r_bit_[redacted]': { full: 'bitplanes/r_bit_redacted.png' },
  });

  for (let bit = 0; bit <= 7; bit += 1) {
    assert.equal(resolved[`r_bit_${bit}`], undefined);
  }
});

test('unambiguous r_bit_[redacted] maps strictly 1-to-1 when bits 1..7 are present', () => {
  const raw = {
    'r_bit_[redacted]': { full: 'bitplanes/r_bit_redacted.png' },
  };
  for (let bit = 1; bit <= 7; bit += 1) {
    raw[`r_bit_${bit}`] = { full: `bitplanes/r_bit_${bit}.png` };
  }

  const resolved = resolveCanonicalMap(raw);
  assert.deepEqual(resolved.r_bit_0, { full: 'bitplanes/r_bit_redacted.png' });
  assert.deepEqual(resolved.r_bit_7, { full: 'bitplanes/r_bit_7.png' });
});

test('demo downloads include demo- prefix while real and preview downloads stay distinct', () => {
  assert.equal(
    buildDownloadFilename({ filename: 'r_bit_0.png', isSample: true }, 'sub123', false),
    'demo-sub123-r_bit_0.png',
  );
  assert.equal(
    buildDownloadFilename({ filename: 'r_bit_0.png', isSample: false }, 'sub123', false),
    'sub123-r_bit_0.png',
  );
  assert.equal(
    buildDownloadFilename({ filename: 'r_bit_0.png', isSample: false }, 'sub123', true),
    'sub123-r_bit_0-preview.png',
  );
});
