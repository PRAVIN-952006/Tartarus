import assert from 'node:assert/strict';
import test from 'node:test';

import { parseRateLimit } from './rateLimit.js';

test('uploads and reads validate delay seconds and fall back to JSON or a safe delay', (t) => {
  t.mock.method(Date, 'now', () => 1000);
  for (const scope of ['upload', 'reads']) {
    assert.equal(parseRateLimit('12', { retry_after: 25 }, scope).until, 13000);
    for (const header of [null, '', '0', '-2', '1.5', 'NaN', 'Infinity', '1e3', '999999999999999']) {
      assert.equal(parseRateLimit(header, { retry_after: 25 }, scope).until, 26000);
      assert.equal(parseRateLimit(header, { retry_after: -1 }, scope).until, 61000);
    }
  }
});
