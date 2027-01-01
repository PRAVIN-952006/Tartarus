import assert from 'node:assert/strict';
import { test } from 'node:test';

import { retentionUrl } from './retentionUrl.js';

test('uses the frontend origin when no upload backend is set', () => {
  assert.equal(retentionUrl(undefined), '/api/retention');
  assert.equal(retentionUrl(''), '/api/retention');
  assert.equal(retentionUrl('/api/upload'), '/api/retention');
});

test('uses a separate upload backend', () => {
  const expected = 'https://api.example.com/api/retention';
  assert.equal(retentionUrl('https://api.example.com'), expected);
  assert.equal(retentionUrl('https://api.example.com/'), expected);
  assert.equal(retentionUrl('https://api.example.com/api/upload'), expected);
});

test('keeps the backend host for a protocol-relative upload URL', () => {
  const expected = '//api.example.com/api/retention';
  assert.equal(retentionUrl('//api.example.com'), expected);
  assert.equal(retentionUrl('//api.example.com/api/upload'), expected);
});
