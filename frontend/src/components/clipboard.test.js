import assert from 'node:assert/strict';
import test from 'node:test';

import { createCopyFeedback } from './clipboard.js';

function setup(clipboard) {
  const messages = [];
  const timers = new Set();
  const browser = {
    navigator: { clipboard },
    setTimeout(reset) {
      timers.add(reset);
      return reset;
    },
    clearTimeout: (reset) => timers.delete(reset),
  };
  const feedback = createCopyFeedback((message) => messages.push(message), browser);
  return { browser, feedback, messages, timers };
}

test('copy preserves raw output, replaces the old timer and cancels on unmount', async () => {
  const writes = [];
  const { feedback, messages, timers } = setup({ writeText: (text) => writes.push(text) });
  const raw = 'line\r\n'.repeat(10000);
  await feedback.copy(raw);
  assert.equal(writes[0], raw);
  assert.equal(messages.at(-1), 'Copied');
  const [first] = timers;
  await feedback.copy('next');
  assert.equal(timers.size, 1);
  assert.ok(!timers.has(first));
  const [reset] = timers;
  reset();
  assert.equal(messages.at(-1), '');
  feedback.cancel();
  assert.equal(timers.size, 0);
});

test('late clipboard failures and successes cannot trigger a fallback or timer', async () => {
  const pending = [];
  const { feedback, messages, timers } = setup({
    writeText: () => new Promise((resolve, reject) => pending.push({ resolve, reject })),
  });
  const first = feedback.copy('old');
  const second = feedback.copy('new');
  pending[0].reject();
  await first;
  feedback.cancel();
  pending[1].resolve();
  await second;
  assert.deepEqual(messages, ['', '']);
  assert.equal(timers.size, 0);
});

test('fallback removes the temporary selection and returns focus even when blocked', async () => {
  for (const blocked of [false, true]) {
    const clipboard = blocked ? { writeText: () => Promise.reject() } : undefined;
    const { browser, feedback, messages } = setup(clipboard);
    const events = [];
    const field = {
      style: {},
      select: () => events.push(field.value),
      remove: () => events.push('removed'),
    };
    browser.document = {
      activeElement: { focus: () => events.push('focused') },
      createElement: () => field,
      body: { append: () => events.push('added') },
      execCommand(command) {
        events.push(command);
        if (blocked) throw new Error('Blocked');
        return true;
      },
    };
    await feedback.copy('SHA-256');
    assert.deepEqual(events, ['added', 'SHA-256', 'copy', 'removed', 'focused']);
    assert.equal(messages.at(-1), blocked ? 'Copy failed' : 'Copied');
  }
});
