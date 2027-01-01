import assert from 'node:assert/strict';
import test from 'node:test';
import {
  artifactUrl,
  highlightParts,
  normalizeSubmission,
  outputPages,
  planePreview,
  uploadFilename,
} from './resultHelpers.js';

const normalize = (results, extra) => normalizeSubmission({ status: 'done', results, ...extra }, 'sub');
const tool = (fields) => normalize([{ tool: 'strings', ...fields }]).tools[0];
const flagged = (value, highlights, spans) =>
  highlightParts(value, highlights, spans).filter((_, i) => i % 2);

test('the worker status restores all five stamps, even for error/timeout and nothing with files', () => {
  for (const [status, analyzer_status] of [
    ['ok', 'found'],
    ['ok', 'nothing'],
    ['error', 'timeout'],
    ['error', 'error'],
    ['skipped', 'skipped'],
  ]) {
    assert.equal(
      tool({ status, output: { analyzer_status, text: '' }, files: ['a.png'] }).status,
      analyzer_status,
    );
  }
});

test('legacy aliases and ok results depend on evidence, not the number of artifacts', () => {
  for (const [status, expected] of [
    ['ok', 'nothing'],
    ['clean', 'nothing'],
    ['timed_out', 'timeout'],
    ['TIMEOUT', 'timeout'],
    ['skip', 'skipped'],
    ['failed', 'error'],
    ['unknown', 'error'],
  ])
    assert.equal(tool({ status }).status, expected);
  assert.equal(tool({ status: 'ok', findings: ['offset 42'] }).status, 'found');
  assert.equal(tool({ status: 'ok', flags: ['custom.flag'] }).status, 'found');
  assert.equal(tool({ status: 'skipped', reason: 'Unsupported image' }).summary, 'Unsupported image');
});

test('a generic finding, partial analysis, all skipped and clean are different verdicts', () => {
  const verdict = (...statuses) => normalize(statuses.map((status) => ({ status }))).verdict;
  assert.equal(verdict('found'), 'Findings detected');
  assert.equal(verdict('nothing', 'timeout'), 'Partial results');
  assert.equal(verdict('nothing', 'error'), 'Partial results');
  assert.equal(verdict('skipped', 'skipped'), 'All tools skipped');
  assert.equal(verdict('nothing'), 'Nothing found');
  assert.equal(verdict(), 'No results');
  assert.equal(normalize([{ status: 'ok' }], { total_tools: 2 }).verdict, 'Partial results');
});

test('a missing report takes precedence over all skipped, even when every tool finished', () => {
  const skipped = { status: 'skipped' };
  const counts = { total_tools: 2, completed_tools: 2 };
  assert.equal(normalize([skipped], { total_tools: 2 }).verdict, 'Partial results');
  assert.equal(normalize([skipped], counts).verdict, 'Partial results');
  assert.equal(normalize([], counts).verdict, 'Partial results');
  assert.equal(normalize([skipped, { status: 'nothing' }], counts).verdict, 'Partial results');
  assert.equal(normalize([skipped, skipped], counts).verdict, 'All tools skipped');
});

test('submission lifecycle takes precedence over partial tool results', () => {
  for (const [status, expected] of [
    ['failed', 'Analysis failed'],
    ['expired', 'Expired'],
    ['running', 'In progress'],
    ['queued', 'Queued'],
  ]) {
    assert.equal(normalize([{ status: 'ok' }], { status }).verdict, expected);
    assert.equal(normalize([{ status: 'found', flags: ['OC{yes}'] }], { status }).verdict, expected);
  }
});

test('0 through 20 tools have independent stable keys, including repeated names', () => {
  for (let length = 0; length <= 20; length++) {
    const result = normalize(Array.from({ length }, () => ({ tool: 'file', status: 'ok' })));
    assert.equal(result.tools.length, length);
    assert.equal(new Set(result.tools.map((t) => t.key)).size, length);
  }
});

test('two uploads can share one report without sharing their names', () => {
  const uploadResult = { submission_id: 'sub', sha256: 'af'.repeat(32) };
  const first = { uploadResult, uploadName: 'alice-private.png' };
  const second = { uploadResult, uploadName: '文書 & notes.png' };
  for (const status of ['queued', 'running', 'done', 'failed']) {
    const report = { ...uploadResult, status, filename: first.uploadName };
    assert.equal(uploadFilename(first, 'sub', report), first.uploadName);
    assert.equal(uploadFilename(second, 'sub', report), second.uploadName);
    assert.equal(uploadFilename(null, 'sub', report), 'Untitled image');
    assert.equal(uploadFilename({ uploadResult: report }, 'sub', report), 'Untitled image');
  }
});

test('a stale, incomplete or expired upload cannot label a different result', () => {
  const report = { submission_id: 'sub', sha256: 'af'.repeat(32), status: 'done' };
  const state = { uploadResult: report, uploadName: 'private.png' };
  const name = (entry, data = report) => uploadFilename(entry, 'sub', data);
  assert.equal(name({ uploadName: state.uploadName }), 'Untitled image');
  assert.equal(name(state, null), 'Untitled image');
  assert.equal(name(state, { ...report, sha256: undefined }), 'Untitled image');
  assert.equal(name({ ...state, uploadResult: { ...report, submission_id: 'old' } }), 'Untitled image');
  assert.equal(name(state, { ...report, submission_id: 'other' }), 'Untitled image');
  assert.equal(name(state, { ...report, sha256: 'c'.repeat(64) }), 'Untitled image');
  assert.equal(name(state, { ...report, status: 'expired' }), 'Untitled image');
  for (const uploadName of [null, {}, '   ']) {
    assert.equal(name({ ...state, uploadName }), 'Untitled image');
  }
});

test('content metadata prefers the upload and ignores filenames from any shared source', () => {
  const sha256 = 'af'.repeat(32);
  const results = [
    { tool: 'outguess', output: { meta: { size_bytes: 600, filename: 'wrong', sha256: 'b'.repeat(64) } } },
    { tool: 'file_info', output: { filename: 'nested.png', meta: { mime_type: 'image/png' } } },
    { tool: 'file_size', output: { meta: { size_bytes: 1536 } } },
    { tool: 'hash', output: { hashes: { sha256 } } },
  ];
  assert.deepEqual(normalize(results).file, {
    mime: 'image/png',
    size: '1.5 KB',
    sha256,
  });
  const upload = { mime: 'image/jpeg', size: 0, sha256: 'c'.repeat(64) };
  const legacy = { ...upload, filename: 'private.jpg', file: { file_name: 'alias.jpg' } };
  assert.deepEqual(normalize(results, legacy).file, { ...upload, size: '0 B' });
  assert.equal(normalize([], { size_bytes: 2 ** 20 }).file.size, '1.0 MB');
});

test('sparse metadata, missing output and malformed list entries remain usable', () => {
  const result = normalize([null, 3, { tool: null, duration_ms: -1, files: [null] }], {
    sha256: 'invalid',
    size: -2,
    progress: Infinity,
  });
  assert.equal(result.file.sha256, undefined);
  assert.equal(result.file.size, 'Size unknown');
  assert.equal(result.progress, 0);
  assert.equal(result.tools[0].output, '');
  assert.equal(result.tools[0].duration, null);
  assert.deepEqual(normalizeSubmission().files, []);
  assert.equal(tool({ output: { key: 'text' } }).output, '{\n  "key": "text"\n}');
});

test('multiple flags, literal metacharacters and hostile markup round-trip without HTML parsing', () => {
  const flags = ['flag{a}', 'CTF{b}', 'tartarus{c}', 'picoCTF{d}', 'HTB{e}', 'OC{f}'];
  const custom = 'found.[x](+)*?\\$';
  const output = '<script>alert(1)</script> ' + flags.join(' ') + ' ' + custom + ' ' + flags[0];
  const result = tool({ status: 'ok', output, findings: [null, { value: custom }] });
  assert.deepEqual(result.flags, flags);
  assert.equal(highlightParts(output, result.highlights).join(''), output);
  assert.deepEqual(flagged(output, result.highlights), [...flags, custom, flags[0]]);
  assert.deepEqual(flagged('hello!', ['hell', 'hello!', '', 'hello']), ['hello!']);
});

test('metadata-only flags outside the preview are deduplicated and ranked above weak guesses', () => {
  const hit = (value, confidence) => ({
    status: 'ok',
    output: { text: 'preview', meta: { highlights: [{ kind: 'flag', value, confidence, line: 933 }] } },
  });
  const weak = hit('ww{;F)}', 'low');
  assert.equal(normalize([weak]).verdict, 'Possible flag');
  const result = normalize([weak, hit('team{yes}', 'high'), { status: 'ok', flags: ['team{yes}'] }]);
  assert.deepEqual(result.flags, ['team{yes}']);
  assert.equal(result.verdict, 'Flag found');
  assert.deepEqual(flagged('team{yes}', result.tools[2].highlights), ['team{yes}']);
});

test('a flag inside a URL on page two stays a separate jump target in either metadata order', () => {
  const flag = 'flag{abc}';
  const url = 'https://example.org/' + flag;
  const text = 'empty\r\n'.repeat(120) + 'hint ' + url;
  const items = [
    { kind: 'url', value: url },
    { kind: 'flag', value: flag, confidence: 'high' },
    { kind: 'field', value: 'hint' },
  ];
  for (const highlights of [items, [...items].reverse(), [items[0], items[2]]]) {
    const result = tool({ status: 'ok', output: { text, meta: { highlights } } });
    assert.deepEqual(result.flags, [flag]);
    const [first, second] = outputPages(result.output, result.highlights);
    const line = second.lines.join('\n');
    const marks = flagged(line, result.highlights, second.spans);
    assert.deepEqual(marks, ['hint', flag]);
    assert.equal(first.flagIndex, -1);
    assert.equal(marks[second.flagIndex], flag);
    assert.equal(highlightParts(line, result.highlights, second.spans).join(''), line);
    assert.equal(result.output, text);
  }
});

test('literal flags outrank enclosing and crossing findings at a page boundary', () => {
  const flag = 'team.[special]+';
  const text = ' '.repeat(32758) + 'url/' + flag + '/end';
  const highlights = [
    { kind: 'field', value: flag + '/end' },
    { kind: 'url', value: 'url/' + flag.slice(0, 8) },
    { kind: 'flag', value: flag, confidence: 'low' },
    { kind: 'flag', value: flag, confidence: 'low' },
  ];
  const result = tool({ status: 'ok', output: { text, meta: { highlights } } });
  assert.deepEqual(result.weak, [flag]);
  const pages = outputPages(text, result.highlights);
  assert.equal(pages.length, 2);
  assert.equal(pages.flatMap((page) => page.lines).join(''), text);
  assert.equal(pages[0].flagIndex, -1);
  const [line] = pages[1].lines;
  const marks = flagged(line, result.highlights, pages[1].spans);
  assert.deepEqual(marks, [flag]);
  assert.equal(marks[pages[1].flagIndex], flag);
});

test('adjacent, repeated flags follow text order on long lines regardless of metadata order', () => {
  const flags = ['CTF{second}', 'CTF{first}'];
  const pair = flags[1] + flags[0];
  const output = pair.repeat(6000);
  const result = tool({ status: 'ok', flags, output, findings: [pair] });
  const pages = outputPages(output, result.highlights);
  assert.ok(pages.every((page) => page.flagIndex === 0 && page.size <= 32768));
  const marks = pages.flatMap((page) => flagged(page.lines[0], result.highlights, page.spans));
  assert.equal(marks.length, 12000);
  assert.deepEqual(marks.slice(0, 4), [flags[1], flags[0], flags[1], flags[0]]);
  assert.equal(marks.join(''), output);
});

test('10,000 lines keep CRLF, whitespace and the last flag intact for copying', () => {
  const raw = '  text \r\n'.repeat(9999) + 'HTB{last}\r\n';
  const result = tool({ status: 'ok', output: { text: raw } });
  assert.equal(result.output, raw);
  assert.deepEqual(result.flags, ['HTB{last}']);
  const pages = outputPages(raw);
  assert.ok(pages.every((page) => page.lines.length <= 120));
  assert.equal(pages.at(-1).first + pages.at(-1).lines.length - 1, 10000);
  assert.equal(pages.flatMap((page) => page.lines).join('\r\n') + '\r\n', raw);
  assert.deepEqual(outputPages(''), []);
});

test('unbroken lines stay bounded and a flag crossing the 32 KiB boundary is still highlighted', () => {
  const raw = 'x'.repeat(32764) + ' CTF{edge}' + 'y'.repeat(100000);
  const pages = outputPages(raw);
  assert.ok(pages.every((page) => page.first === 1 && page.size <= 32768));
  assert.equal(pages.flatMap((page) => page.lines).join(''), raw);
  assert.deepEqual(flagged(pages[1].lines[0], [], pages[1].spans), ['CTF{edge}']);
});

test('a second literal flag spanning the 32 KiB boundary stays highlighted alongside the first', () => {
  const flags = ['team{one}', 'custom.[two]+'];
  const output = flags[0].padEnd(32764, ' ') + flags[1] + ' tail';
  const result = tool({ status: 'ok', flags, output });
  const pages = outputPages(result.output, result.highlights);
  const chunks = pages.flatMap((page) => page.lines);
  assert.equal(chunks.join(''), output);
  assert.deepEqual(pages.flatMap((page) => flagged(page.lines[0], result.highlights, page.spans)), flags);
});

test('long literal and low-confidence flags survive later page breaks without splitting Unicode', () => {
  const flag = 'other{' + 'x'.repeat(3000) + '}';
  const weak = 'team{check}';
  const text = 'a'.repeat(32767) + '🐈' + ' '.repeat(32764) + flag.padEnd(32764) + weak;
  const result = tool({
    status: 'ok',
    flags: [flag],
    output: { text, meta: { highlights: [{ kind: 'flag', value: weak, confidence: 'low' }] } },
  });
  const pages = outputPages(text, result.highlights);
  const chunks = pages.flatMap((page) => page.lines);
  assert.equal(chunks.join(''), text);
  assert.ok(chunks.every((chunk) => chunk.isWellFormed() && chunk.length <= 32768));
  const marks = pages.flatMap((page) => flagged(page.lines[0], result.highlights, page.spans));
  assert.deepEqual(marks, [flag, weak]);
});

test('a flag larger than a page is marked on both sides without rendering one giant line', () => {
  const flag = 'CTF{' + 'π'.repeat(70000) + '}';
  const pages = outputPages('prefix ' + flag + ' suffix');
  const marks = pages.flatMap((page) => flagged(page.lines[0], [], page.spans));
  assert.equal(marks.join(''), flag);
  assert.ok(pages.every((page) => page.size <= 32768));
});

test('artifact links stay under the submission route and ignore unsafe or duplicate entries', () => {
  for (const path of ['../a', 'a/../b', '/a', 'a\\b', 'https://example.org', 'a\0b', '', null]) {
    assert.equal(artifactUrl('sub', path), null);
  }
  const path = 'folder/number #1?.txt';
  assert.equal(artifactUrl('a b', path), '/api/submissions/a%20b/files/folder/number%20%231%3F.txt');
  assert.equal(normalize([{ files: [path, path, '../a'] }]).files.length, 1);
});

test('bit planes use declared thumbnails first and avoid oversized full-resolution fallbacks', () => {
  const full = 'bitplanes/r_bit_0.png';
  const preview = 'bitplanes/previews/r_bit_0.png';
  const src = (meta) => planePreview('sub', tool({ files: [full], output: { meta } }), 'r_bit_0');
  assert.equal(src({ width: 8192, views: { r_bit_0: { full, preview } } }), artifactUrl('sub', preview));
  assert.equal(src({ preview_files: [preview] }), artifactUrl('sub', preview));
  assert.equal(src({ height: 8192 }), null);
  assert.equal(src({ width: 512, height: 512 }), artifactUrl('sub', full));
});

test('expiry scrubs stale details and partial progress survives missing results', () => {
  const result = normalize([{ tool: 'file', files: ['upload.png'] }], {
    status: 'expired',
    sha256: 'a'.repeat(64),
    filename: 'sensitive.png',
  });
  assert.equal(result.file.sha256, undefined);
  assert.equal(Object.hasOwn(result.file, 'filename'), false);
  assert.deepEqual(result.files, []);
  assert.equal(normalize([], { status: 'running', completed_tools: 7 }).completed, 7);
  assert.equal(normalizeSubmission(null).tools.length, 0);
});

test('10,000 unique flags need only the current page for highlighting', () => {
  const output = Array.from({ length: 10000 }, (_, i) => 'CTF{' + i + '}').join('\n');
  const result = tool({ status: 'ok', output });
  assert.equal(result.flags.length, 10000);
  const page = outputPages(output)[0].lines.join('\n');
  assert.equal(flagged(page, result.highlights).length, 120);
});
