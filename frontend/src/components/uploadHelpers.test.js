import assert from 'node:assert/strict';
import test from 'node:test';
import { buildUploadForm } from './uploadHelpers.js';

const bytes = Uint8Array.of(0x89, 0x50, 0x4e, 0x47, 13, 10, 26, 10, 0, 255);

test('identical uploads keep their local names and send the same anonymous file part', async () => {
  for (const name of ['alice-private.png', '月明かり "private".jpg']) {
    const file = new File([bytes], name, { type: 'image/png' });
    const form = buildUploadForm(file, '', false);
    assert.deepEqual([...form.keys()], ['file', 'deep']);
    assert.equal(form.get('deep'), 'false');
    const part = form.get('file');
    assert.equal(part.name, 'upload.bin');
    assert.deepEqual(new Uint8Array(await part.arrayBuffer()), bytes);
    assert.equal(file.name, name);
  }
});

test('serialized multipart headers omit names even in MIME parameters and preserve options', async () => {
  const file = new File([bytes], 'private.png', { type: 'image/png; name="private.png"' });
  const request = new Request('https://example.test/api/upload', {
    method: 'POST',
    body: buildUploadForm(file, 'a + b', true),
  });
  assert.doesNotMatch(await request.clone().text(), /private\.png/);
  const received = await request.formData();
  assert.equal(received.get('file').name, 'upload.bin');
  assert.equal(received.get('file').type, 'application/octet-stream');
  assert.equal(received.get('password'), 'a + b');
  assert.equal(received.get('deep'), 'true');
});
